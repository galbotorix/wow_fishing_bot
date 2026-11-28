"""
"Record..." dialog for the Controls section: the user presses the key,
key combination, or mouse click they use in game, and it is turned into
binding text such as "1", "ctrl+2", "shift+right_click" or
"alt+a+double_right_click".

How a recording ends:
  - releasing any key (with no click) -> the keys held so far, e.g. "ctrl+2";
  - a mouse click -> keys held at that moment + the click, e.g. "alt+a+right_click";
    a second click of the same button within DOUBLE_CLICK_MS makes it a double click;
  - Escape with nothing held cancels.
"""

import tkinter as tk
from tkinter import ttk
from typing import Callable, Optional

from support.input_binding import VALID_KEYS

DOUBLE_CLICK_MS = 400

# Tk keysym (lower-case) -> pydirectinput key name, for names that differ.
TK_KEYSYM_TO_KEY = {
    'shift_l': 'shift', 'shift_r': 'shift', 'control_l': 'ctrl', 'control_r': 'ctrl',
    'alt_l': 'alt', 'alt_r': 'alt', 'meta_l': 'alt', 'meta_r': 'alt', 'super_l': 'win', 'super_r': 'win',
    'win_l': 'win', 'win_r': 'win', 'return': 'enter', 'escape': 'esc', 'prior': 'pageup', 'next': 'pagedown',
    'caps_lock': 'capslock', 'num_lock': 'numlock', 'scroll_lock': 'scrolllock', 'print': 'printscreen',
    'minus': '-', 'equal': '=', 'bracketleft': '[', 'bracketright': ']', 'semicolon': ';', 'comma': ',',
    'period': '.', 'slash': '/', 'backslash': '\\', 'grave': '`', 'quoteleft': '`', 'app': 'apps',
}
TK_MOUSE_BUTTONS = {1: 'left', 2: 'middle', 3: 'right'}
MODIFIER_ORDER = ('ctrl', 'shift', 'alt', 'win')


def tk_event_to_key(keysym: str, char: str = '') -> Optional[str]:
    """pydirectinput key name for a Tk key event, or None if the key can't be sent by the bot."""
    name = (keysym or '').lower()
    if name.startswith('kp_'):
        return None  # numpad keys: WoW treats them as different from the top-row keys, and the bot can't send them
    name = TK_KEYSYM_TO_KEY.get(name, name)
    if name in VALID_KEYS:
        return name
    if char and len(char) == 1 and char.lower() in VALID_KEYS:
        return char.lower()
    return None


def combine(keys: list[str], mouse_button: Optional[str] = None, clicks: int = 1) -> str:
    """Binding text: modifiers first (ctrl, shift, alt, win), then other keys in pressed order, then the click."""
    ordered = [m for m in MODIFIER_ORDER if m in keys] + [k for k in keys if k not in MODIFIER_ORDER]
    parts = list(ordered)
    if mouse_button:
        parts.append(('double_' if clicks == 2 else '') + f'{mouse_button}_click')
    return '+'.join(parts)


class BindingRecorder:
    """Small modal window that records one binding and passes its text to `on_done` (None if cancelled)."""

    def __init__(self, parent: tk.Misc, what: str, on_done: Callable[[Optional[str]], None]):
        self.on_done = on_done
        self.pressed: list[str] = []
        self.pending_click: Optional[tuple[str, list[str]]] = None  # (button, keys held at the click)
        self.pending_after_id = None
        self.finished = False

        self.window = tk.Toplevel(parent)
        self.window.title(f"Record: {what}")
        self.window.transient(parent)
        self.window.resizable(False, False)
        frame = ttk.Frame(self.window, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=f"Press what you use in game to {what}.",
                  font=("Segoe UI", 10, "bold")).pack(anchor="w")
        ttk.Label(frame, justify=tk.LEFT, text=(
            "Click inside this box for mouse buttons (double-click for a double click).\n"
            "For combinations, hold the keys, then press the last key or click,\n"
            "e.g. hold Alt and A, then right-click.  Esc cancels.")).pack(anchor="w", pady=(6, 8))
        self.capture_area = tk.Label(frame, text="waiting...", width=40, height=4, relief=tk.SUNKEN,
                                     bg="#f5f5f5", font=("Segoe UI", 11))
        self.capture_area.pack(fill=tk.X)
        self.message = ttk.Label(frame, text="", foreground="#b71c1c")
        self.message.pack(anchor="w", pady=(6, 0))
        ttk.Button(frame, text="Cancel", command=lambda: self.finish(None)).pack(anchor="e", pady=(8, 0))

        for widget in (self.window, self.capture_area):
            widget.bind("<KeyPress>", self.on_key_press)
            widget.bind("<KeyRelease>", self.on_key_release)
            widget.bind("<ButtonPress>", self.on_button_press)
        self.window.protocol("WM_DELETE_WINDOW", lambda: self.finish(None))
        self.window.grab_set()
        self.window.focus_force()
        self.capture_area.focus_set()

    # ----- events --------------------------------------------------------------

    def on_key_press(self, event) -> str:
        if self.finished:
            return "break"
        if event.keysym == "Escape" and not self.pressed:
            self.finish(None)
            return "break"
        key = tk_event_to_key(event.keysym, getattr(event, "char", ""))
        if key is None:
            hint = " -- numpad keys aren't supported; bind fishing to a normal key" \
                if str(event.keysym).lower().startswith("kp_") else ""
            self.message.config(text=f"'{event.keysym}' can't be sent by the bot{hint}.")
            return "break"
        if key not in self.pressed:
            self.pressed.append(key)
        self.capture_area.config(text=combine(self.pressed) + " ...")
        return "break"

    def on_key_release(self, event) -> str:
        if self.finished or self.pending_click is not None:
            return "break"
        if self.pressed:
            self.finish(combine(self.pressed))
        return "break"

    def on_button_press(self, event) -> str:
        if self.finished:
            return "break"
        button = TK_MOUSE_BUTTONS.get(getattr(event, "num", None))
        if button is None:
            return "break"
        if self.pending_click is not None and self.pending_click[0] == button:
            # second click of the same button in time -> double click
            self.window.after_cancel(self.pending_after_id)
            held = self.pending_click[1]
            self.pending_click = None
            self.finish(combine(held, button, clicks=2))
            return "break"
        self.pending_click = (button, list(self.pressed))
        self.capture_area.config(text=combine(self.pressed, button) + " (click again for a double click)")
        self.pending_after_id = self.window.after(DOUBLE_CLICK_MS, self._finish_single_click)
        return "break"

    def _finish_single_click(self) -> None:
        if self.pending_click is not None and not self.finished:
            button, held = self.pending_click
            self.pending_click = None
            self.finish(combine(held, button))

    def finish(self, text: Optional[str]) -> None:
        if self.finished:
            return
        self.finished = True
        try:
            self.window.grab_release()
            self.window.destroy()
        except tk.TclError:
            pass
        self.on_done(text)
