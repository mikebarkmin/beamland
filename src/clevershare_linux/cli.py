"""Beamland shares a Wayland screen with Clevershare, Chromecast or Miracast."""
from __future__ import annotations

import argparse
import json
import os
import logging
import signal
import socket
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import __version__, capture, desktop, discovery, hyprland, pincode, prompt, workspace
from .capture import FlvSource, FrameSource, GstEncoder
from .ctcp import CtcpLink
from .injector import TouchInjector
from .portal import ScreenCast
from .protocol import Cmd, Message, Touch
from .session import ControlSession, SessionError, find_control_port
from .touchback import TouchBackReceiver
from .video import VideoStreamer

log = logging.getLogger("clevershare")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="beamland", description=__doc__)
    ap.add_argument("board", nargs="?",
                    help="board name (as announced via mDNS) or IP address, or just the PIN "
                         "shown on the board (it contains the address); "
                         "without it, pick one from a list")
    ap.add_argument("pin", nargs="?",
                    help="PIN shown on the board, e.g. 'TAA BBB'; without it, a popup asks")
    ap.add_argument("--protocol", choices=("clevershare", "chromecast", "miracast"),
                    help="receiver protocol (default Clevershare, or all for --list)")
    ap.add_argument("--list", action="store_true", help="list nearby displays and exit")
    ap.add_argument("-o", "--output", help="Hyprland monitor to share")
    ap.add_argument("-w", "--workspace", metavar="ID|new",
                    help="share this workspace (or a new empty one) on a virtual monitor "
                         "that only the board shows; it moves back when sharing ends")
    ap.add_argument("--size", type=parse_size, default=(1920, 1080), metavar="WxH|board",
                    help="size of the virtual monitor for workspaces (default 1920x1080); "
                         "'board': the board's own resolution, e.g. 3840x2160 at scale 2 "
                         "(sharper, needs more bandwidth)")
    ap.add_argument("--scale", type=float, default=None,
                    help="scale of the virtual monitor (default: 1, or for --size board "
                         "what keeps the layout like 1920 pixels wide, e.g. 2 for 4K)")
    ap.add_argument("--capture", choices=("auto", "portal", "wf-recorder"), default="auto",
                    help="auto: use the desktop picker when available, "
                         "captured through the screen share portal (PipeWire); "
                         "portal: go straight to the portal's picker; "
                         "wf-recorder: capture with wf-recorder instead (more CPU)")
    ap.add_argument("--no-remember", action="store_true",
                    help="always show the screen share picker, never reuse the last choice")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--encoder", choices=("auto", "x264", "vaapi"), default="auto",
                    help="auto: VA-API (GPU) above 1920x1200 if available, else x264")
    ap.add_argument("--bitrate", type=int, default=None,
                    help="video bitrate limit in kbit/s (default 5000, above 1920x1200 12000; "
                         "lowered while the board lags behind)")
    ap.add_argument("--name", default=socket.gethostname(), help="name shown on the board")
    ap.add_argument("--audio", action="store_true",
                    help="also send what the laptop plays (AAC; needs GStreamer)")
    ap.add_argument("--audio-bitrate", type=int, default=128, metavar="KBPS")
    ap.add_argument("--no-touch", action="store_true", help="mirror only")
    ap.add_argument("--input-backend", choices=("auto", "uinput", "portal", "dbus"),
                    default="auto", help="touch-back via native layout and uinput, "
                    "RemoteDesktop (prefer libei), or RemoteDesktop D-Bus only")
    ap.add_argument("--handwriting", action="store_true",
                    help="start strokes immediately and turn long presses into pen taps")
    profiles = ap.add_mutually_exclusive_group()
    for profile, name in (("xournal", "Xournal++"), ("classi", "Classi")):
        profiles.add_argument(f"--{profile}-gestures", dest="gestures", action="store_const",
                              const=profile, help=f"{name}: pan with two fingers; start in "
                              "the rightmost fifth and drag vertically to zoom")
    ap.add_argument("--log-touch", action="store_true",
                    help="print touch events instead of moving the pointer")
    ap.add_argument("--window", action="store_true", help="don't ask for full screen")
    ap.add_argument("--test-pattern", action="store_true", help="send a test image, not the screen")
    ap.add_argument("--scroll-scale", type=float, default=3.0)
    ap.add_argument("--invert-scroll", action="store_true")
    ap.add_argument("--max-lag", type=int, default=160, metavar="MS",
                    help="skip frames when the board is this far behind (from its CTCP reports)")
    ap.add_argument("--no-ctcp", action="store_true",
                    help="don't open the board's feedback channel (CTCP)")
    ap.add_argument("--stats", action="store_true", help="log stream statistics every 5 s")
    ap.add_argument("-v", "--verbose", action="count", default=0)
    ap.add_argument("--version", action="version", version=__version__)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    a = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    if a.list:
        from . import receivers
        if a.protocol in (None, "clevershare"):
            try:
                for name, ips in sorted(discovery.browse().items()):
                    print(f"Clevershare  {', '.join(ips):31}  {name}")
            except RuntimeError as e:
                log.warning("%s", e)
        if a.protocol != "clevershare":
            for device in receivers.discover(a.protocol):
                print(f"{receivers.NAMES[device.protocol]:12} {device.ip or device.mac:31}  {device.name}")
        return 0

    try:
        if a.protocol in ("chromecast", "miracast"):
            try:
                return run(a)
            except KeyboardInterrupt:
                return 130
        if a.board and a.pin and len(a.board) == len(a.pin) == 3 and pin_only(a.board + a.pin):
            a.board, a.pin = a.board + a.pin, None  # `beamland TAA BBB` without quotes
        if a.board and not a.pin and pin_only(a.board):
            a.board, a.pin = None, a.board          # `beamland TAABBB`
        if not a.board and not a.pin:
            log.info("looking for boards …")
            boards = discovery.browse()
            if boards:
                a.board = prompt.choose_board(boards)
                a.board_ips = boards[a.board]
            else:
                log.info("no boards found via mDNS")
                a.board = prompt.ask_board()
                if pin_only(a.board):
                    a.board, a.pin = None, a.board
        return run(a)
    except (prompt.Cancelled, KeyboardInterrupt):
        log.info("cancelled")
        return 1
    except (SessionError, RuntimeError, PermissionError) as e:
        log.error("%s", e)
        prompt.error(str(e))
        return 1


