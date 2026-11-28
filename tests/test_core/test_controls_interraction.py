from unittest.mock import MagicMock, call

import pytest

import core.controls_interaction as controls_interaction_module
import support.input_binding as input_binding_module
from support.constants import fishing_keybind, key_press_duration, mouse_move_duration, \
    reel_click_button, reel_click_modifier_key, reel_modifier_press_delay, reel_click_hold_duration, \
    reel_modifier_release_delay, reel_click_spray_offsets, reel_click_spray_delay, park_mouse_position, \
    park_mouse_move_duration, wow_window_title_substring


@pytest.fixture(autouse=True)
def mock_pydirectinput(monkeypatch):
    """
    Replaces pydirectinput with a MagicMock for every test in this module,
    so no real keyboard/mouse input is ever sent during tests.
    """
    mock = MagicMock()
    monkeypatch.setattr(controls_interaction_module, "pydirectinput", mock)
    monkeypatch.setattr(input_binding_module, "pydirectinput", mock)  # bindings send input from there
    return mock


@pytest.fixture(autouse=True)
def mock_sleep(monkeypatch):
    """Avoids real delays from time.sleep() during tests."""
    mock = MagicMock()
    monkeypatch.setattr(controls_interaction_module.time, "sleep", mock)
    return mock


@pytest.fixture(autouse=True)
def mock_focus_window(monkeypatch):
    """
    Replaces the real window-focusing call with a MagicMock, so tests
    never actually enumerate/focus windows on the real desktop.
    """
    mock = MagicMock(return_value=True)
    monkeypatch.setattr(controls_interaction_module, "focus_game_window", mock)
    return mock


def test_cast_fishing_line_presses_and_releases_the_configured_key(objects, mock_pydirectinput, mock_sleep):
    """
    cast_fishing_line() must press down the configured fishing keybind,
    hold it for key_press_duration, then release it -- in that order.
    """
    controls_interaction = objects['controls_interaction']

    controls_interaction.cast_fishing_line()

    mock_pydirectinput.keyDown.assert_called_once_with(fishing_keybind)
    mock_sleep.assert_called_once_with(key_press_duration)
    mock_pydirectinput.keyUp.assert_called_once_with(fishing_keybind)

    # Verify strict ordering: keyDown -> sleep -> keyUp
    assert mock_pydirectinput.mock_calls.index(call.keyDown(fishing_keybind)) < \
           mock_pydirectinput.mock_calls.index(call.keyUp(fishing_keybind))


def test_reel_in_bobber_sprays_clicks_around_the_detected_position(objects, mock_pydirectinput, mock_sleep):
    """
    reel_in_bobber() must hold the modifier key once, then try every
    configured nearby offset point (moveTo -> press+release the mouse
    button, with timed delays), finally releasing the modifier key only
    after all spray points have been attempted. This greatly increases
    the odds of landing on WoW's tiny fishing bobber hitbox.
    """
    controls_interaction = objects['controls_interaction']
    position = (123, 456)

    controls_interaction.reel_in_bobber(position)

    expected_spray_moves = [
        call(123 + dx, 456 + dy, duration=mouse_move_duration) for dx, dy in reel_click_spray_offsets
    ]
    # No extra move at the end: the mouse stays put for loot_at().
    assert mock_pydirectinput.moveTo.call_args_list == expected_spray_moves

    mock_pydirectinput.keyDown.assert_called_once_with(reel_click_modifier_key)
    assert mock_pydirectinput.mouseDown.call_count == len(reel_click_spray_offsets)
    assert mock_pydirectinput.mouseUp.call_count == len(reel_click_spray_offsets)
    mock_pydirectinput.mouseDown.assert_called_with(button=reel_click_button)
    mock_pydirectinput.mouseUp.assert_called_with(button=reel_click_button)
    mock_pydirectinput.keyUp.assert_called_once_with(reel_click_modifier_key)

    # keyDown(shift) happens before the first click, keyUp(shift) is the
    # very last action (the mouse is not parked here any more).
    mock_calls = mock_pydirectinput.mock_calls
    assert mock_calls.index(call.keyDown(reel_click_modifier_key)) < \
           mock_calls.index(call.mouseDown(button=reel_click_button))
    assert mock_calls[-1] == call.keyUp(reel_click_modifier_key)

    mock_sleep.assert_any_call(reel_modifier_press_delay)
    mock_sleep.assert_any_call(reel_click_hold_duration)
    mock_sleep.assert_any_call(reel_modifier_release_delay)
    mock_sleep.assert_any_call(reel_click_spray_delay)


