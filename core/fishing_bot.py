from time import monotonic, perf_counter, sleep
from typing import Callable, Optional

from core.controls_interaction import ControlsInteraction
from core.emergency_stop import EmergencyStop
from core.fishing_state import FishingState
from core.object_detection import ObjectDetection
from core.ocr_recognition import OcrRecognition
from core.screenshot_capture import ScreenshotCapture
from support.app_logging import get_logger
from support.window_utils import resolve_game_window
from support.user_settings import UserSettings
from support.constants import max_state_machine_iterations, splash_watch_timeout_seconds, \
    cast_animation_wait_seconds, max_bobber_search_attempts, bobber_search_retry_delay_seconds, \
    wait_time_between_screenshots, save_splash_watch_screenshots, loot_wait_seconds, \
    loot_window_open_delay_seconds, start_delay_seconds, bobber_motion_check_delay_seconds, \
    clear_screenshots_before_each_cast as default_clear_screenshots_before_each_cast, \
    wow_window_title_substring, gui_window_title, live_splash_watch, splash_watch_fps, \
    splash_motion_compare_interval_seconds, splash_watch_progress_log_seconds, save_bobber_search_screenshots, \
    save_screenshot_when_bobber_not_found, save_bite_clips, save_no_bite_clips

logger = get_logger(__name__)

StateChangeCallback = Callable[[FishingState], None]