def pin_only(text: str) -> bool:
    """A lone argument that is a PIN, not a board's name or address."""
    return not discovery.is_ip(text) and pincode.looks_like_pin(text)


def locate(a: argparse.Namespace) -> tuple[str, int | None]:
    """The board's address, and its control port if known (from the PIN)."""
    ips = getattr(a, "board_ips", None)
    if ips:
        # A board picked from the list keeps its addresses: no second mDNS search.
        return discovery.pick_address(ips), None
    if a.board:
        return discovery.resolve(a.board), None
    if not a.pin:
        raise RuntimeError("no board given")
    try:
        ip, port = pincode.locate(a.pin)
    except pincode.PinError as e:
        raise SessionError(str(e), -100) from None
    log.info("the PIN points to %s (port %d)", ip, port)
    a.board = ip
    return ip, port


def connect(a: argparse.Namespace, ip: str, port: int, on_message,
            state: dict | None = None, ask: bool | None = None
            ) -> tuple[ControlSession, dict]:
    """Connect with the PIN from the command line, or ask for it (again, if rejected).

    ``ask``: ask for a new PIN when the board rejects it (default: only if
    none was given). ``a.ask_pin`` replaces the popup (the window sets it).
    """
    if ask is None:
        ask = not a.pin
    ask_pin = getattr(a, "ask_pin", None) or prompt.ask_pin
    if not getattr(a, "device_uuid", None):
        a.device_uuid = str(uuid.uuid4())    # the same on reconnects
    err = None
    while True:
        pin = a.pin or ask_pin(a.board, err)
        s = ControlSession(ip, port)
        s.on_message = on_message
        if state is not None:
            state["session"] = s          # so the caller can cancel the wait
        try:
            info = s.connect(pin, a.name, a.device_uuid)
            a.pin = pin                   # used again to reconnect
            return s, info
        except SessionError as e:
            s.close()
            if not ask or e.code != -100:
                raise
            err, a.pin = str(e), None


