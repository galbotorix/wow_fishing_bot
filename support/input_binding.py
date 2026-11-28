"""
User-configurable input bindings, e.g. for casting and reeling in.

A binding is written as names joined with "+". Everything before the
last name is held down; the last name is pressed (a key) or clicked (a
mouse button):

    "1"                   press 1
    "ctrl+2"              hold Ctrl, press 2
    "right_click"         right-click
    "double_right_click"  double right-click
    "shift+right_click"   hold Shift, right-click (WoW's auto-loot click)
    "alt+a+right_click"   hold Alt and A, right-click

Key names are pydirectinput's (letters, digits, f1-f12, shift, ctrl, alt,
space, enter, tab, esc, up/down/left/right, ...). Note that "left" and
"right" are the ARROW keys -- mouse buttons are "left_click",
"right_click" and "middle_click" (prefix "double_" for a double click).
"""

import time
from dataclasses import dataclass
from typing import Optional

import pydirectinput

from support.app_logging import get_logger

logger = get_logger(__name__)

# Every key name pydirectinput 1.0.4 can send (its KEYBOARD_MAPPING).
VALID_KEYS = frozenset([
    'escape', 'esc', 'f1', 'f2', 'f3', 'f4', 'f5', 'f6', 'f7', 'f8', 'f9', 'f10', 'f11', 'f12',
    'printscreen', 'prntscrn', 'prtsc', 'prtscr', 'scrolllock', 'pause', '`',
    '1', '2', '3', '4', '5', '6', '7', '8', '9', '0', '-', '=', 'backspace', 'insert', 'home', 'pageup',
    'pagedown', 'numlock', 'divide', 'multiply', 'subtract', 'add', 'decimal', 'tab',
    'q', 'w', 'e', 'r', 't', 'y', 'u', 'i', 'o', 'p', '[', ']', '\\', 'del', 'delete', 'end', 'capslock',
    'a', 's', 'd', 'f', 'g', 'h', 'j', 'k', 'l', ';', 'enter', 'return', 'shift', 'shiftleft',
    'z', 'x', 'c', 'v', 'b', 'n', 'm', ',', '.', '/', 'shiftright', 'ctrl', 'ctrlleft', 'win', 'winleft',
    'alt', 'altleft', 'space', 'altright', 'winright', 'apps', 'ctrlright', 'up', 'left', 'down', 'right',
])

# Friendly spellings accepted in addition to the names above.
KEY_ALIASES = {
    'control': 'ctrl', 'spacebar': 'space', 'escape': 'esc', 'windows': 'win', 'menu': 'apps',
    'arrow_up': 'up', 'arrow_down': 'down', 'arrow_left': 'left', 'arrow_right': 'right',
}

# mouse token -> (pydirectinput button, number of clicks)
MOUSE_ACTIONS = {
    'left_click': ('left', 1), 'right_click': ('right', 1), 'middle_click': ('middle', 1),
    'double_left_click': ('left', 2), 'double_right_click': ('right', 2), 'double_middle_click': ('middle', 2),
}
MOUSE_ALIASES = {
    'lmb': 'left_click', 'rmb': 'right_click', 'mmb': 'middle_click',
    'left_mouse': 'left_click', 'right_mouse': 'right_click', 'middle_mouse': 'middle_click',
    'double_lmb': 'double_left_click', 'double_rmb': 'double_right_click', 'double_mmb': 'double_middle_click',
}

MODIFIER_KEYS = ('ctrl', 'ctrlleft', 'ctrlright', 'shift', 'shiftleft', 'shiftright',
                 'alt', 'altleft', 'altright', 'win', 'winleft', 'winright')


class InvalidBindingError(ValueError):
    """Raised for a binding text that can't be parsed; the message says what's wrong."""


