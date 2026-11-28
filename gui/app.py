"""
Tkinter frontend for the fishing bot.

Uses only the standard library (tkinter) so it can be frozen into a
single .exe with PyInstaller without extra GUI dependencies.
"""

import queue
import threading
import tkinter as tk
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

from core.fishing_bot import FishingBot
from core.fishing_state import FishingState
from core.screenshot_capture import ScreenshotCapture
from support.app_logging import get_logger
from support.constants import gui_window_title, gui_window_size, gui_poll_interval_ms, \
    gui_step_color_active, gui_step_color_stopped, gui_step_color_inactive, gui_log_font, \
    clear_screenshots_before_each_cast
from support.window_utils import enable_dpi_awareness
from support.input_binding import parse_binding, InvalidBindingError
from support.user_settings import UserSettings, DEFAULT_SETTINGS_PATH
from gui.binding_recorder import BindingRecorder

logger = get_logger(__name__)

# Order in which the state "steps" are stacked top to bottom in the UI.
FISHING_STEPS_DISPLAY_ORDER = [
    FishingState.IDLE,
    FishingState.CASTING,
    FishingState.WAITING_FOR_BOBBER,
    FishingState.WATCHING_FOR_SPLASH,
    FishingState.REELING,
    FishingState.LOOTING,
    FishingState.STOPPED,
]

STEP_DISPLAY_NAMES = {
    FishingState.IDLE: "Idle",
    FishingState.CASTING: "Casting",
    FishingState.WAITING_FOR_BOBBER: "Waiting for bobber",
    FishingState.WATCHING_FOR_SPLASH: "Watching for splash",
    FishingState.REELING: "Reeling in",
    FishingState.LOOTING: "Looting",
    FishingState.STOPPED: "Stopped",
}


# Suggestions offered in the Controls drop-downs (any valid binding can be typed or recorded).
CAST_BINDING_PRESETS = ["1", "2", "3", "f", "ctrl+1", "shift+1"]
REEL_BINDING_PRESETS = ["shift+right_click", "right_click", "double_right_click", "ctrl+right_click",
                        "alt+a+right_click", "f"]
BINDING_HELP_TEXT = ("Join with +, e.g. ctrl+2 or alt+a+right_click. Mouse: left_click, right_click, middle_click "
                     "(double_right_click for a double click). left/right/up/down are the arrow keys.")
VALID_COLOR = "#2e7d32"
INVALID_COLOR = "#b71c1c"


class _QueueLogHandler:
    """A minimal logging.Handler that pushes formatted records into a queue."""

    def __init__(self, log_queue: "queue.Queue[str]"):
        import logging
        self._queue = log_queue

        class _Handler(logging.Handler):
            def emit(_self, record: logging.LogRecord) -> None:
                try:
                    log_queue.put_nowait(_self.format(record))
                except queue.Full:
                    pass

        self.handler = _Handler()
        self.handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-8s | %(message)s",
                                                      datefmt="%H:%M:%S"))