def test_reel_in_bobber_leaves_mouse_on_the_bobber(objects, mock_pydirectinput):
    """
    reel_in_bobber() must NOT move the mouse away afterwards: the loot
    window opens under the click point, and loot_at() needs that spot.
    """
    controls_interaction = objects['controls_interaction']

    controls_interaction.reel_in_bobber((123, 456))

    park_x, park_y = park_mouse_position
    assert call(park_x, park_y, duration=park_mouse_move_duration) not in mock_pydirectinput.moveTo.call_args_list


def test_loot_at_right_clicks_without_shift(objects, mock_pydirectinput):
    controls_interaction = objects['controls_interaction']

    controls_interaction.loot_at((123, 456))

    mock_pydirectinput.moveTo.assert_called_once_with(123, 456, duration=mouse_move_duration)
    mock_pydirectinput.mouseDown.assert_called_once_with(button=reel_click_button)
    mock_pydirectinput.mouseUp.assert_called_once_with(button=reel_click_button)
    mock_pydirectinput.keyDown.assert_not_called()


def test_park_mouse_moves_to_park_position(objects, mock_pydirectinput):
    controls_interaction = objects['controls_interaction']

    controls_interaction.park_mouse()

    park_x, park_y = park_mouse_position
    mock_pydirectinput.moveTo.assert_called_once_with(park_x, park_y, duration=park_mouse_move_duration)


def test_reel_in_bobber_does_not_park_mouse_if_click_fails(objects, mock_pydirectinput):
    """
    If the click sequence fails partway through, the mouse must not be
    parked afterward (the exception propagates before reaching that step).
    """
    controls_interaction = objects['controls_interaction']
    mock_pydirectinput.mouseDown.side_effect = RuntimeError("simulated click failure")

    with pytest.raises(RuntimeError):
        controls_interaction.reel_in_bobber((10, 20))

    park_x, park_y = park_mouse_position
    for call_args in mock_pydirectinput.moveTo.call_args_list:
        assert call_args != call(park_x, park_y, duration=park_mouse_move_duration)


def test_reel_in_bobber_releases_modifier_key_even_if_click_fails(objects, mock_pydirectinput):
    """
    If pydirectinput.mouseDown() raises, the modifier key must still be
    released afterward (no stuck Shift key), even though the exception
    then propagates (handle_errors default is reraise=True).
    """
    controls_interaction = objects['controls_interaction']
    mock_pydirectinput.mouseDown.side_effect = RuntimeError("simulated click failure")

    with pytest.raises(RuntimeError):
        controls_interaction.reel_in_bobber((10, 20))

    mock_pydirectinput.keyUp.assert_called_once_with(reel_click_modifier_key)


def test_cast_fishing_line_focuses_wow_window_before_pressing_key(objects, mock_focus_window):
    """
    cast_fishing_line() must bring the WoW window to the foreground
    before sending the key press, so input reliably reaches the game
    even if this app's own GUI currently has OS focus.
    """
    controls_interaction = objects['controls_interaction']

    controls_interaction.cast_fishing_line()

    mock_focus_window.assert_called_once_with(wow_window_title_substring)


def test_reel_in_bobber_focuses_wow_window_before_clicking(objects, mock_focus_window):
    """
    reel_in_bobber() must bring the WoW window to the foreground before
    moving the mouse and clicking.
    """
    controls_interaction = objects['controls_interaction']

    controls_interaction.reel_in_bobber((10, 20))

    mock_focus_window.assert_called_once_with(wow_window_title_substring)


