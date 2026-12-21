"""Control connection (TCP) to a Clevershare receiver."""
from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Callable

from .protocol import Cmd, Message, StreamDecoder

log = logging.getLogger(__name__)

CONTROL_PORTS = (7385, 29736, 2067, 39458)   # PIN port index 0..3

RESULT_TEXT = {
    -100: "PIN rejected (it changes every few minutes; use the one shown now)",
    -101: "the board already has the most devices it allows connected",
    -104: "protocol version too old",
}

# How long the connection may go unanswered before it counts as lost: the
# heartbeat every 3 s then fails, and the reader sees the error.
DEAD_AFTER_MS = 10_000


class SessionError(RuntimeError):
    def __init__(self, text: str, code: int = 0) -> None:
        super().__init__(text)
        self.code = code


def find_control_port(ip: str, timeout: float = 2.0) -> int:
    for port in CONTROL_PORTS:
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                return port
        except OSError:
            continue
    raise SessionError(f"no Clevershare control port open on {ip} (tried {CONTROL_PORTS})")


def local_ip_towards(ip: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((ip, 9))
        return s.getsockname()[0]
    finally:
        s.close()


def _detect_dead_peer(sock: socket.socket) -> None:
    """Make a vanished board (Wi-Fi gone, board off) an error within seconds,
    instead of TCP retrying for many minutes."""
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, DEAD_AFTER_MS)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 5)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 2)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
    except (OSError, AttributeError):
        pass