def _board_coordinates(x: float, y: float) -> tuple[int, int]:
    """Remote pointers scale the board range to their own stream or region."""
    return round(x), round(y)


def run(a: argparse.Namespace, done: threading.Event | None = None,
        state: dict | None = None) -> int:
    """Share until ``done`` is set (Ctrl+C/SIGTERM set it when run from the terminal).

    ``state`` (if given) receives the running parts as they start: "session",
    "video", "touch", "link", "sound", for showing their status elsewhere.
    """
    if a.protocol in ("chromecast", "miracast"):
        from . import receivers
        return receivers.run(a, done or threading.Event(), {} if state is None else state)
    ip, port = locate(a)
    # Pick what to share before connecting: the board's PIN changes every few minutes.
    cleanup: list = []
    try:
        if done is not None and done.is_set():
            return 0
        share = make_source(a, cleanup)
        if done is not None and done.is_set():
            return 0
        log.info("board %s (%s), sharing %s %dx%d", a.board, ip, share.what,
                 share.width, share.height)

        pointer = injector = None
        if not a.no_touch and not a.log_touch:
            if share.remote:
                from .remote import create_pointer
                pointer = create_pointer(share.remote, a.input_backend)
                mapper = _board_coordinates
                if pointer and a.gestures and not pointer.sender.keyboard:
                    log.warning("keyboard access unavailable, using ordinary scrolling")
                    a.gestures = None
            elif share.rect:
                from .uinput import VirtualPointer
                mapper = hyprland.LayoutMapper(share.rect, share.mons)
                try:
                    pointer = VirtualPointer(gestures=bool(a.gestures))
                except OSError as e:
                    log.warning("uinput unavailable: %s", e)
            if pointer:
                cleanup.append(pointer.close)
                injector = TouchInjector(pointer, mapper, handwriting=a.handwriting,
                                         gestures=a.gestures, scroll_scale=a.scroll_scale,
                                         invert_scroll=a.invert_scroll)
            else:
                log.warning("touch-back unavailable for this selection, mirroring only")
                a.no_touch = True
        return stream(a, ip, share, injector,
                      done or threading.Event(), {} if state is None else state, port)
    finally:
        for fn in reversed(cleanup):
            try:
                fn()
            except Exception:
                log.exception("cleanup failed")


@dataclass
class Share:
    """What is shared: the frame source and where it sits on the desktop."""
    source: FrameSource
    width: int
    height: int
    rect: hyprland.Rect | None      # for placing touches; None: unknown
    mons: list
    what: str
    kbps: int
    remote: ScreenCast | None = None
    # Rebuild at another size (the board's), or None if that is not possible.
    resize: Callable[[int, int], "Share | None"] | None = None
    close: Callable[[], None] | None = None     # release the capture (portal session)
    # Same capture, re-encoded for a monitor that changed size (no second picker).
    rebuild: Callable[[hyprland.Monitor], "Share"] | None = None


BOARD_SIZES = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") \
    / "clevershare" / "board-sizes.json"


def board_sizes() -> dict[str, list[int]]:
    try:
        return json.loads(BOARD_SIZES.read_text())
    except (OSError, ValueError):
        return {}


def remember_board_size(board: str, width: int, height: int) -> None:
    sizes = board_sizes()
    if sizes.get(board) == [width, height]:
        return
    sizes[board] = [width, height]
    try:
        BOARD_SIZES.parent.mkdir(parents=True, exist_ok=True)
        BOARD_SIZES.write_text(json.dumps(sizes, indent=1))
    except OSError:
        pass


def board_scale(width: int) -> float:
    """Scale that keeps the layout about as large as on a 1920-wide screen."""
    return max(1, round(width / 1920))


def encode_opts(a: argparse.Namespace, width: int, height: int, gst: bool) -> dict:
    """Encoder and bitrate for a picture size: 4K needs the GPU and more bits."""
    big = width * height > 1920 * 1200
    encoder = a.encoder
    if encoder == "auto":
        encoder = "vaapi" if big and gst and capture.va_available() else "x264"
    kbps = a.bitrate or (12000 if big else 5000)
    return dict(fps=a.fps, kbps=kbps, encoder=encoder, verbose=a.verbose > 1)


