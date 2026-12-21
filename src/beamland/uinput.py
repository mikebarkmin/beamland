"""Minimal virtual absolute pointer via /dev/uinput (no python-evdev needed).

The device has ABS_X/ABS_Y (0..65535 over the whole compositor layout),
three mouse buttons and a (hi-res) scroll wheel. udev classifies it like a
VM "tablet mouse"; libinput delivers absolute pointer motion.
Needs write access to /dev/uinput (group "input" on most distros).
"""
from __future__ import annotations

import fcntl
import os
import struct

EV_SYN, EV_KEY, EV_REL, EV_ABS = 0x00, 0x01, 0x02, 0x03
SYN_REPORT = 0
KEY_LEFTCTRL = 29
BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112
REL_HWHEEL, REL_WHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES = 0x06, 0x08, 0x0B, 0x0C
ABS_X, ABS_Y = 0x00, 0x01
ABS_MAX = 65535

UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_SET_ABSBIT = 0x40045567
UI_DEV_SETUP = 0x405C5503
UI_ABS_SETUP = 0x401C5504
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
BUS_VIRTUAL = 0x06


class VirtualPointer:
    def __init__(self, name: str = "Beamland touch-back", *, gestures: bool = False) -> None:
        try:
            self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except PermissionError as e:
            raise PermissionError(
                "no write access to /dev/uinput; add yourself to the 'input' group "
                "(sudo usermod -aG input $USER, then log in again)") from e
        for ev in (EV_KEY, EV_REL, EV_ABS):
            fcntl.ioctl(self.fd, UI_SET_EVBIT, ev)
        # A two-button device triggers libinput middle-button emulation.
        # Its 50 ms wait lets motion overtake pen-down and clips stroke starts.
        for key in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE):
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, key)
        if gestures:
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, KEY_LEFTCTRL)
        for rel in (REL_WHEEL, REL_HWHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES):
            fcntl.ioctl(self.fd, UI_SET_RELBIT, rel)
        for code in (ABS_X, ABS_Y):
            fcntl.ioctl(self.fd, UI_SET_ABSBIT, code)
            fcntl.ioctl(self.fd, UI_ABS_SETUP,
                        struct.pack("HxxIiiiii", code, 0, 0, ABS_MAX, 0, 0, 0))
        setup = struct.pack("HHHH80sI", BUS_VIRTUAL, 0x1209, 0xC5C5, 1,
                            name.encode()[:79], 0)
        fcntl.ioctl(self.fd, UI_DEV_SETUP, setup)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        self.left = self.right = self.middle = False
        self._wheel_acc = [0, 0]   # hi-res remainder (v, h), 120 = one notch

    def _emit(self, events: list[tuple[int, int, int]]) -> None:
        data = b"".join(struct.pack("llHHi", 0, 0, t, c, v) for t, c, v in events)
        data += struct.pack("llHHi", 0, 0, EV_SYN, SYN_REPORT, 0)
        os.write(self.fd, data)

    def move(self, x: int, y: int) -> None:
        self._emit([(EV_ABS, ABS_X, _clamp(x)), (EV_ABS, ABS_Y, _clamp(y))])

    def button(self, btn: int, down: bool) -> None:
        if btn == BTN_LEFT:
            if self.left == down:
                return
            self.left = down
        elif btn == BTN_RIGHT:
            if self.right == down:
                return
            self.right = down
        elif btn == BTN_MIDDLE:
            if self.middle == down:
                return
            self.middle = down
        self._emit([(EV_KEY, btn, 1 if down else 0)])

    def click(self, btn: int = BTN_LEFT, count: int = 1) -> None:
        for _ in range(count):
            self._emit([(EV_KEY, btn, 1)])
            self._emit([(EV_KEY, btn, 0)])
        if btn == BTN_LEFT:
            self.left = False
        else:
            self.right = False

    def scroll(self, v_hires: int, h_hires: int = 0) -> None:
        """Scroll by hi-res units (120 = one wheel notch); positive v = up, positive h = right."""
        events = []
        for i, (val, hi, lo) in enumerate(((v_hires, REL_WHEEL_HI_RES, REL_WHEEL),
                                           (h_hires, REL_HWHEEL_HI_RES, REL_HWHEEL))):
            if not val:
                continue
            events.append((EV_REL, hi, val))
            self._wheel_acc[i] += val
            notches = int(self._wheel_acc[i] / 120)
            if notches:
                events.append((EV_REL, lo, notches))
                self._wheel_acc[i] -= notches * 120
        if events:
            self._emit(events)

    def zoom(self, steps: int) -> None:
        # Keep Ctrl local to this wheel pulse, even if the board loses an UP.
        self._emit([(EV_KEY, KEY_LEFTCTRL, 1)])
        try:
            self.scroll(120 * steps)
        finally:
            self._emit([(EV_KEY, KEY_LEFTCTRL, 0)])

    def release_all(self) -> None:
        self.button(BTN_LEFT, False)
        self.button(BTN_RIGHT, False)
        self.button(BTN_MIDDLE, False)

    def close(self) -> None:
        try:
            self.release_all()
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        finally:
            os.close(self.fd)


def _clamp(v: int) -> int:
    return max(0, min(ABS_MAX, int(v)))