class ControlSession:
    """Owns the TCP control connection: sends messages, keeps it alive, routes replies."""

    def __init__(self, ip: str, port: int) -> None:
        self.ip = ip
        self.port = port
        self.sock = socket.create_connection((ip, port), timeout=10)
        self.sock.settimeout(None)
        _detect_dead_peer(self.sock)
        self.seq = 0
        self.alive = True
        self.cancelled = threading.Event()     # ends any wait_for() early
        self._lock = threading.Lock()
        self._cond = threading.Condition()
        self._inbox: dict[tuple[int, int], Message] = {}
        self.on_message: Callable[[Message], None] | None = None
        threading.Thread(target=self._reader, name="cs-control-rx", daemon=True).start()
        threading.Thread(target=self._heartbeat, name="cs-heartbeat", daemon=True).start()

    # -- sending ---------------------------------------------------------
    def send(self, cmd: tuple[int, int], payload: dict | None = None) -> None:
        with self._lock:
            self.seq += 1
            msg = Message(cmd[0], cmd[1], payload or {}, self.seq)
            self.sock.sendall(msg.encode())
        if cmd != Cmd.HEARTBEAT:
            log.debug(">>> %d/%d", cmd[0], cmd[1])

    def _heartbeat(self) -> None:
        while self.alive:
            time.sleep(3)
            try:
                self.send(Cmd.HEARTBEAT, {"sentTimeMs": int(time.monotonic() * 1000),
                                          "receivedTimeMs": 0})
            except OSError:
                break

    # -- receiving -------------------------------------------------------
    def _reader(self) -> None:
        dec = StreamDecoder()
        while self.alive:
            try:
                data = self.sock.recv(65536)
            except OSError as e:
                if self.alive:
                    log.info("control connection failed: %s", e)
                break
            if not data:
                log.info("receiver closed the control connection")
                break
            for msg in dec.feed(data):
                if msg.cmd == Cmd.HEARTBEAT:
                    continue
                log.debug("<<< %d/%d", msg.command_type, msg.command_id)
                if self.on_message:
                    try:
                        self.on_message(msg)
                    except Exception:
                        log.exception("message handler failed")
                with self._cond:
                    self._inbox[msg.cmd] = msg
                    self._cond.notify_all()
        self.alive = False
        with self._cond:
            self._cond.notify_all()

    def wait_for(self, cmd: tuple[int, int], timeout: float) -> Message | None:
        end = time.monotonic() + timeout
        with self._cond:
            while cmd not in self._inbox and self.alive and not self.cancelled.is_set():
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(left)
            return self._inbox.pop(cmd, None)

    def forget(self, *cmds: tuple[int, int]) -> None:
        """Drop old answers, so that the next wait_for() waits for a new one."""
        with self._cond:
            for cmd in cmds:
                self._inbox.pop(cmd, None)

    def cancel(self) -> None:
        """Stop waiting for answers from the board (the connection stays open)."""
        self.cancelled.set()
        with self._cond:
            self._cond.notify_all()

    def close(self) -> None:
        self.alive = False
        try:
            self.sock.close()
        except OSError:
            pass

    # -- high-level steps ------------------------------------------------
    def connect(self, pin: str, name: str, device_uuid: str, device_type: int = 3) -> dict:
        self.forget(Cmd.CONNECT_RESPONSE)
        self.send(Cmd.CONNECT_REQUEST, {
            "deviceName": name,
            "deviceType": device_type,          # 3 = Windows PC (the touch-back path needs it)
            "pinCode": pin.replace(" ", "").upper(),
            "connectType": 0,
            "deviceVersion": "5.14.1.4430",
            "functions": [3, 4, 6, 7, 8, 9, 11, 12, 13, 14, 22, 31],
            "deviceUuid": device_uuid,
            "originIp": local_ip_towards(self.ip),
            "hidDeviceName": "",
            "hidHostConnectSupported": False,
            "supportIndividualPurchase": False,
            "supportMultiTouch": True,
            "supportPen": False,
            "platform": 2,
        })
        msg = self.wait_for(Cmd.CONNECT_RESPONSE, 15)
        if msg is None:
            raise SessionError("no answer to connect request")
        r = msg.payload
        if r.get("resultType") != 1:
            code = int(r.get("resultType") or 0)
            raise SessionError(f"connect refused ({code}): "
                               f"{RESULT_TEXT.get(code, r.get('failReason', ''))}", code)
        return r

    def start_cast(self, width: int, height: int, allow_timeout: float = 120,
                   audio: dict | None = None) -> dict:
        req = {"authorizeMode": 0, "castMode": 0, "displayMode": 0,
               "supportAudio": audio is not None}
        if audio is not None:
            req["audio"] = audio
        self.forget(Cmd.CAST_RESPONSE, Cmd.TOUCH_BACK_PORT)
        self.send(Cmd.CAST_REQUEST, {
            **req,
            "video": {"width": width, "height": height},
            "supportBluetoothHidTouch": False, "bluetoothSearchName": "",
            "bluetoothAddress": "", "hidTouchProtocolVersion": 0})
        msg = self.wait_for(Cmd.CAST_RESPONSE, allow_timeout)
        if msg is None:
            if not self.alive:
                raise SessionError("the connection to the board ended")
            raise SessionError("screen share not allowed on the board (timeout)")
        r = msg.payload
        if r.get("resultType") != 1:
            raise SessionError(f"screen share refused: {r}")
        return r

    def set_window(self, width: int, height: int, fullscreen: bool) -> None:
        # Without this the receiver shows the cast as a portrait (phone) window.
        self.send(Cmd.WINDOW_DIRECTION, {"orientation": 1, "screenWidth": width,
                                         "screenHeight": height})
        if fullscreen:
            self.send(Cmd.FULL_SCREEN, {"fullScreen": True})

    def announce_ctcp_port(self, port: int) -> None:
        self.send(Cmd.CTCP_PORT, {"port": port})

    def request_touch_back(self, enable: bool = True, timeout: float = 10) -> int:
        self.send(Cmd.TOUCH_BACK, {"toggle": 1 if enable else 0})
        if not enable:
            return 0
        msg = self.wait_for(Cmd.TOUCH_BACK_PORT, timeout)
        if msg is None or msg.payload.get("resultType") != 1 or not msg.payload.get("udpServerPort"):
            raise SessionError(f"touch-back refused: {msg.payload if msg else 'no answer'}")
        return int(msg.payload["udpServerPort"])

    def stop_cast(self) -> None:
        for cmd, payload in ((Cmd.TOUCH_BACK, {"toggle": 0}), (Cmd.CAST_STOP, {})):
            try:
                self.send(cmd, payload)
            except OSError:
                pass