def choose_share() -> str:
    """Fallback picker for wf-recorder on Hyprland without GStreamer."""
    options = [(f"mon:{m.name}", f"Monitor {m.name} ({m.width}x{m.height})")
               for m in hyprland.monitors() if m.name != workspace.NAME]
    options += [(f"ws:{w.id}", f"{w.label}  (moves to the board)")
                for w in workspace.workspaces()]
    options.append(("new", "New empty workspace (only on the board)"))
    return prompt.choose("What do you want to share?", options)


def parse_size(text: str) -> tuple[int, int] | str:
    if text.lower() == "board":
        return "board"
    try:
        w, h = (int(v) for v in text.lower().split("x"))
    except ValueError:
        raise argparse.ArgumentTypeError("size must look like 1920x1080, or be 'board'") from None
    if w < 320 or h < 240:
        raise argparse.ArgumentTypeError("size too small")
    return w & ~1, h & ~1


def make_source(a: argparse.Namespace, cleanup: list) -> Share:
    """Set up what to share. Anything to undo when sharing ends goes to ``cleanup``."""
    gst = capture.gst_available()
    if a.input_backend in ("portal", "dbus") and not (a.no_touch or a.log_touch):
        if a.workspace or a.output or a.test_pattern or a.capture == "wf-recorder" or not gst:
            raise RuntimeError("portal input needs GStreamer and the desktop picker without -w or -o")
    if not gst:
        log.info("GStreamer (PyGObject) not found: using wf-recorder's encoder, "
                 "without key frame requests or bitrate adaptation")

    def monitor_source(mon: hyprland.Monitor, what: str) -> Share:
        if gst and a.capture != "wf-recorder":
            # PipeWire through the portal: the picture stays on the GPU until encoded.
            return portal_source(a, cleanup, what=what, expect=mon)
        width, height = mon.width & ~1, mon.height & ~1
        opts = encode_opts(a, width, height, gst)
        if gst:
            src: FrameSource = GstEncoder.wf_recorder(mon.name, width, height, **opts)
        else:
            src = FlvSource.screen(mon.name, a.fps, opts["encoder"], opts["kbps"],
                                   a.verbose > 1)
        log.debug("%dx%d: %s encoder, %d kbit/s", width, height, opts["encoder"], opts["kbps"])
        return Share(src, width, height, mon.rect, hyprland.monitors(), what, opts["kbps"])

    if a.test_pattern:
        mons = hyprland.monitors()
        mon = hyprland.pick(a.output)
        width, height = mon.width, mon.height
        opts = encode_opts(a, width, height, gst)
        src: FrameSource = (GstEncoder.test_pattern(width, height, **opts) if gst else
                            FlvSource.test_pattern(width, height, a.fps, opts["kbps"],
                                                   a.verbose > 1))
        return Share(src, width, height, mon.rect, mons, f"a test image ({mon.name})",
                     opts["kbps"])

    if a.output:
        share = f"mon:{a.output}"
    elif a.workspace:
        share = "new" if a.workspace == "new" else f"ws:{a.workspace}"
    elif a.capture == "wf-recorder":
        share = f"mon:{hyprland.pick(None).name}"
    elif not gst and a.capture == "auto" and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        share = choose_share()
    else:
        share = "portal"

    if share == "portal":
        if not gst:
            raise RuntimeError("the desktop picker needs PyGObject and GStreamer "
                               "(python-gobject, gst-plugins-good, gst-plugin-pipewire)")
        return portal_source(a, cleanup)

    if share.startswith("mon:"):
        mon = hyprland.pick(share[4:])
        return monitor_source(mon, mon.name)

    ws = None
    if share.startswith("ws:"):
        ws = next((w for w in workspace.workspaces() if str(w.id) == share[3:]), None)
        if ws is None:
            raise RuntimeError(f"no workspace {share[3:]!r}")
    if a.size == "board":
        # The board tells its size only after "Allow"; until then use the size it
        # had last time (or 1080p), then resize before any video is sent.
        width, height = board_sizes().get(a.board, (1920, 1080))
        scale = a.scale or board_scale(width)
    else:
        width, height = a.size
        scale = a.scale or 1
    # Sample new ink more often than we transmit it. Keep 4K capture bounded.
    refresh = max(60, a.fps) if (gst and a.handwriting and width * height <= 1920 * 1200
                                and a.size != "board") else a.fps
    vm = workspace.VirtualMonitor(width, height, refresh, scale)
    mon = vm.open()
    cleanup.append(vm.close)
    if ws:
        vm.show(ws)
    what = (f"workspace {ws.name}" if ws else "a new workspace") + " on a virtual monitor"
    result = monitor_source(mon, what)
    if a.size == "board":
        current = [result]

        def resize(w: int, h: int) -> Share | None:
            w, h = w & ~1, h & ~1
            if (w, h) == (vm.width, vm.height) or w < 640 or h < 480:
                return None
            mon = vm.resize(w, h, a.scale or board_scale(w))
            if current[0].rebuild:
                new = current[0].rebuild(mon)
            else:
                if current[0].close:
                    current[0].close()        # its capture is for the old size
                new = monitor_source(mon, what)
            new.resize = resize
            current[0] = new
            return new
        result.resize = resize
    return result