class FishingBotApp:
    """Main application window: stacked state steps, Start/Stop controls, and a live log panel."""

    def __init__(self, root: tk.Tk, settings_path=DEFAULT_SETTINGS_PATH):
        self.root = root
        self.settings_path = settings_path
        self.settings = UserSettings.load(settings_path)
        self.root.title(gui_window_title)
        self.root.geometry(gui_window_size)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.bot: FishingBot | None = None
        self.bot_thread: threading.Thread | None = None
        self.state_queue: "queue.Queue[FishingState]" = queue.Queue()
        self.log_queue: "queue.Queue[str]" = queue.Queue()

        self._attach_log_queue_handler()
        self._build_widgets()
        self._poll_queues()

    # ----- UI construction -------------------------------------------------

    def _build_widgets(self) -> None:
        container = ttk.Frame(self.root, padding=10)
        container.pack(fill=tk.BOTH, expand=True)

        ttk.Label(container, text="Fishing Steps", font=("Segoe UI", 11, "bold")).pack(anchor="w")

        steps_frame = ttk.Frame(container)
        steps_frame.pack(fill=tk.X, pady=(5, 10))

        self.step_labels: dict[FishingState, tk.Label] = {}
        for step in FISHING_STEPS_DISPLAY_ORDER:
            label = tk.Label(
                steps_frame,
                text=STEP_DISPLAY_NAMES[step],
                anchor="w",
                padx=8,
                pady=6,
                bg=gui_step_color_inactive,
                relief=tk.RIDGE,
            )
            label.pack(fill=tk.X, pady=2)
            self.step_labels[step] = label

        buttons_frame = ttk.Frame(container)
        buttons_frame.pack(fill=tk.X, pady=(0, 10))

        self.start_button = ttk.Button(buttons_frame, text="Start", command=self._on_start_clicked)
        self.start_button.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 5))

        self.stop_button = ttk.Button(buttons_frame, text="Stop", command=self._on_stop_clicked, state=tk.DISABLED)
        self.stop_button.pack(side=tk.LEFT, expand=True, fill=tk.X)

        self._build_controls_section(container)

        self.status_label = ttk.Label(container, text="Status: idle", font=("Segoe UI", 9, "italic"))
        self.status_label.pack(anchor="w", pady=(0, 5))

        ttk.Label(container, text="Log", font=("Segoe UI", 11, "bold")).pack(anchor="w")
        self.log_text = ScrolledText(container, height=12, state=tk.DISABLED, wrap=tk.WORD, font=gui_log_font)
        self.log_text.pack(fill=tk.BOTH, expand=True)

        self.clear_log_button = ttk.Button(container, text="Clear Log", command=self._on_clear_log_clicked)
        self.clear_log_button.pack(anchor="e", pady=(5, 0))

        self.clear_screenshots_button = ttk.Button(
            container, text="Clear Screenshots", command=self._on_clear_screenshots_clicked
        )
        self.clear_screenshots_button.pack(anchor="e", pady=(5, 0))

        self.clear_screenshots_before_each_cast_var = tk.BooleanVar(value=clear_screenshots_before_each_cast)
        self.clear_screenshots_before_each_cast_checkbox = ttk.Checkbutton(
            container,
            text="Clear screenshots before each cast (keeps only the current cast on disk)",
            variable=self.clear_screenshots_before_each_cast_var,
        )
        self.clear_screenshots_before_each_cast_checkbox.pack(anchor="e", pady=(5, 0))

    def _build_controls_section(self, container: ttk.Frame) -> None:
        """Which buttons cast / reel in, and how the mouse is used. Saved to user_settings.json on Start."""
        frame = ttk.LabelFrame(container, text="Controls", padding=8)
        frame.pack(fill=tk.X, pady=(0, 10))
        frame.columnconfigure(1, weight=1)

        self.cast_binding_var = tk.StringVar(value=self.settings.cast_binding)
        self.reel_binding_var = tk.StringVar(value=self.settings.reel_binding)
        self.binding_entries = {}
        self.record_buttons = {}
        for row, (name, label, var, presets, what) in enumerate([
            ("cast_binding", "Cast (fishing):", self.cast_binding_var, CAST_BINDING_PRESETS, "cast your line"),
            ("reel_binding", "Reel in:", self.reel_binding_var, REEL_BINDING_PRESETS, "reel in the catch"),
        ]):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 6), pady=2)
            entry = ttk.Combobox(frame, textvariable=var, values=presets)
            entry.grid(row=row, column=1, sticky="ew", pady=2)
            button = ttk.Button(frame, text="Record...", width=10,
                                command=lambda n=name, v=var, w=what: self._on_record_clicked(n, v, w))
            button.grid(row=row, column=2, padx=(6, 0), pady=2)
            self.binding_entries[name] = entry
            self.record_buttons[name] = button

        self.binding_help_label = ttk.Label(frame, text=BINDING_HELP_TEXT, wraplength=500,
                                            font=("Segoe UI", 8), foreground="#555555")
        self.binding_help_label.grid(row=2, column=0, columnspan=3, sticky="w", pady=(2, 4))

        self.move_mouse_var = tk.BooleanVar(value=self.settings.move_mouse_to_bobber)
        self.loot_click_var = tk.BooleanVar(value=self.settings.loot_click_after_reel)
        self.park_mouse_var = tk.BooleanVar(value=self.settings.park_mouse)
        self.move_mouse_checkbox = ttk.Checkbutton(
            frame, variable=self.move_mouse_var,
            text="Move the mouse onto the bobber to reel in (off = click wherever the cursor is)")
        self.loot_click_checkbox = ttk.Checkbutton(
            frame, variable=self.loot_click_var,
            text="Right-click again to loot if the loot window stays open")
        self.park_mouse_checkbox = ttk.Checkbutton(
            frame, variable=self.park_mouse_var,
            text="Move the mouse out of the way before casting and after looting")
        for row, checkbox in enumerate((self.move_mouse_checkbox, self.loot_click_checkbox,
                                        self.park_mouse_checkbox), start=3):
            checkbox.grid(row=row, column=0, columnspan=3, sticky="w")

        self.controls_summary_label = tk.Label(frame, text="", anchor="w", justify=tk.LEFT, wraplength=500,
                                               font=("Segoe UI", 9))
        self.controls_summary_label.grid(row=6, column=0, columnspan=3, sticky="w", pady=(4, 0))

        for var in (self.cast_binding_var, self.reel_binding_var, self.move_mouse_var):
            var.trace_add("write", lambda *_: self._refresh_controls())
        self._refresh_controls()

    def _settings_from_widgets(self) -> UserSettings:
        return UserSettings(
            cast_binding=self.cast_binding_var.get().strip(),
            reel_binding=self.reel_binding_var.get().strip(),
            move_mouse_to_bobber=self.move_mouse_var.get(),
            loot_click_after_reel=self.loot_click_var.get(),
            park_mouse=self.park_mouse_var.get(),
        )

    def _refresh_controls(self) -> bool:
        """
        Validates the bindings, shows what the bot will do (or what's wrong),
        greys out options that don't apply, and enables Start only when both
        bindings are usable. Returns True if the controls are valid.
        """
        running = self.bot_thread is not None and self.bot_thread.is_alive()
        try:
            cast = parse_binding(self.cast_binding_var.get())
        except InvalidBindingError as error:
            cast, cast_error = None, f"Cast: {error}"
        else:
            cast_error = None
        try:
            reel = parse_binding(self.reel_binding_var.get())
        except InvalidBindingError as error:
            reel, reel_error = None, f"Reel in: {error}"
        else:
            reel_error = None

        reel_is_mouse = reel is not None and reel.is_mouse
        moves = reel_is_mouse and self.move_mouse_var.get()
        if running:
            for checkbox in (self.move_mouse_checkbox, self.loot_click_checkbox, self.park_mouse_checkbox):
                checkbox.state(["disabled"])
        else:
            self.move_mouse_checkbox.state(["!disabled"] if reel_is_mouse else ["disabled"])
            self.loot_click_checkbox.state(["!disabled"] if reel_is_mouse else ["disabled"])
            self.park_mouse_checkbox.state(["!disabled"] if (moves or not reel_is_mouse) else ["disabled"])

        errors = [e for e in (cast_error, reel_error) if e]
        if errors:
            self.controls_summary_label.config(text="\n".join(errors), fg=INVALID_COLOR)
        else:
            if not reel_is_mouse:
                where = " (the loot click only applies to a mouse reel-in)"
            elif moves:
                where = " on the bobber"
            else:
                where = (" wherever the cursor is -- put it over the game, away from the bobber; "
                         "the bot won't move it")
            self.controls_summary_label.config(
                text=f"Cast: {cast.describe()}.   Reel in: {reel.describe()}{where}.", fg=VALID_COLOR)
        if not running:
            self.start_button.config(state=tk.NORMAL if not errors else tk.DISABLED)
        return not errors

    def _set_controls_enabled(self, enabled: bool) -> None:
        state = ["!disabled"] if enabled else ["disabled"]
        for widget in list(self.binding_entries.values()) + list(self.record_buttons.values()):
            widget.state(state)
        if enabled:
            self._refresh_controls()
        else:
            for checkbox in (self.move_mouse_checkbox, self.loot_click_checkbox, self.park_mouse_checkbox):
                checkbox.state(["disabled"])

    def _on_record_clicked(self, name: str, var: tk.StringVar, what: str) -> None:
        def done(text):
            if text:
                var.set(text)
        self.recorder = BindingRecorder(self.root, what, done)

    def _attach_log_queue_handler(self) -> None:
        import logging
        queue_handler = _QueueLogHandler(self.log_queue)
        logging.getLogger().addHandler(queue_handler.handler)

    # ----- Button handlers ---------------------------------------------------

    def _on_start_clicked(self) -> None:
        if self.bot_thread is not None and self.bot_thread.is_alive():
            return  # already running
        if not self._refresh_controls():
            self.status_label.config(text="Status: fix the controls first")
            return

        self.settings = self._settings_from_widgets()
        try:
            self.settings.save(self.settings_path)
        except OSError as error:
            logger.warning("Could not save controls (%s); using them for this run only.", error)

        self.start_button.config(state=tk.DISABLED)
        self.stop_button.config(state=tk.NORMAL)
        self.status_label.config(text="Status: running")
        self._reset_step_highlights()

        self.bot_thread = threading.Thread(target=self._run_bot, daemon=True)
        self.bot_thread.start()
        self._set_controls_enabled(False)

    def _on_stop_clicked(self) -> None:
        if self.bot is not None:
            self.bot.request_stop()
        self.stop_button.config(state=tk.DISABLED)
        self.status_label.config(text="Status: stopping...")

    def _on_clear_log_clicked(self) -> None:
        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.config(state=tk.DISABLED)

    def _on_clear_screenshots_clicked(self) -> None:
        """
        Manually deletes saved screenshots. This is the ONLY way
        screenshots ever get deleted -- never automatically -- since
        they're the main debugging aid for detection failures.
        """
        ScreenshotCapture().clear_screenshots()

    def _on_close(self) -> None:
        if self.bot is not None:
            self.bot.request_stop()
        if self.bot_thread is not None and self.bot_thread.is_alive():
            self.bot_thread.join(timeout=3)
        if self.bot is not None:
            self.bot.shutdown()
        self.root.destroy()

    # ----- Background thread --------------------------------------------------

    def _run_bot(self) -> None:
        try:
            self.bot = FishingBot(settings=self.settings)
            self.bot.run(
                on_state_change=self.state_queue.put,
                clear_screenshots_before_each_cast=self.clear_screenshots_before_each_cast_var.get(),
            )
        except Exception:
            logger.exception("Fishing bot crashed.")
        finally:
            if self.bot is not None:
                self.bot.shutdown()
            self.root.after(0, self._on_bot_finished)

    def _on_bot_finished(self) -> None:
        self.start_button.config(state=tk.NORMAL)
        self.stop_button.config(state=tk.DISABLED)
        self.status_label.config(text="Status: stopped")
        self._set_controls_enabled(True)

    # ----- Polling (runs on the main/UI thread) --------------------------------

    def _poll_queues(self) -> None:
        self._drain_state_queue()
        self._drain_log_queue()
        self.root.after(gui_poll_interval_ms, self._poll_queues)

    def _drain_state_queue(self) -> None:
        latest_state = None
        try:
            while True:
                latest_state = self.state_queue.get_nowait()
        except queue.Empty:
            pass
        if latest_state is not None:
            self._highlight_step(latest_state)

    def _drain_log_queue(self) -> None:
        lines = []
        try:
            while True:
                lines.append(self.log_queue.get_nowait())
        except queue.Empty:
            pass
        if lines:
            self.log_text.config(state=tk.NORMAL)
            for line in lines:
                self.log_text.insert(tk.END, line + "\n")
            self.log_text.see(tk.END)
            self.log_text.config(state=tk.DISABLED)

    def _reset_step_highlights(self) -> None:
        for label in self.step_labels.values():
            label.config(bg=gui_step_color_inactive)

    def _highlight_step(self, state: FishingState) -> None:
        self._reset_step_highlights()
        color = gui_step_color_stopped if state == FishingState.STOPPED else gui_step_color_active
        self.step_labels[state].config(bg=color)


def main() -> None:
    enable_dpi_awareness()
    root = tk.Tk()
    FishingBotApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
