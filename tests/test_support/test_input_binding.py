from unittest.mock import MagicMock, call

import pytest

import support.input_binding as input_binding_module
from support.input_binding import parse_binding, perform_binding, InputBinding, InvalidBindingError


# ----- parsing -------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("1", InputBinding(key="1")),
    ("F", InputBinding(key="f")),
    ("ctrl+2", InputBinding(held_keys=("ctrl",), key="2")),
    ("right_click", InputBinding(mouse_button="right")),
    ("double_right_click", InputBinding(mouse_button="right", clicks=2)),
    ("shift+right_click", InputBinding(held_keys=("shift",), mouse_button="right")),
    ("alt+a+right_click", InputBinding(held_keys=("alt", "a"), mouse_button="right")),
    ("Alt + A + Right Click", InputBinding(held_keys=("alt", "a"), mouse_button="right")),
    ("control+double right click", InputBinding(held_keys=("ctrl",), mouse_button="right", clicks=2)),
    ("rmb", InputBinding(mouse_button="right")),
    ("left_click", InputBinding(mouse_button="left")),
    ("middle_click", InputBinding(mouse_button="middle")),
    ("right", InputBinding(key="right")),  # the ARROW key, not the mouse button
    ("space", InputBinding(key="space")),
])
def test_parse_valid_bindings(text, expected):
    assert parse_binding(text) == expected


@pytest.mark.parametrize("text, message_part", [
    ("", "empty"),
    ("   ", "empty"),
    ("ctrl+", "empty part"),
    ("mouse", "unknown key 'mouse'"),
    ("hyper+1", "unknown key 'hyper'"),
    ("right_click+shift", "must come last"),
    ("right_click+left_click", "only one mouse click"),
    ("shift+shift", "repeats"),
])
def test_parse_invalid_bindings_explain_the_problem(text, message_part):
    with pytest.raises(InvalidBindingError) as error:
        parse_binding(text)
    assert message_part in str(error.value)


@pytest.mark.parametrize("text", ["1", "ctrl+2", "shift+right_click", "alt+a+double_right_click", "middle_click"])
def test_text_form_round_trips(text):
    assert str(parse_binding(text)) == text


def test_describe_is_readable():
    assert parse_binding("1").describe() == "press 1"
    assert parse_binding("shift+right_click").describe() == "hold Shift, right-click"
    assert parse_binding("alt+a+double_right_click").describe() == "hold Alt + A, double right-click"


# ----- sending input -------------------------------------------------------------

@pytest.fixture
def mock_pydirectinput(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(input_binding_module, "pydirectinput", mock)
    monkeypatch.setattr(input_binding_module.time, "sleep", MagicMock())
    return mock


def test_key_binding_presses_and_releases_the_key(mock_pydirectinput):
    perform_binding(parse_binding("1"))

    assert mock_pydirectinput.mock_calls == [call.keyDown("1"), call.keyUp("1")]


def test_combo_holds_keys_around_the_press_and_releases_in_reverse(mock_pydirectinput):
    perform_binding(parse_binding("alt+a+right_click"), position=(10, 20), move_duration=0.1)

    assert mock_pydirectinput.mock_calls == [
        call.keyDown("alt"), call.keyDown("a"),
        call.moveTo(10, 20, duration=0.1),
        call.mouseDown(button="right"), call.mouseUp(button="right"),
        call.keyUp("a"), call.keyUp("alt"),
    ]


def test_double_click_clicks_twice(mock_pydirectinput):
    perform_binding(parse_binding("double_right_click"))

    assert mock_pydirectinput.mock_calls == [
        call.mouseDown(button="right"), call.mouseUp(button="right"),
        call.mouseDown(button="right"), call.mouseUp(button="right"),
    ]


def test_click_without_position_does_not_move_the_mouse(mock_pydirectinput):
    perform_binding(parse_binding("shift+right_click"))

    mock_pydirectinput.moveTo.assert_not_called()


def test_held_keys_are_released_even_if_the_click_fails(mock_pydirectinput):
    mock_pydirectinput.mouseDown.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError):
        perform_binding(parse_binding("ctrl+shift+right_click"))

    assert mock_pydirectinput.keyUp.call_args_list == [call("shift"), call("ctrl")]
