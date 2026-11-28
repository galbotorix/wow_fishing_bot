import time
from typing import Optional

import pydirectinput

from support.app_error_handling import handle_errors
from support.app_logging import get_logger
from support.constants import key_press_duration, mouse_move_duration, reel_click_button, \
    reel_modifier_press_delay, reel_click_hold_duration, reel_modifier_release_delay, \
    reel_click_spray_offsets, reel_click_spray_delay, park_mouse_position, \
    park_mouse_move_duration, wow_window_title_substring
from support.window_utils import focus_game_window
from support.input_binding import parse_binding, perform_binding, InputBinding
from support.user_settings import UserSettings

logger = get_logger(__name__)


class ControlsInteraction:
    """
    Sends real keyboard/mouse input to interact with the game.

    Uses pydirectinput (Windows SendInput-based) instead of a plain
    automation library like pyautogui, since many games (including WoW)
    ignore synthetic input that isn't sent via SendInput.

    Before every action, the WoW window is brought to the foreground:
    input simulated via SendInput still only reaches whichever window
    currently holds OS focus, which won't be WoW if the user was just
    interacting with this app's own GUI (e.g. on a second monitor).
    """

    def __init__(self, settings: Optional[UserSettings] = None):
        """
        `settings` says which buttons cast / reel in and whether the mouse
        moves (chosen in the GUI). Defaults: press 1, Shift+right-click on
        the bobber.
        """
        self.settings = settings or UserSettings()
        self.cast_binding: InputBinding = parse_binding(self.settings.cast_binding)
        self.reel_binding: InputBinding = parse_binding(self.settings.reel_binding)
        # Where the last reel-in click happened (the loot window opens there),
        # or None if it was a key press / the cursor wasn't moved.
        self.last_reel_click_position: Optional[tuple[int, int]] = None

    @property
    def leaves_mouse_alone(self) -> bool:
        """
        True when reeling in is a click "wherever the cursor is" (mouse
        binding with move-to-bobber off). The bot then never moves the
        cursor -- not even to park it -- since the user placed it over the
        game on purpose, and a parked cursor could even be outside the game
        window (e.g. on the laptop's own desktop when using RustDesk).
        """
        return self.reel_binding.is_mouse and not self.settings.move_mouse_to_bobber

    @handle_errors()
    def cast_fishing_line(self) -> None:
        """Sends the configured cast binding (default: press 1)."""
        focus_game_window(wow_window_title_substring)
        logger.info("Casting fishing line (%s)", self.cast_binding.describe())
        perform_binding(self.cast_binding, press_duration=key_press_duration,
                        hold_delay=reel_modifier_press_delay, release_delay=reel_modifier_release_delay)

    @handle_errors()
    def reel_in_bobber(self, bobber_position: tuple[int, int]) -> None:
        """
        Sends the configured reel-in binding (default: Shift+right-click
        on the bobber -- WoW's auto-loot click, which reels in and loots
        in one action).

        For a mouse binding with "move mouse to bobber" on, the cursor is
        moved onto `bobber_position` first (and, if configured, a few
        nearby points via `reel_click_spray_offsets`). With it off -- e.g.
        an addon that reels in on a click anywhere -- the click happens
        wherever the cursor is. A key binding is just pressed.

        The mouse is deliberately NOT moved away afterwards: the loot
        window opens right under the click point, and loot_at() clicks
        that same spot. Call park_mouse() once looting is done.
        """
        focus_game_window(wow_window_title_substring)
        binding = self.reel_binding
        timing = dict(move_duration=mouse_move_duration, press_duration=reel_click_hold_duration,
                      hold_delay=reel_modifier_press_delay, release_delay=reel_modifier_release_delay)

        if binding.is_mouse and self.settings.move_mouse_to_bobber:
            x, y = bobber_position
            logger.info("Reeling in at the bobber (%d, %d): %s", x, y, binding.describe())
            for offset_index, (dx, dy) in enumerate(reel_click_spray_offsets):
                perform_binding(binding, position=(x + dx, y + dy), **timing)
                if offset_index < len(reel_click_spray_offsets) - 1:
                    time.sleep(reel_click_spray_delay)
            self.last_reel_click_position = (x, y)
        else:
            where = "where the cursor is" if binding.is_mouse else "key"
            logger.info("Reeling in (%s): %s", where, binding.describe())
            perform_binding(binding, **timing)
            self.last_reel_click_position = None

    @handle_errors()
    def loot_at(self, position: tuple[int, int]) -> None:
        """
        Plain right-click (no modifier) where the reel-in click happened.
        The loot window opens right under that spot with the catch in its
        first slot, so this picks the fish up whenever auto-loot didn't.
        If auto-loot already took it, the click just lands on water.

        If the reel-in click didn't move the mouse (click-anywhere addon),
        the loot window opens under the cursor wherever it is, so the click
        happens there without moving. Skipped when reeling in is a key:
        the cursor may be parked in a screen corner, possibly outside the
        game window.
        """
        if not self.reel_binding.is_mouse:
            logger.info("Reel-in is a key, so no loot click (it only applies to a mouse reel-in).")
            return
        focus_game_window(wow_window_title_substring)
        if not self.leaves_mouse_alone:
            x, y = position
            logger.info("Clicking the loot slot under (%d, %d) in case the loot window stayed open.", x, y)
            pydirectinput.moveTo(x, y, duration=mouse_move_duration)
        else:
            logger.info("Clicking the loot slot under the cursor in case the loot window stayed open.")
        pydirectinput.mouseDown(button=reel_click_button)
        time.sleep(reel_click_hold_duration)
        pydirectinput.mouseUp(button=reel_click_button)

    @handle_errors()
    def park_mouse(self) -> None:
        """
        Moves the cursor out of the way (to `park_mouse_position`) before a
        cast and once the catch is looted, so it doesn't sit over the
        bobber, the addon's cog, or where the next loot window opens.
        Skipped when the "park mouse" setting is off, and when reeling in
        is a click wherever the cursor is (see leaves_mouse_alone).
        """
        if self.settings.park_mouse and not self.leaves_mouse_alone:
            park_x, park_y = park_mouse_position
            logger.info("Parking mouse at (%d, %d) after looting.", park_x, park_y)
            pydirectinput.moveTo(park_x, park_y, duration=park_mouse_move_duration)