def test_cast_fishing_line_propagates_errors_via_handle_errors(objects, mock_pydirectinput):
    """
    Any underlying pydirectinput failure should propagate out of
    cast_fishing_line() (handle_errors default reraise=True), rather
    than being silently swallowed.
    """
    controls_interaction = objects['controls_interaction']
    mock_pydirectinput.keyDown.side_effect = OSError("simulated input failure")

    with pytest.raises(OSError):
        controls_interaction.cast_fishing_line()


# ----- Custom controls (chosen in the GUI) -----------------------------------------

from core.controls_interaction import ControlsInteraction
from support.user_settings import UserSettings


def make(**settings):
    return ControlsInteraction(UserSettings(**settings))


def test_custom_cast_combo(mock_pydirectinput):
    make(cast_binding="ctrl+2").cast_fishing_line()

    assert mock_pydirectinput.mock_calls == [call.keyDown("ctrl"), call.keyDown("2"), call.keyUp("2"),
                                             call.keyUp("ctrl")]


def test_custom_cast_can_be_a_click(mock_pydirectinput):
    make(cast_binding="middle_click").cast_fishing_line()

    mock_pydirectinput.mouseDown.assert_called_once_with(button="middle")
    mock_pydirectinput.moveTo.assert_not_called()  # casting never moves the mouse


def test_reel_combo_moves_to_bobber_when_enabled(mock_pydirectinput, monkeypatch):
    monkeypatch.setattr(controls_interaction_module, "reel_click_spray_offsets", [(0, 0)])
    make(reel_binding="alt+a+double_right_click", move_mouse_to_bobber=True).reel_in_bobber((300, 400))

    assert mock_pydirectinput.mock_calls == [
        call.keyDown("alt"), call.keyDown("a"),
        call.moveTo(300, 400, duration=mouse_move_duration),
        call.mouseDown(button="right"), call.mouseUp(button="right"),
        call.mouseDown(button="right"), call.mouseUp(button="right"),
        call.keyUp("a"), call.keyUp("alt"),
    ]


def test_reel_click_wherever_the_cursor_is_never_moves_the_mouse(mock_pydirectinput):
    """Click-anywhere addon: reel, loot and parking must all leave the cursor where the user put it."""
    controls = make(reel_binding="right_click", move_mouse_to_bobber=False, park_mouse=True)

    controls.park_mouse()
    controls.reel_in_bobber((300, 400))
    controls.loot_at((300, 400))
    controls.park_mouse()

    mock_pydirectinput.moveTo.assert_not_called()
    assert mock_pydirectinput.mouseDown.call_count == 2  # reel click + loot click, both in place


def test_reel_with_a_key(mock_pydirectinput):
    controls = make(reel_binding="f")

    controls.reel_in_bobber((300, 400))
    controls.loot_at((300, 400))   # no loot click for a key reel-in

    assert mock_pydirectinput.mock_calls == [call.keyDown("f"), call.keyUp("f")]


def test_park_mouse_can_be_turned_off(mock_pydirectinput):
    make(park_mouse=False).park_mouse()

    mock_pydirectinput.moveTo.assert_not_called()


def test_default_controls_unchanged(mock_pydirectinput, monkeypatch):
    """No settings = the original behaviour: press 1; Shift+right-click on the bobber."""
    monkeypatch.setattr(controls_interaction_module, "reel_click_spray_offsets", [(0, 0)])
    controls = ControlsInteraction()

    controls.cast_fishing_line()
    controls.reel_in_bobber((5, 6))

    assert mock_pydirectinput.mock_calls == [
        call.keyDown("1"), call.keyUp("1"),
        call.keyDown("shift"), call.moveTo(5, 6, duration=mouse_move_duration),
        call.mouseDown(button="right"), call.mouseUp(button="right"), call.keyUp("shift"),
    ]