@dataclass(frozen=True)
class InputBinding:
    held_keys: tuple[str, ...] = ()
    key: Optional[str] = None            # pressed key, if this binding ends in a key
    mouse_button: Optional[str] = None   # "left" / "right" / "middle", if it ends in a click
    clicks: int = 1                      # 2 for a double click

    @property
    def is_mouse(self) -> bool:
        return self.mouse_button is not None

    def __str__(self) -> str:
        """Canonical text form, e.g. 'alt+a+right_click'."""
        if self.is_mouse:
            last = ('double_' if self.clicks == 2 else '') + f'{self.mouse_button}_click'
        else:
            last = self.key
        return '+'.join(list(self.held_keys) + [last])

    def describe(self) -> str:
        """Human-readable form for the GUI, e.g. 'hold Alt + A, double right-click'."""
        if self.is_mouse:
            action = ('double ' if self.clicks == 2 else '') + f'{self.mouse_button}-click'
        else:
            action = f'press {self.key.upper() if len(self.key) == 1 else self.key}'
        if self.held_keys:
            held = ' + '.join(k.capitalize() if len(k) > 1 else k.upper() for k in self.held_keys)
            return f'hold {held}, {action}'
        return action


def _normalize_token(token: str) -> str:
    token = token.strip().lower()
    if token == ' ':
        return 'space'
    token = '_'.join(token.split())  # "double right click" -> "double_right_click"
    token = MOUSE_ALIASES.get(token, token)
    return KEY_ALIASES.get(token, token)


def parse_binding(text: str) -> InputBinding:
    """Parses e.g. 'alt+a+right_click' into an InputBinding. Raises InvalidBindingError."""
    if text is None or not str(text).strip():
        raise InvalidBindingError("empty -- enter a key (e.g. 1) or a click (e.g. right_click)")
    raw_tokens = str(text).split('+')
    if any(not t.strip() for t in raw_tokens):
        raise InvalidBindingError(f"'{text}' has an empty part (use 'add' for the numpad + key)")
    tokens = [_normalize_token(t) for t in raw_tokens]

    mouse_positions = [i for i, t in enumerate(tokens) if t in MOUSE_ACTIONS]
    if len(mouse_positions) > 1:
        raise InvalidBindingError("only one mouse click per binding")
    if mouse_positions and mouse_positions[0] != len(tokens) - 1:
        raise InvalidBindingError("the mouse click must come last, e.g. shift+right_click")

    keys = tokens[:-1] if mouse_positions else tokens
    for key in keys:
        if key not in VALID_KEYS:
            hint = " (for mouse buttons use left_click / right_click / middle_click)" \
                if key in ('mouse', 'click', 'right_button', 'left_button') else ""
            raise InvalidBindingError(f"unknown key '{key}'{hint}")
    if len(set(tokens)) != len(tokens):
        raise InvalidBindingError(f"'{text}' repeats a key")

    if mouse_positions:
        button, clicks = MOUSE_ACTIONS[tokens[-1]]
        return InputBinding(held_keys=tuple(keys), mouse_button=button, clicks=clicks)
    return InputBinding(held_keys=tuple(keys[:-1]), key=keys[-1])


def perform_binding(binding: InputBinding,
                    position: Optional[tuple[int, int]] = None,
                    move_duration: float = 0.05,
                    press_duration: float = 0.04,
                    hold_delay: float = 0.05,
                    release_delay: float = 0.05,
                    double_click_gap: float = 0.05) -> None:
    """
    Sends `binding`. Held keys go down first (with a short delay, since
    some games poll modifier state and miss a just-pressed key), then the
    key press or mouse click(s), then the held keys are released in
    reverse order -- always, even if something fails midway.

    For a mouse binding, `position` (absolute screen coordinates) moves
    the cursor there first; with no position it clicks wherever the
    cursor is.
    """
    for held in binding.held_keys:
        pydirectinput.keyDown(held)
    try:
        if binding.held_keys:
            time.sleep(hold_delay)

        if binding.is_mouse:
            if position is not None:
                pydirectinput.moveTo(position[0], position[1], duration=move_duration)
                if binding.held_keys:
                    time.sleep(hold_delay)
            for click_index in range(binding.clicks):
                pydirectinput.mouseDown(button=binding.mouse_button)
                time.sleep(press_duration)
                pydirectinput.mouseUp(button=binding.mouse_button)
                if click_index < binding.clicks - 1:
                    time.sleep(double_click_gap)
        else:
            pydirectinput.keyDown(binding.key)
            time.sleep(press_duration)
            pydirectinput.keyUp(binding.key)

        if binding.held_keys:
            time.sleep(release_delay)
    finally:
        for held in reversed(binding.held_keys):
            pydirectinput.keyUp(held)