def portal_source(a: argparse.Namespace, cleanup: list, what: str | None = None,
                  expect: hyprland.Monitor | None = None) -> Share:
    """Capture through the screen cast portal (the desktop's picker asks what).

    ``expect``: the monitor that should be chosen; the picker says so.
    """
    mons = hyprland.monitors() if expect else desktop.monitors()
    wants_input = not (a.no_touch or a.log_touch)
    force_portal = a.input_backend in ("portal", "dbus")
    native = bool(mons) and (expect is not None or os.access("/dev/uinput", os.W_OK))
    hint = token_key = None
    if expect:
        hint = (f"the monitor {expect.name}" + (" (the virtual monitor for the board)"
                                                 if expect.name == workspace.NAME else ""))
        token_key = expect.name
    sc = ScreenCast(remember=not a.no_remember, hint=hint, token_key=token_key or "any")
    sc.cancel_event = getattr(a, "cancel_event", None)
    cleanup.append(sc.close)
    if wants_input and (force_portal or (a.input_backend == "auto" and not native)):
        if not sc.request_input(bool(a.gestures)) and force_portal:
            log.warning("RemoteDesktop pointer access is unavailable")
        # Never route a denied portal request through an unrelated input device.
        if sc.requested or force_portal:
            mons = []
    st = sc.open()
    if st.source_type not in (0, 1) or not st.size:
        mons = []
        if expect:
            what = "the area chosen in the picker"
            expect = None
    rect, size = hyprland.match_stream(st.position, st.size, mons, expect)
    same = [m for m in mons if hyprland.size_matches(m, st.size)]
    if len(same) > 1 and (wants_input or expect):
        # Several monitors of that size: tell them apart by their picture.
        from .identify import which_monitor
        picked = which_monitor(st, same)
        if picked:
            rect, size = picked.rect, picked.pixel_size
            log.info("the picker shares monitor %s", picked.name)
        elif not expect:
            rect = None
    if expect and rect != expect.rect:
        log.warning("something else than %s was chosen in the picker; the board shows "
                    "that instead", expect.name)
        what = "the area chosen in the picker"
    if size is None:
        size = capture.probe_size(st)
    if not mons:
        rect = None
    opts = encode_opts(a, *size, True)
    src = GstEncoder.portal(st, *size, **opts)
    kind = {1: "monitor", 2: "window", 4: "virtual monitor"}.get(st.source_type, "selection")
    log.debug("%dx%d via PipeWire: %s encoder, %d kbit/s", src.width, src.height,
              opts["encoder"], opts["kbps"])
    share = Share(src, src.width, src.height, rect, mons, what or f"the chosen {kind}",
                  opts["kbps"], remote=sc if sc.requested else None, close=sc.close)
    if expect and rect == expect.rect:
        def rebuild(mon: hyprland.Monitor) -> Share:
            w, h = mon.pixel_size
            o = encode_opts(a, w, h, True)
            new = GstEncoder.portal(st, w, h, **o)
            return Share(new, new.width, new.height, mon.rect, hyprland.monitors(),
                         share.what, o["kbps"], close=sc.close, rebuild=rebuild)
        share.rebuild = rebuild
    return share


