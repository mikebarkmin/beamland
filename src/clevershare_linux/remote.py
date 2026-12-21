"""Pointer input scoped to a RemoteDesktop + ScreenCast portal session."""
from __future__ import annotations

import logging

from .portal import BUS_NAME, KEYBOARD, OBJECT_PATH, POINTER, REMOTE, PortalError
from .uinput import ABS_MAX, BTN_LEFT, KEY_LEFTCTRL

log = logging.getLogger(__name__)


def create_pointer(session, backend):
    if not session.granted & POINTER:
        return None
    if (backend != "dbus" and session.stream.mapping_id
            and session._property("version", REMOTE) >= 2):
        from .eis import Sender
        try:
            sender = Sender(session)
        except (OSError, AttributeError, PortalError) as e:
            # No EIS connection was established. Notify* is still allowed.
            log.info("libei unavailable: %s", e)
        else:
            if sender.ready:
                log.info("touch-back via libei")
                return RemotePointer(sender)
            sender.close()
            log.warning("libei could not match the selected stream. Try --input-backend dbus")
            return None
    if not session.stream.size:
        log.warning("portal did not report logical dimensions for pointer input")
        return None
    log.info("touch-back via RemoteDesktop D-Bus")
    return RemotePointer(Notifications(session))


class RemotePointer:
    def __init__(self, sender):
        self.sender = sender
        self.pressed = set()

    def move(self, x, y):
        self.sender.move(max(0, min(x / ABS_MAX, 1)), max(0, min(y / ABS_MAX, 1)))

    def button(self, btn, down):
        if (btn in self.pressed) != down:
            self.sender.button(btn, down)
            if down:
                self.pressed.add(btn)
            else:
                self.pressed.remove(btn)

    def click(self, btn=BTN_LEFT, count=1):
        for _ in range(count):
            self.button(btn, True)
            self.button(btn, False)

    def scroll(self, v_hires, h_hires=0):
        self.sender.scroll(h_hires, -v_hires)

    def zoom(self, steps):
        self.sender.ctrl(True)
        try:
            self.scroll(120 * steps)
        finally:
            self.sender.ctrl(False)

    def release_all(self):
        for btn in tuple(self.pressed):
            self.button(btn, False)

    def close(self):
        try:
            self.release_all()
        finally:
            self.sender.close()


class Notifications:
    """Queue ordered messages without waiting for a round trip per pen sample."""
    def __init__(self, session):
        self.session = session
        self.keyboard = bool(session.granted & KEYBOARD)
        self.remainder = [0, 0]

    def _notify(self, method, signature, *args):
        sc = self.session
        msg = sc.Gio.DBusMessage.new_method_call(BUS_NAME, OBJECT_PATH, REMOTE, method)
        msg.set_flags(sc.Gio.DBusMessageFlags.NO_REPLY_EXPECTED)
        msg.set_body(sc.GLib.Variant("(oa{sv}" + signature + ")", (sc.session, {}, *args)))
        sc.bus.send_message(msg, sc.Gio.DBusSendMessageFlags.NONE)

    def move(self, x, y):
        stream = self.session.stream
        w, h = stream.size
        self._notify("NotifyPointerMotionAbsolute", "udd", stream.node_id,
                     x * (w - 1), y * (h - 1))

    def button(self, btn, down):
        self._notify("NotifyPointerButton", "iu", btn, int(down))

    def ctrl(self, down):
        self._notify("NotifyKeyboardKeycode", "iu", KEY_LEFTCTRL, int(down))

    def scroll(self, x, y):
        for axis, delta in enumerate((y, x)):
            self.remainder[axis] += delta
            steps = int(self.remainder[axis] / 120)
            if steps:
                self._notify("NotifyPointerAxisDiscrete", "ui", axis, steps)
                self.remainder[axis] -= steps * 120

    def close(self):
        pass
