import json

from support.constants import fishing_keybind, reel_click_modifier_key, reel_click_button
from support.user_settings import UserSettings


def test_defaults_match_the_original_behaviour():
    settings = UserSettings()
    assert settings.cast_binding == fishing_keybind
    assert settings.reel_binding == f"{reel_click_modifier_key}+{reel_click_button}_click"
    assert settings.move_mouse_to_bobber is True
    assert settings.validation_errors() == {}


def test_save_and_load_round_trip(tmp_path):
    path = tmp_path / "user_settings.json"
    original = UserSettings(cast_binding="ctrl+2", reel_binding="alt+a+double_right_click",
                            move_mouse_to_bobber=False, loot_click_after_reel=False, park_mouse=False)

    original.save(path)

    assert UserSettings.load(path) == original


def test_missing_file_gives_defaults(tmp_path):
    assert UserSettings.load(tmp_path / "nope.json") == UserSettings()


def test_corrupt_file_gives_defaults(tmp_path):
    path = tmp_path / "user_settings.json"
    path.write_text("{not json", encoding="utf-8")

    assert UserSettings.load(path) == UserSettings()


def test_bad_entries_fall_back_individually(tmp_path):
    """One bad value must not throw away the others, and must never stop the bot from starting."""
    path = tmp_path / "user_settings.json"
    path.write_text(json.dumps({
        "cast_binding": "mouse",            # invalid binding -> default
        "reel_binding": "right_click",      # fine
        "move_mouse_to_bobber": "yes",      # wrong type -> default
        "park_mouse": False,                # fine
        "something_else": 123,              # unknown -> ignored
    }), encoding="utf-8")

    settings = UserSettings.load(path)

    assert settings.cast_binding == UserSettings().cast_binding
    assert settings.reel_binding == "right_click"
    assert settings.move_mouse_to_bobber is True
    assert settings.park_mouse is False


def test_validation_errors_name_the_field():
    errors = UserSettings(cast_binding="", reel_binding="right_click+shift").validation_errors()
    assert set(errors) == {"cast_binding", "reel_binding"}
