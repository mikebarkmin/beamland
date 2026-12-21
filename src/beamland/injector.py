"""Turns touch-back events from the board into pointer input."""
from __future__ import annotations

import logging
import threading
from typing import Callable

from .protocol import Message, Touch
from .uinput import BTN_LEFT, BTN_MIDDLE, BTN_RIGHT, VirtualPointer

log = logging.getLogger(__name__)


class TouchInjector:
    """The board does gesture recognition and sends mouse semantics.

    A two-finger scroll arrives as LEFT_DOWN immediately followed (~5 ms) by
    WHEEL events, so a left press is held back for ``press_delay`` seconds and
    dropped if a WHEEL follows; otherwise scrolling would also drag/select.
    Handwriting trades that guard for immediate contact and treats a stationary
    long press (reported as RIGHT_CLICK) as a dot.
    """

    def __init__(self, pointer: VirtualPointer, mapper: Callable[[float, float], tuple[int, int]],
                 *, scroll_scale: float = 3.0, invert_scroll: bool = False,
                 press_delay: float = 0.012, handwriting: bool = False,
                 gestures: str | None = None) -> None:
        self.p = pointer
        self.map = mapper
        self.scroll_scale = scroll_scale
        self.invert = invert_scroll
        self.press_delay = press_delay
        self.handwriting = handwriting
        self.gestures = BoardGestures(pointer, gestures) if gestures else None
        self._lock = threading.Lock()
        self._pending: threading.Timer | None = None
        self._scrolling = False

    def _commit_press(self) -> None:
        with self._lock:
            if self._pending is threading.current_thread():
                self._pending = None
                self.p.button(BTN_LEFT, True)

    def stop(self) -> None:
        with self._lock:
            self._cancel_pending()

    def reset(self) -> None:
        """Between casts: release anything the board left pressed."""
        with self._lock:
            self._cancel_pending()
            self._scrolling = False
            if self.gestures:
                self.gestures.clear()
            self.p.release_all()

    def idle(self) -> None:
        """A missing UDP release must not leave the page grabbed."""
        with self._lock:
            if self.gestures and self.gestures.mode == "pan":
                self.p.button(BTN_MIDDLE, False)
                self.gestures.clear()

    def _cancel_pending(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None

    def _flush_pending(self) -> None:
        if self._pending is not None:
            self._cancel_pending()
            self.p.button(BTN_LEFT, True)

    def __call__(self, msg: Message) -> None:
        cid = msg.command_id
        d = msg.payload
        x, y = float(d.get("x", 0)), float(d.get("y", 0))
        log.debug("touch %s x=%.0f y=%.0f", Touch.NAMES.get(cid, cid), x, y)
        with self._lock:
            if self.gestures and self.gestures.handle(cid, x, y, self.map):
                return
            if cid == Touch.WHEEL:
                self._cancel_pending()
                if self.handwriting:
                    self.p.button(BTN_LEFT, False)
                self._scrolling = True
                sign = 1 if self.invert else -1
                self.p.scroll(round(sign * y * self.scroll_scale),
                              round(-sign * x * self.scroll_scale))
                return
            if cid == Touch.CURSOR_MOVE:
                return
            ax, ay = self.map(x, y)
            if self.handwriting:
                if cid == Touch.RIGHT_CLICK:
                    cid = Touch.LEFT_CLICK
                if cid in (Touch.LEFT_DOWN, Touch.LEFT_CLICK, Touch.DOUBLE_CLICK):
                    # An up packet can be lost over UDP. Lift before moving
                    # to the next start position to avoid joining strokes.
                    self.p.button(BTN_LEFT, False)
                    self._scrolling = False
            if cid == Touch.LEFT_DOWN:
                self._scrolling = False
                self.p.move(ax, ay)
                self._cancel_pending()
                if self.handwriting:
                    # No gesture timer or thread creation on the stroke path.
                    self.p.button(BTN_LEFT, True)
                    return
                self._pending = threading.Timer(self.press_delay, self._commit_press)
                self._pending.daemon = True
                self._pending.start()
            elif cid == Touch.MOVE:
                if not self._scrolling:
                    self._flush_pending()
                    self.p.move(ax, ay)
            elif cid == Touch.LEFT_UP:
                if self._scrolling:
                    self._scrolling = False
                else:
                    self._flush_pending()
                    self.p.move(ax, ay)
                self.p.button(BTN_LEFT, False)
            elif cid == Touch.LEFT_CLICK:
                self.p.move(ax, ay)
                self.p.click(BTN_LEFT)
            elif cid == Touch.DOUBLE_CLICK:
                self.p.move(ax, ay)
                self.p.click(BTN_LEFT, 2)
            elif cid == Touch.RIGHT_CLICK:
                self.p.move(ax, ay)
                self.p.click(BTN_RIGHT)
            elif cid == Touch.RIGHT_DOWN:
                self.p.move(ax, ay)
                self.p.button(BTN_RIGHT, True)
            elif cid == Touch.RIGHT_UP:
                self.p.move(ax, ay)
                self.p.button(BTN_RIGHT, False)


class BoardGestures:
    """Translate the IMPACT board's single stream of two-finger wheel events.

    Both pen and two-finger gestures start with DOWN. The very next packet
    distinguishes them. Keep the original position until then, so a pan leaves
    no ink and writing starts at the first contact without a timer.
    """

    def __init__(self, pointer: VirtualPointer, profile: str) -> None:
        self.classi = profile == "classi"
        self.p = pointer
        self.clear()

    def clear(self) -> None:
        self.mode = None
        self.x = self.y = self.last_x = self.zoom_delta = 0.0

    def handle(self, cid: int, x: float, y: float,
               mapper: Callable[[float, float], tuple[int, int]]) -> bool:
        if cid in (Touch.LEFT_DOWN, Touch.LEFT_CLICK, Touch.RIGHT_CLICK, Touch.DOUBLE_CLICK):
            self.p.release_all()  # a previous UP may have been lost
            self.clear()
        if cid == Touch.LEFT_DOWN:
            self.x, self.y = x, y
            self.p.move(*mapper(x, y))
            self.mode = "pending"
            return True
        if cid == Touch.WHEEL:
            if self.mode == "pending":
                if self.x >= 0.8 * 65535:
                    self.mode = "zoom"
                    # Scroll over the canvas even when contact was on a toolbar.
                    self.p.move(*mapper(32768, 32768))
                else:
                    self.mode = "pan"
                    if not self.classi:
                        self.p.button(BTN_MIDDLE, True)
            if self.mode == "zoom":
                self.zoom_delta -= max(-4000, min(4000, y))
                unit = 3000 if self.classi else 1000
                steps = int(self.zoom_delta / unit)
                if steps:
                    self.p.zoom(steps)
                    self.zoom_delta -= steps * unit
            elif self.mode == "pan":
                # X accumulates until a direction reversal, Y is per packet.
                dx = x - self.last_x if x * self.last_x > 0 else x
                self.last_x = x
                if self.classi:
                    # Classi pans on wheel events. Convert the normalized board
                    # displacement to high-resolution wheel units.
                    self.p.scroll(round(y / 27), round(-dx / 15))
                    return True
                self.x = min(65534, max(1, self.x + dx))
                self.y = min(65534, max(1, self.y + y))
                self.p.move(*mapper(self.x, self.y))
            return True
        if cid in (Touch.MOVE, Touch.LEFT_UP):
            if self.mode == "pending":
                self.p.button(BTN_LEFT, True)
                self.mode = "pen"
            if self.mode == "pen":
                self.p.move(*mapper(x, y))
            if cid == Touch.LEFT_UP:
                self.p.release_all()
                self.clear()
            return True
        return False