RECONNECT_FOR = 300        # s to keep trying after the connection to the board is lost

STOP_REASONS = {2: "another device took over the board's screen"}


class Caster:
    """Screen shares over a control connection.

    A share ends with one of:
    ``done`` (stopped here), ``stopped`` (stopped on the board; it can ask for
    the screen again), ``kicked`` (the board removed this device), ``lost``
    (connection gone: reconnect) or ``failed`` (capture or encoder error).
    """

    def __init__(self, a: argparse.Namespace, ip: str, share: Share, injector,
                 done: threading.Event, state: dict) -> None:
        self.a, self.ip, self.share, self.injector = a, ip, share, injector
        self.done, self.state = done, state
        self.wake = threading.Event()        # a message that ends the current wait
        self.desired_fps = a.fps
        self.board_size: tuple[int, int] | None = None
        self.stop_type: int | None = None    # 6/103 {type}
        self.invited = False
        self.kicked = False
        self.activated: int | None = None
        self.locked: int | None = None
        self.video: VideoStreamer | None = None
        self.frames = self.dropped = self.touches = 0

    # -- messages from the board (reader thread) ---------------------------
    def on_message(self, msg: Message) -> None:
        c, p = msg.cmd, msg.payload
        if c == Cmd.CAST_STOPPED:
            self.stop_type = int(p.get("type") or 0)
            self.wake.set()
        elif c == Cmd.DISCONNECT:
            self.kicked = True
            self.wake.set()
        elif c == Cmd.CAST_INVITE:
            self.invited = True
            self.wake.set()
        elif c == Cmd.KEY_FRAME_REQUEST:
            if self.video:
                self.video.request_key_frame()
        elif c == Cmd.DESIRED_ENCODE:
            bw = int(p.get("screenWidth") or 0)
            bh = int(p.get("screenHeight") or 0)
            if bw and bh:
                self.board_size = (bw, bh)
            fps = int(p.get("desireFps") or 0)
            if fps > 0:
                self.desired_fps = fps
                if self.video:
                    self.video.set_max_fps(fps)
                if fps < self.a.fps:
                    log.info("the board asks for %d fps", fps)
        elif c == Cmd.ACTIVE_STATE:
            activated = int(p.get("activated", 1))
            if activated == 0 and self.activated != 0:
                log.warning("the board's Clevershare is not activated: it may end the "
                            "connection after a few minutes")
            self.activated = activated
        elif c == Cmd.LOCK_STATE:
            locked = int(p.get("windowsLocked") or 0)
            if locked != (self.locked or 0):
                log.info("the board %s its screen windows", "locked" if locked else "unlocked")
            self.locked = locked
        elif c == Cmd.WINDOW_COUNT:
            log.debug("the board shows %s cast(s)", p.get("numOfWindows"))

    # -- one share ----------------------------------------------------------
    def _end(self, s: ControlSession) -> str | None:
        if self.done.is_set():
            return "done"
        if self.kicked:
            return "kicked"
        if self.stop_type is not None:
            return "stopped"
        if not s.alive:
            return "lost"
        return None

    def cast(self, s: ControlSession, invited: bool = False) -> str:
        a, state = self.a, self.state
        self.stop_type = None
        self.invited = False
        self.wake.clear()
        video: VideoStreamer | None = None
        touch: TouchBackReceiver | None = None
        sound = None
        link: CtcpLink | None = None
        result = "done"
        from . import audio as audio_mod
        try:
            log.info("waiting for 'Allow' on the board …")
            try:
                cast = s.start_cast(self.share.width, self.share.height,
                                    audio=audio_mod.request_params() if a.audio else None)
            except SessionError as e:
                end = self._end(s)
                if end:
                    if end == "done":
                        log.info("cancelled")
                    return end
                if invited:
                    log.warning("%s", e)
                    return "stopped"
                raise
            if end := self._end(s):
                return end
            share = self.share
            if self.board_size:
                remember_board_size(a.board, *self.board_size)
                if share.resize:
                    resized = share.resize(*self.board_size)
                    if resized:
                        share = self.share = resized
                        if self.injector:
                            self.injector.map = hyprland.LayoutMapper(share.rect, share.mons)
                        log.info("virtual monitor set to the board's %dx%d", share.width,
                                 share.height)
            video = self.video = VideoStreamer(self.ip, int(cast["videoPort"]), share.source,
                                               kbps=share.kbps, max_lag=a.max_lag / 1000)
            video.set_max_fps(self.desired_fps)
            video.start()
            state["video"] = video
            if a.audio:
                if cast.get("audioPort"):
                    sound = audio_mod.AudioStreamer(self.ip, int(cast["audioPort"]),
                                                    kbps=a.audio_bitrate)
                    sound.start()
                    state["sound"] = sound
                    log.info("sending sound")
                else:
                    log.warning("the board offered no audio port; sharing without sound")
            if cast.get("ctcpPort") and not a.no_ctcp:
                try:
                    link = CtcpLink(self.ip, int(cast["ctcpPort"]))
                except OSError as e:
                    log.warning("no CTCP feedback from the board (%s); lag on the board is "
                                "not limited", e)
                else:
                    link.start()
                    s.announce_ctcp_port(link.local_port)
                    video.link = link
                    state["link"] = link
            s.set_window(share.width, share.height, fullscreen=not a.window)

            if not a.no_touch and not self._end(s):
                try:
                    udp_port = s.request_touch_back(True)
                except SessionError:
                    if end := self._end(s):
                        return end
                    raise
                handler = self.injector or (
                    lambda m: log.info("touch %s x=%s y=%s",
                                       Touch.NAMES.get(m.command_id, m.command_id),
                                       m.payload.get("x"), m.payload.get("y")))
                idle = self.injector.idle if self.injector and a.gestures else None
                touch = TouchBackReceiver(self.ip, udp_port, handler, on_idle=idle)
                touch.start()
                state["touch"] = touch
                log.info("touch-back active")
            in_terminal = threading.current_thread() is threading.main_thread()
            log.info("sharing, Ctrl+C to stop" if in_terminal else "sharing")

            last = (time.monotonic(), 0, 0, 0, 0)
            while True:
                self.wake.wait(1)
                if end := self._end(s):
                    result = end
                    break
                if not video.is_alive():
                    if video.network_error:
                        log.info("%s", video.error)
                        result = "lost"
                    else:
                        log.error(video.error or "video stream ended")
                        result = "failed"
                    break
                now = time.monotonic()
                if a.stats and now - last[0] >= 5:
                    last = log_stats(now, last, video, touch, link, sound)
            return result
        finally:
            if result == "done" and s.alive:
                s.stop_cast()
            for key in ("touch", "link", "sound", "video"):
                state.pop(key, None)
            if touch:
                touch.stop()
                touch.join()
                self.touches += touch.events
            if link:
                link.stop()
            if sound:
                sound.stop()
                sound.join(2)
            if video:
                video.stop()
                video.join(10)       # the capture is used again by the next share
                self.frames += video.frames
                self.dropped += video.dropped
            self.video = None
            if self.injector:
                self.injector.reset()

    def wait_for_invite(self, s: ControlSession) -> str:
        """After the board stopped the share: wait until it asks for the screen again."""
        reason = STOP_REASONS.get(self.stop_type or 0) or (
            f"error {self.stop_type}" if (self.stop_type or 0) < 0 else "")
        in_terminal = threading.current_thread() is threading.main_thread()
        log.info("the board stopped showing this screen%s; waiting until it asks for it "
                 "again%s", f" ({reason})" if reason else "",
                 " (Ctrl+C to quit)" if in_terminal else "")
        self.stop_type = None
        while True:
            self.wake.wait(1)
            self.wake.clear()
            if end := self._end(s):
                return end
            if self.invited:
                log.info("the board asks for this screen again")
                return "invited"


