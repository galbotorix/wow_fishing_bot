"""
Settings the user picks in the GUI (which buttons cast / reel in, whether
the mouse moves, ...), saved to user_settings.json in the project folder
so they survive restarts and are also used by `python main.py`.

Defaults come from support/constants.py, so a fresh install behaves
exactly as before: press 1 to cast, Shift+right-click on the bobber to
reel in.
"""

import json
from dataclasses import dataclass, asdict, fields
from pathlib import Path
from typing import Optional

from support.app_logging import get_logger
from support.constants import fishing_keybind, reel_click_modifier_key, reel_click_button, \
    loot_click_after_reel, park_mouse_after_reel
from support.input_binding import parse_binding, InvalidBindingError

logger = get_logger(__name__)

SETTINGS_FILE_NAME = "user_settings.json"
DEFAULT_SETTINGS_PATH = Path(__file__).resolve().parent.parent / SETTINGS_FILE_NAME


@dataclass
class UserSettings:
    # What casts the fishing line, e.g. "1", "f", "ctrl+2".
    cast_binding: str = fishing_keybind
    # What reels in the catch, e.g. "shift+right_click", "right_click", "double_right_click", "alt+a+right_click".
    reel_binding: str = f"{reel_click_modifier_key}+{reel_click_button}_click"
    # Move the mouse onto the bobber before a reel-in click. Turn off if an
    # addon lets a click anywhere reel in (the click then happens wherever
    # the cursor is). Ignored when the reel binding is a key.
    move_mouse_to_bobber: bool = True
    # Click once more where the loot window opens, in case auto-loot didn't take the catch.
    loot_click_after_reel: bool = loot_click_after_reel
    # Move the cursor to a corner before each cast and after looting, so it
    # doesn't cover the bobber or the addon's cog.
    park_mouse: bool = park_mouse_after_reel

    def validation_errors(self) -> dict[str, str]:
        """{field name: problem} for bindings that can't be used; empty if all is well."""
        errors = {}
        for name in ("cast_binding", "reel_binding"):
            try:
                parse_binding(getattr(self, name))
            except InvalidBindingError as error:
                errors[name] = str(error)
        return errors

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "UserSettings":
        """
        Reads the settings file. Missing file -> defaults. Unknown entries
        are ignored and unusable values fall back to their default (with a
        warning), so a hand-edited file can never stop the bot starting.
        """
        path = Path(path or DEFAULT_SETTINGS_PATH)
        settings = cls()
        if not path.exists():
            return settings
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            logger.warning("Could not read %s (%s); using default controls.", path.name, error)
            return settings
        if not isinstance(data, dict):
            logger.warning("%s is not a settings object; using default controls.", path.name)
            return settings

        defaults = cls()
        for field in fields(cls):
            if field.name not in data:
                continue
            value = data[field.name]
            expected = type(getattr(defaults, field.name))
            if not isinstance(value, expected):
                logger.warning("Ignoring %s=%r in %s (expected %s).", field.name, value, path.name, expected.__name__)
                continue
            setattr(settings, field.name, value)

        for name, problem in settings.validation_errors().items():
            logger.warning("Ignoring %s=%r in %s: %s. Using the default '%s'.",
                           name, getattr(settings, name), path.name, problem, getattr(defaults, name))
            setattr(settings, name, getattr(defaults, name))
        return settings

    def save(self, path: Optional[Path] = None) -> None:
        path = Path(path or DEFAULT_SETTINGS_PATH)
        path.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        logger.info("Saved controls to %s.", path.name)
