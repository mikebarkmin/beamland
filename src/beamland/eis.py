"""Optional libei sender for portal streams with a matching EIS region."""
import ctypes as C
import logging
import select
import threading
import time

from .portal import KEYBOARD
from .uinput import KEY_LEFTCTRL

log = logging.getLogger(__name__)
DISCONNECT, SEAT_ADDED, REMOVED, PAUSED, RESUMED = 2, 3, 6, 7, 8
ABSOLUTE, KEYS, SCROLL, BUTTON = 2, 4, 16, 32


def _library():
    lib = C.CDLL("libei.so.1")
    ptr, uint, double = C.c_void_p, C.c_uint32, C.c_double

    def bind(name, result, *args):
        fn = getattr(lib, "ei_" + name)
        fn.restype = result
        fn.argtypes = [ptr, *args]

    for name in ("new_sender", "get_event", "event_get_device", "event_get_seat",
                 "device_ref", "device_unref", "event_unref", "unref"):
        bind(name, ptr)
    bind("setup_backend_fd", C.c_int, C.c_int)
    bind("get_fd", C.c_int)
    bind("dispatch", None)
    bind("now", C.c_uint64)
    bind("event_get_type", C.c_int)
    bind("seat_bind_capabilities", None)  # variadic, NULL terminated
    bind("device_has_capability", C.c_bool, uint)
    bind("device_get_region", ptr, C.c_size_t)
    bind("region_get_mapping_id", C.c_char_p)
    for name in ("x", "y", "width", "height"):
        bind("region_get_" + name, uint)
    bind("device_start_emulating", None, uint)
    bind("device_stop_emulating", None)
    bind("device_frame", None, C.c_uint64)
    bind("device_pointer_motion_absolute", None, double, double)
    bind("device_button_button", None, uint, C.c_bool)
    bind("device_keyboard_key", None, uint, C.c_bool)
    bind("device_scroll_discrete", None, C.c_int32, C.c_int32)
    return lib


class Sender:
    def __init__(self, session):
        self.lib = lib = _library()
        self.mapping = session.stream.mapping_id.encode()
        self.caps = [ABSOLUTE, BUTTON, SCROLL]
        if session.granted & KEYBOARD:
            self.caps.append(KEYS)
        self.devices = {}
        self.sequence = 0
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.ctx = lib.ei_new_sender(None)
        try:
            fd = session.connect_eis()
        except Exception:
            lib.ei_unref(self.ctx)
            raise
        # After ConnectToEIS, the portal forbids Notify* even if setup fails.
        self.ready = False
        self.worker = None
        if lib.ei_setup_backend_fd(self.ctx, fd) < 0:
            return
        self.fd = lib.ei_get_fd(self.ctx)
        deadline = time.monotonic() + 2
        while not self.stopped.is_set():
            self._dispatch()
            if all(cap in self.devices for cap in self.caps):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.fd], [], [], remaining)[0]:
                break
        self.ready = ABSOLUTE in self.devices and BUTTON in self.devices
        self.keyboard = KEYS in self.devices
        if self.ready:
            self.worker = threading.Thread(target=self._listen, daemon=True)
            self.worker.start()

    def _listen(self):
        while not self.stopped.is_set():
            if select.select([self.fd], [], [], 0.1)[0]:
                with self.lock:
                    self._dispatch()

    def _dispatch(self):
        lib = self.lib
        lib.ei_dispatch(self.ctx)
        while event := lib.ei_get_event(self.ctx):
            try:
                kind = lib.ei_event_get_type(event)
                if kind == DISCONNECT:
                    self.stopped.set()
                    log.warning("libei disconnected, touch-back disabled")
                    return
                if kind == SEAT_ADDED:
                    lib.ei_seat_bind_capabilities(lib.ei_event_get_seat(event), *self.caps, None)
                elif kind == RESUMED:
                    self._resume(lib.ei_event_get_device(event))
                elif kind in (PAUSED, REMOVED):
                    dev = lib.ei_event_get_device(event)
                    for cap in list(self.devices):
                        if self.devices[cap] == dev:
                            lib.ei_device_unref(self.devices.pop(cap))
            finally:
                lib.ei_event_unref(event)

    def _resume(self, dev):
        lib = self.lib
        caps = [c for c in self.caps if c not in self.devices
                and lib.ei_device_has_capability(dev, c)]
        if ABSOLUTE in caps:
            i = 0
            while region := lib.ei_device_get_region(dev, i):
                if lib.ei_region_get_mapping_id(region) == self.mapping:
                    self.rect = (lib.ei_region_get_x(region), lib.ei_region_get_y(region),
                                 lib.ei_region_get_width(region), lib.ei_region_get_height(region))
                    break
                i += 1
            else:
                return
        if caps:
            self.sequence += 1
            lib.ei_device_start_emulating(dev, self.sequence)
            for cap in caps:
                self.devices[cap] = lib.ei_device_ref(dev)

    def _send(self, cap, emit, *args):
        with self.lock:
            dev = self.devices.get(cap)
            if self.stopped.is_set() or not dev or ABSOLUTE not in self.devices:
                return
            if cap == ABSOLUTE:
                x, y, w, h = self.rect
                args = (x + args[0] * (w - 1), y + args[1] * (h - 1))
            emit(dev, *args)
            self.lib.ei_device_frame(dev, self.lib.ei_now(self.ctx))

    def move(self, x, y):
        self._send(ABSOLUTE, self.lib.ei_device_pointer_motion_absolute, x, y)

    def button(self, btn, down):
        self._send(BUTTON, self.lib.ei_device_button_button, btn, down)

    def scroll(self, x, y):
        self._send(SCROLL, self.lib.ei_device_scroll_discrete, x, y)

    def ctrl(self, down):
        self._send(KEYS, self.lib.ei_device_keyboard_key, KEY_LEFTCTRL, down)

    def close(self):
        self.stopped.set()
        if self.worker:
            self.worker.join()
        for dev in set(self.devices.values()):
            self.lib.ei_device_stop_emulating(dev)
        for dev in self.devices.values():
            self.lib.ei_device_unref(dev)
        self.lib.ei_unref(self.ctx)
