"""Screen capture through the xdg-desktop-portal ScreenCast interface.

The portal shows the desktop's own picker (on Hyprland: monitor, window or
region) and returns a PipeWire node that GStreamer's ``pipewiresrc`` reads.
With ``persist_mode`` 2 the portal hands out a restore token; if the user
allows it in the picker, the next run that shares the same thing (the same
monitor, the virtual monitor, or "any") reuses the choice without asking.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

BUS_NAME = "org.freedesktop.portal.Desktop"
OBJECT_PATH = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.ScreenCast"

REMOTE = "org.freedesktop.portal.RemoteDesktop"
KEYBOARD, POINTER = 1, 2

MONITOR, WINDOW, VIRTUAL = 1, 2, 4
CURSOR_HIDDEN, CURSOR_EMBEDDED, CURSOR_METADATA = 1, 2, 4

TOKEN_FILE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") \
    / "clevershare" / "portal-restore-tokens.json"


class PortalError(RuntimeError):
    pass


@dataclass
class Stream:
    node_id: int
    fd: int
    source_type: int              # MONITOR, WINDOW or VIRTUAL (0 if not told)
    position: tuple[int, int] | None
    size: tuple[int, int] | None  # logical size as reported by the portal
    mapping_id: str | None = None


class ScreenCast:
    """One portal session. Keep it open while streaming; close() ends it."""

    def __init__(self, *, remember: bool = True, timeout: float = 180,
                 hint: str | None = None, token_key: str = "any") -> None:
        """``hint`` says what to choose in the picker (e.g. "the monitor DP-1");
        restore tokens are kept per ``token_key`` (what is being shared)."""
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
        self.Gio, self.GLib = Gio, GLib
        self.requested = self.granted = 0
        self.remember = remember
        self.hint = hint
        self.token_key = token_key
        self.timeout = timeout
        self.cancel_event = None
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self._n = 0
        self.session: str | None = None
        self.stream: Stream | None = None

    # -- D-Bus helpers ----------------------------------------------------
    def _token(self) -> str:
        self._n += 1
        return f"clevershare{os.getpid()}_{self._n}"

    def _call(self, method: str, args, fd_list=None, *, interface=IFACE):
        GLib = self.GLib
        try:
            if fd_list is not None:
                return self.bus.call_with_unix_fd_list_sync(
                    BUS_NAME, OBJECT_PATH, interface, method, args, None,
                    self.Gio.DBusCallFlags.NONE, -1, fd_list, None)
            return self.bus.call_sync(BUS_NAME, OBJECT_PATH, interface, method, args, None,
                                      self.Gio.DBusCallFlags.NONE, -1, None)
        except GLib.Error as e:
            raise PortalError(f"screen cast portal: {method} failed: {e.message}") from e

    def _request(self, method: str, build_args, interface=IFACE) -> dict:
        """Call a portal method that answers through a Request object's Response signal."""
        GLib = self.GLib
        token = self._token()
        path = f"/org/freedesktop/portal/desktop/request/{self._sender}/{token}"
        result: dict = {}
        # A private main context: this may run on a worker thread while a GUI
        # owns the default one. Signal callbacks go to the thread-default context.
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()
        loop = GLib.MainLoop.new(ctx, False)

        def on_response(_conn, _sender, _path, _iface, _signal, params):
            code, results = params.unpack()
            result["code"], result["results"] = code, results
            loop.quit()

        def check_cancel(*_):
            if self.cancel_event.is_set():
                loop.quit()
                return False
            return True

        cancel = None
        if self.cancel_event is not None:
            cancel = GLib.timeout_source_new(100)
            cancel.set_callback(check_cancel)
            cancel.attach(ctx)
        timer = GLib.timeout_source_new_seconds(int(self.timeout))
        timer.set_callback(lambda *_: loop.quit())
        timer.attach(ctx)
        sub = self.bus.signal_subscribe(BUS_NAME, "org.freedesktop.portal.Request", "Response",
                                        path, None, self.Gio.DBusSignalFlags.NO_MATCH_RULE,
                                        on_response)
        try:
            self._call(method, build_args(token), interface=interface)
            loop.run()
        finally:
            self.bus.signal_unsubscribe(sub)
            timer.destroy()
            if cancel is not None:
                cancel.destroy()
            ctx.pop_thread_default()
        if "code" not in result:
            self.bus.call(BUS_NAME, path, "org.freedesktop.portal.Request", "Close",
                          None, None, self.Gio.DBusCallFlags.NONE, -1, None, None)
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise PortalError("sharing stopped")
            raise PortalError(f"screen cast portal: no answer to {method}")
        if result["code"] == 1:
            raise PortalError("screen sharing was cancelled in the picker")
        if result["code"] != 0:
            raise PortalError(f"screen cast portal: {method} failed")
        return result["results"]

    def _property(self, name: str, interface=IFACE) -> int:
        try:
            v = self.bus.call_sync(BUS_NAME, OBJECT_PATH, "org.freedesktop.DBus.Properties",
                                   "Get", self.GLib.Variant("(ss)", (interface, name)), None,
                                   self.Gio.DBusCallFlags.NONE, -1, None)
            return int(v.unpack()[0])
        except self.GLib.Error:
            return 0

    def request_input(self, gestures: bool) -> bool:
        available = self._property("AvailableDeviceTypes", REMOTE)
        if not available & POINTER:
            return False
        self.requested = POINTER | (available & KEYBOARD if gestures else 0)
        # ScreenCast restore tokens cannot be used with RemoteDesktop.
        self.remember = False
        return True

    def connect_eis(self) -> int:
        reply, fds = self._call("ConnectToEIS",
                                self.GLib.Variant("(oa{sv})", (self.session, {})),
                                self.Gio.UnixFDList.new(), interface=REMOTE)
        return fds.get(reply.unpack()[0])

    # -- the flow -------------------------------------------------------------
    def open(self) -> Stream:
        V = self.GLib.Variant
        interface = REMOTE if self.requested else IFACE
        res = self._request("CreateSession", lambda t: V("(a{sv})", ({
            "handle_token": V("s", t), "session_handle_token": V("s", self._token())},)), interface)
        self.session = res["session_handle"]

        if self.requested:
            self._request("SelectDevices", lambda t: V("(oa{sv})", (self.session, {
                "handle_token": V("s", t), "types": V("u", self.requested)})), REMOTE)

        cursor_modes = self._property("AvailableCursorModes")
        sources = self._property("AvailableSourceTypes") & (MONITOR | WINDOW | VIRTUAL)
        options = {
            "types": V("u", sources or MONITOR),
            "multiple": V("b", False),
        }
        # The board should show the pointer, so draw it into the picture if possible.
        if cursor_modes & CURSOR_EMBEDDED:
            options["cursor_mode"] = V("u", CURSOR_EMBEDDED)
        if self.remember and self._property("version") >= 4:
            options["persist_mode"] = V("u", 2)
            token = _read_token(self.token_key)
            if token:
                options["restore_token"] = V("s", token)

        def select(t):
            return V("(oa{sv})", (self.session, {"handle_token": V("s", t), **options}))

        log.info("choose what to share in the picker: %s", self.hint or "monitor, window or region")
        self._request("SelectSources", select)
        res = self._request("Start", lambda t: V("(osa{sv})", (self.session, "", {
            "handle_token": V("s", t)})), interface)
        self.granted = res.get("devices", 0) & self.requested
        if self.remember:
            _write_token(self.token_key, res.get("restore_token"))
        streams = res.get("streams") or []
        if not streams:
            raise PortalError("the portal returned no stream")
        node_id, props = streams[0]

        fd_list = self.Gio.UnixFDList.new()
        reply, out_fds = self._call("OpenPipeWireRemote",
                                    V("(oa{sv})", (self.session, {})), fd_list)
        fd = out_fds.get(reply.unpack()[0])
        self.stream = Stream(node_id, fd, int(props.get("source_type", 0)),
                             tuple(props["position"]) if "position" in props else None,
                             tuple(props["size"]) if "size" in props else None,
                             props.get("mapping_id"))
        log.debug("portal stream: %s", self.stream)
        return self.stream

    def close(self) -> None:
        if self.stream:
            try:
                os.close(self.stream.fd)
            except OSError:
                pass
            self.stream = None
        if self.session:
            try:
                self.bus.call_sync(BUS_NAME, self.session, "org.freedesktop.portal.Session",
                                   "Close", None, None, self.Gio.DBusCallFlags.NONE, -1, None)
            except self.GLib.Error:
                pass
            self.session = None


def _tokens() -> dict[str, str]:
    try:
        data = json.loads(TOKEN_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_token(key: str) -> str | None:
    return _tokens().get(key)


def _write_token(key: str, token: str | None) -> None:
    tokens = _tokens()
    if token:
        tokens[key] = token
    else:
        tokens.pop(key, None)
    try:
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(json.dumps(tokens, indent=1))
    except OSError as e:
        log.debug("could not store the portal restore token: %s", e)