class FishingBot:
    """
    Encapsulates the fishing state machine, independent of whatever is
    driving it (a simple CLI entrypoint, or a GUI running it on a
    background thread). The GUI needs two things this class provides:
      - an `on_state_change` callback fired every iteration, so it can
        update a visual "current step" indicator;
      - a `request_stop()` method, so a Stop button can halt the loop
        through the same mechanism as the emergency-stop hotkey.
    """

    def __init__(self, settings: Optional[UserSettings] = None):
        """`settings`: the user's controls (buttons, mouse movement); loaded from user_settings.json if omitted."""
        self.settings = settings if settings is not None else UserSettings.load()
        logger.info("Controls -- cast: %s | reel in: %s | move mouse to bobber: %s | loot click: %s | park mouse: %s",
                    self.settings.cast_binding, self.settings.reel_binding, self.settings.move_mouse_to_bobber,
                    self.settings.loot_click_after_reel, self.settings.park_mouse)
        try:
            self.screenshot_capture = ScreenshotCapture()
            self.object_detection = ObjectDetection()
            self.controls_interaction = ControlsInteraction(self.settings)
            self.ocr_recognition = OcrRecognition()
            self.emergency_stop = EmergencyStop()
        except Exception:
            logger.exception("Failed to initialize one or more components; aborting.")
            raise

    def request_stop(self) -> None:
        """Requests an immediate stop (e.g. from a GUI Stop button)."""
        self.emergency_stop.request_stop()

    def shutdown(self) -> None:
        """
        Releases OS-level resources (the emergency-stop hotkey hook).

        Does NOT delete saved screenshots on its own -- that's controlled
        separately by clear_screenshots_before_each_cast (opt-in, cleared
        right before each cast while running) and the GUI's explicit
        "Clear Screenshots" button. Deleting them based on *why* the bot
        stopped was tried and repeatedly got in the way of debugging real
        detection failures.
        """
        self.emergency_stop.stop_listening()

    def __wait_before_starting(self) -> bool:
        """
        Counts down from start_delay_seconds to 1, logging one message
        per second (visible in the GUI's log panel), before the fishing
        loop actually begins. Returns False if a stop was requested
        during the countdown, True otherwise.
        """
        for remaining in range(start_delay_seconds, 0, -1):
            if self.emergency_stop.is_stop_requested():
                logger.info("Stop requested during startup countdown; aborting before the first cast.")
                return False
            logger.info("Starting in %d second%s...", remaining, "" if remaining == 1 else "s")
            sleep(1)
        return True

    def run(self, on_state_change: Optional[StateChangeCallback] = None,
            clear_screenshots_before_each_cast: bool = default_clear_screenshots_before_each_cast) -> None:
        """
        Runs the fishing state machine until it reaches STOPPED, hits
        max_state_machine_iterations, or a stop is requested.

        Begins with a start_delay_seconds countdown (logged one message
        per second) before the first cast, giving the user time to
        switch focus into the game window.

        If clear_screenshots_before_each_cast is True, every screenshot
        saved so far is deleted right before each cast (including the
        very first one), keeping disk usage bounded during long runs at
        the cost of only ever having the current cast's screenshots
        available for debugging. Defaults to the clear_screenshots_before_each_cast
        constant (off by default).
        """
        if not self.__wait_before_starting():
            return  # stop was requested during the countdown

        # Decide which window is the game (and so which monitor to capture
        # and which window to focus): a "World of Warcraft" window, or else
        # the window the user clicked into during the countdown.
        resolve_game_window([wow_window_title_substring], ignore_title_substrings=[gui_window_title])

        state = FishingState.IDLE
        screenshot_number = 0
        splash_watch_attempts = 0
        splash_watch_start_time = 0.0
        bobber_search_attempts = 0
        iterations = 0
        bobber_position: tuple[int, int] | None = None

        screenshot_capture = self.screenshot_capture
        object_detection = self.object_detection
        controls_interaction = self.controls_interaction
        emergency_stop = self.emergency_stop

        previous_state: FishingState | None = None
        last_search_frame = None
        watch_radius = 0
        next_progress_log = 0.0
        peak_diff = 0.0
        peak_changed = 0.0
        frames_since_progress_log = 0
        record_clip = live_splash_watch and (save_bite_clips or save_no_bite_clips)
        frame_interval = 1.0 / splash_watch_fps if splash_watch_fps > 0 else 0.0

        while (
            state != FishingState.STOPPED
            and iterations < max_state_machine_iterations
            and not emergency_stop.is_stop_requested()
        ):
            # The live splash watch runs this loop once per frame (~30 times
            # a second): those frames don't count toward the iteration cap,
            # and the state is only logged / reported when it changes.
            if state != FishingState.WATCHING_FOR_SPLASH or splash_watch_attempts == 0:
                iterations += 1
            if state != previous_state:
                logger.info("State: %s (iteration %d)", state.name, iterations)
                if on_state_change is not None:
                    on_state_change(state)
                previous_state = state

            try:
                if state == FishingState.IDLE:
                    if clear_screenshots_before_each_cast:
                        screenshot_capture.clear_screenshots()
                    # Keep the cursor off the water: it can cover the addon's
                    # cog (or the bobber) and spoil detection.
                    controls_interaction.park_mouse()
                    controls_interaction.cast_fishing_line()
                    object_detection.reset_splash_watch()
                    screenshot_capture.reset_clip()
                    last_search_frame = None
                    splash_watch_attempts = 0
                    splash_watch_start_time = 0.0
                    bobber_search_attempts = 0
                    bobber_position = None
                    state = FishingState.CASTING

                elif state == FishingState.CASTING:
                    # Wait for the cast animation / bobber to land before looking for it.
                    sleep(cast_animation_wait_seconds)
                    state = FishingState.WAITING_FOR_BOBBER

                elif state == FishingState.WAITING_FOR_BOBBER:
                    screenshot_frame = screenshot_capture.capture_screenshot(screenshot_number,
                                                                          save=save_bobber_search_screenshots)
                    last_search_frame = screenshot_frame
                    screenshot_number += 1
                    bobber_search_attempts += 1
                    logger.info("Looking for bobber: attempt %d/%d", bobber_search_attempts,
                                max_bobber_search_attempts)

                    candidate_position = object_detection.find_bobber(screenshot_frame)

                    if candidate_position is not None:
                        # Confirm this isn't a static background/UI false
                        # positive by checking for at least a little
                        # natural water motion before committing to it.
                        sleep(bobber_motion_check_delay_seconds)
                        confirm_frame = screenshot_capture.capture_screenshot(screenshot_number,
                                                                            save=save_bobber_search_screenshots)
                        screenshot_number += 1

                        if object_detection.is_bobber_candidate_static(
                            screenshot_frame, confirm_frame, candidate_position
                        ):
                            logger.warning("Rejecting bobber candidate at %s: area is static (likely a "
                                            "false positive, not real water).", candidate_position)
                            candidate_position = None
                        elif str(getattr(object_detection, "last_bobber_source", "") or "").startswith("marker"):
                            pass  # found via the addon's cog: strong evidence on its own
                        elif not object_detection.has_bobber_feather_colors(screenshot_frame, candidate_position):
                            logger.warning("Rejecting bobber candidate at %s: missing feather colors "
                                            "(likely a false positive).", candidate_position)
                            candidate_position = None

                    bobber_position = candidate_position

                    if bobber_position is not None:
                        state = FishingState.WATCHING_FOR_SPLASH
                    elif bobber_search_attempts >= max_bobber_search_attempts:
                        # No bobber found within the search window -- this can
                        # happen (missed cast, obstructed view, etc.), so
                        # recast rather than stopping the whole bot.
                        state = FishingState.IDLE
                        logger.info("Bobber not found within %d attempts; recasting.",
                                    max_bobber_search_attempts)
                        if save_screenshot_when_bobber_not_found and not save_bobber_search_screenshots \
                                and last_search_frame is not None:
                            screenshot_capture.save_frame(last_search_frame,
                                                          f"bobber_not_found_{screenshot_number:06d}")
                    else:
                        # Stay in WAITING_FOR_BOBBER and retry after a short delay.
                        sleep(bobber_search_retry_delay_seconds)

                elif state == FishingState.WATCHING_FOR_SPLASH:
                    assert bobber_position is not None  # guaranteed by WAITING_FOR_BOBBER
                    frame_start = perf_counter()
                    if splash_watch_attempts == 0:
                        splash_watch_start_time = monotonic()
                        watch_radius = object_detection.splash_watch_radius() if live_splash_watch else 0
                        next_progress_log = splash_watch_progress_log_seconds
                        peak_diff = peak_changed = 0.0
                        frames_since_progress_log = 0
                        if live_splash_watch:
                            logger.info("Watching for splash live around %s (%d fps target, %dpx box).",
                                        bobber_position, splash_watch_fps, 2 * watch_radius)

                    if live_splash_watch:
                        # Small in-memory grab of just the bobber area; nothing saved to disk.
                        screenshot_frame = screenshot_capture.capture_region(bobber_position, watch_radius,
                                                                             record=record_clip)
                    else:
                        screenshot_frame = screenshot_capture.capture_screenshot(
                            screenshot_number, save=save_splash_watch_screenshots)
                        screenshot_number += 1
                    splash_watch_attempts += 1
                    elapsed_seconds = monotonic() - splash_watch_start_time

                    splash_detected = object_detection.detect_splash(
                        screenshot_frame, bobber_position,
                        compare_interval=splash_motion_compare_interval_seconds if live_splash_watch else None)

                    if live_splash_watch:
                        # One summary line per second instead of one per frame.
                        frames_since_progress_log += 1
                        check = getattr(object_detection, "last_motion_check", None)
                        if isinstance(check, dict):
                            peak_diff = max(peak_diff, check.get("mean_diff", 0.0))
                            peak_changed = max(peak_changed, check.get("changed_ratio", 0.0))
                        if isinstance(elapsed_seconds, (int, float)) and elapsed_seconds >= next_progress_log:
                            logger.info("Watching for splash: %.1fs/%ds, %d frames in the last %.0fs, "
                                        "peak change %.2f / %.0f%% moved",
                                        elapsed_seconds, splash_watch_timeout_seconds, frames_since_progress_log,
                                        splash_watch_progress_log_seconds, peak_diff, 100 * peak_changed)
                            next_progress_log = elapsed_seconds + splash_watch_progress_log_seconds
                            peak_diff = peak_changed = 0.0
                            frames_since_progress_log = 0
                    else:
                        logger.info("Watching for splash: attempt %d (%.1fs/%ds elapsed)", splash_watch_attempts,
                                    elapsed_seconds, splash_watch_timeout_seconds)

                    if splash_detected:
                        logger.info("Bite detected after %.2fs (%d checks).", elapsed_seconds, splash_watch_attempts)
                        state = FishingState.REELING
                    elif elapsed_seconds >= splash_watch_timeout_seconds:
                        # No bite within the watch window -- this is normal
                        # (WoW bites can take a while), so recast rather
                        # than stopping the whole bot.
                        state = FishingState.IDLE
                        logger.info("No splash detected within %ds; recasting.", splash_watch_timeout_seconds)
                        if record_clip and save_no_bite_clips:
                            screenshot_capture.save_bite_clip("nobite", bobber_position,
                                                              object_detection.last_bobber_height)
                    elif live_splash_watch:
                        # Pace to splash_watch_fps: sleep only what's left of this frame's slot.
                        sleep(max(0.0, frame_interval - (perf_counter() - frame_start)))
                    else:
                        # Keep watching, pacing captures at wait_time_between_screenshots.
                        sleep(wait_time_between_screenshots)

                elif state == FishingState.REELING:
                    assert bobber_position is not None  # guaranteed by WAITING_FOR_BOBBER
                    controls_interaction.reel_in_bobber(bobber_position)
                    state = FishingState.LOOTING

                elif state == FishingState.LOOTING:
                    # Shift+right-click reels in and auto-loots in one action,
                    # but the loot takes a moment to be picked up. Casting
                    # again before it's done cancels the loot window and the
                    # fish is lost, so wait before going back to IDLE (which
                    # casts immediately).
                    # TODO: bag-full check once OCR is implemented.
                    assert bobber_position is not None
                    waited = 0.0
                    if self.settings.loot_click_after_reel:
                        # Loot window (if auto-loot failed) opens under the
                        # reel-in click; click the same spot to take the fish.
                        sleep(loot_window_open_delay_seconds)
                        waited = loot_window_open_delay_seconds
                        controls_interaction.loot_at(bobber_position)
                    controls_interaction.park_mouse()
                    if record_clip and save_bite_clips:
                        # Saved here, after the loot click, so it delays
                        # neither the reel-in nor the loot click.
                        screenshot_capture.save_bite_clip("bite", bobber_position,
                                                          object_detection.last_bobber_height)
                    remaining = max(0.0, loot_wait_seconds - waited)
                    logger.info("Waiting %.1fs for looting to finish before recasting.", remaining)
                    sleep(remaining)
                    state = FishingState.IDLE
            except Exception:
                logger.exception("Unexpected error while handling state %s; aborting.", state.name)
                screenshot_capture.close_live_session()
                raise

        # The live capture session belongs to this (bot) thread; close it here.
        screenshot_capture.close_live_session()

        if on_state_change is not None:
            on_state_change(state)

        if emergency_stop.is_stop_requested():
            logger.warning("Stop requested; halting immediately.")
        elif iterations >= max_state_machine_iterations:
            logger.warning("Reached max_state_machine_iterations (%d) without stopping; forcing stop.",
                            max_state_machine_iterations)

        logger.info("Fishing bot stopped.")