def log_stats(now: float, last: tuple, video: VideoStreamer, touch, link, sound) -> tuple:
    dt = now - last[0]
    ev = touch.events if touch else 0
    frames, dropped = video.frames, video.dropped
    sent, skipped = frames - last[1], dropped - last[2]
    board = "no CTCP"
    if link:
        lag = link.lag()
        board = (f"board {lag * 1000:.0f} ms behind" if lag is not None
                 else "board lag unknown")
        if link.rtt is not None:
            board += f", CTCP rtt {link.rtt * 1000:.0f} ms"
        board += f", {link.reports} reports"
        if link.disabled:
            board += f" (off: {link.disabled})"
    snd = (f", audio {sound.frames} frames sent, {sound.dropped} dropped"
           if sound else "")
    log.info("stats: %.1f fps offered, %.1f fps sent, %d dropped (%d for board lag), "
             "%d kbit/s target, %d KiB in TCP queue, %s, %d touch events%s",
             (sent + skipped) / dt, sent / dt, skipped, video.lag_drops - last[4],
             video.kbps, video.backlog() // 1024, board, ev - last[3], snd)
    return now, frames, dropped, ev, video.lag_drops


def reconnect(a: argparse.Namespace, ip: str, port: int, on_message, state: dict,
              done: threading.Event) -> tuple[ControlSession, dict] | None:
    """Connect again after the connection was lost; None if stopped meanwhile.

    The PIN is tried again; if the board has a new one by now, it is asked for.
    """
    end = time.monotonic() + RECONNECT_FOR
    delay = 1.0
    while not done.wait(delay):
        try:
            return connect(a, ip, port, on_message, state, ask=True)
        except SessionError as e:
            if e.code in (-100, -104):
                raise
            log.info("reconnecting failed: %s", e)
        except OSError as e:
            log.info("the board is not reachable yet (%s)", e)
        if time.monotonic() > end:
            raise SessionError(f"could not reconnect to the board within "
                               f"{RECONNECT_FOR // 60} minutes")
        delay = min(delay * 2, 15)
    return None


def stream(a: argparse.Namespace, ip: str, share: Share, injector,
           done: threading.Event, state: dict, port: int | None = None) -> int:
    """``done`` ends sharing (set by the caller, Ctrl+C or the board).

    Sharing goes on after the board stops it (until it asks for the screen
    again) and after the connection is lost (by connecting again).
    """
    port = port or find_control_port(ip)
    if a.audio and not capture.gst_available():
        log.warning("--audio needs PyGObject and GStreamer; sharing without sound")
        a.audio = False
    caster = Caster(a, ip, share, injector, done, state)

    if threading.current_thread() is threading.main_thread():
        def interrupt(*_):
            done.set()
            caster.wake.set()
            s = state.get("session")
            if s:
                s.cancel()
        signal.signal(signal.SIGINT, interrupt)
        signal.signal(signal.SIGTERM, interrupt)

    s, info = connect(a, ip, port, caster.on_message, state)
    result = "failed"
    try:
        while True:
            log.info("connected to %s (Clevershare %s, touchable=%s)", info.get("receiverName"),
                     info.get("receiverVersion"), info.get("touchable"))
            result = caster.cast(s)
            while result == "stopped":
                result = caster.wait_for_invite(s)
                if result == "invited":
                    result = caster.cast(s, invited=True)
            if result != "lost" or done.is_set():
                break
            s.close()
            log.warning("connection to the board lost; reconnecting …")
            again = reconnect(a, ip, port, caster.on_message, state, done)
            if again is None:
                result = "done"
                break
            s, info = again
        if result == "kicked":
            log.info("the board disconnected this computer")
        return 1 if result == "failed" else 0
    finally:
        s.close()
        if injector:
            injector.stop()
        if caster.frames:
            log.info("stopped (%d frames, %d dropped%s)", caster.frames, caster.dropped,
                     f", {caster.touches} touch events" if not a.no_touch else "")


if __name__ == "__main__":
    sys.exit(main())
