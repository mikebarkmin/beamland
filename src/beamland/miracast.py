"""Wi-Fi Display source. RTSP control over TCP and H.264/AAC MPEG-TS over RTP."""
from __future__ import annotations

import logging
import re
import secrets
import select
import socket
import struct
import time
import uuid
from contextlib import ExitStack

from .castmedia import Pipeline
from .receivers import NetworkManager
from .session import local_ip_towards

log = logging.getLogger(__name__)
PORT = 7236
MODES = {5: (1280, 720, 30), 10: (1280, 720, 25), 6: (1280, 720, 60), 0: (640, 480, 60)}
PUBLIC = "org.wfa.wfd1.0, GET_PARAMETER, SET_PARAMETER, SETUP, PLAY, PAUSE, TEARDOWN"


def source_ready(name):
    """MS-MICE v1 Source Ready with a session-specific source ID."""
    def tlv(kind, data):
        return struct.pack("!BH", kind, len(data)) + data
    fields = (tlv(0, name[:128].encode("utf-16-le")) + tlv(2, struct.pack("!H", PORT))
              + tlv(3, uuid.uuid4().bytes))
    return struct.pack("!HBB", 4 + len(fields), 1, 1) + fields


def negotiate(body, want_audio):
    params = {}
    for line in body.splitlines():
        key, _, value = line.partition(":")
        params[key.lower()] = value.strip()
    ports = params.get("wfd_client_rtp_ports", "").split()
    if len(ports) < 2 or ports[0].lower() != "rtp/avp/udp;unicast":
        raise RuntimeError("The display does not advertise unicast RTP over UDP")
    port = int(ports[1])
    if not 1 <= port <= 65535:
        raise RuntimeError("Invalid Miracast RTP port")
    codecs = params.get("wfd_video_formats", "").split(",")
    supported = 0
    for i, codec in enumerate(codecs):
        fields = codec.split()[2 if i == 0 else 0:]
        if len(fields) >= 3 and int(fields[0], 16) & 1:
            supported |= int(fields[2], 16)
    mode = next((bit for bit in MODES if supported & (1 << bit)), None)
    if mode is None:
        raise RuntimeError("No compatible Miracast H.264 baseline mode")
    aac = re.search(r"\bAAC\s+([0-9a-f]+)", params.get("wfd_audio_codecs", ""), re.IGNORECASE)
    audio = bool(want_audio and aac and int(aac[1], 16) & 1)
    if want_audio and not audio:
        log.warning("The display does not support stereo AAC. Sharing video only.")
    return mode, port, audio


class RTSP:
    def __init__(self, conn, done):
        self.conn = conn
        self.done = done
        self.buf = bytearray()
        self.cseq = 0
        self.session = secrets.token_hex(6)
        self.url = f"rtsp://{conn.getsockname()[0]}/wfd1.0"

    def send(self, first, seq, headers="", body=""):
        message = f"{first}\r\nCSeq: {seq}\r\n{headers}"
        if body:
            message += f"Content-Type: text/parameters\r\nContent-Length: {len(body)}\r\n"
        self.conn.sendall((message + "\r\n" + body).encode("ascii"))

    def request(self, method, body="", headers=""):
        self.cseq += 1
        url = "*" if method == "OPTIONS" else self.url
        self.send(f"{method} {url} RTSP/1.0", self.cseq, headers, body)

    def receive(self, timeout):
        deadline = time.monotonic() + timeout
        while not self.done.is_set():
            pos = self.buf.find(b"\r\n\r\n")
            if pos >= 0:
                lines = self.buf[:pos].decode("ascii", "replace").split("\r\n")
                headers = {}
                for line in lines[1:]:
                    key, _, value = line.partition(":")
                    headers[key.lower()] = value.strip()
                size = int(headers.get("content-length", "0"))
                if not 0 <= size <= 65536:
                    raise RuntimeError("Invalid RTSP message length")
                end = pos + 4 + size
                if len(self.buf) >= end:
                    body = self.buf[pos + 4:end].decode("ascii", "replace")
                    del self.buf[:end]
                    return lines[0], headers, body
            if len(self.buf) > 131072:
                raise RuntimeError("RTSP message too large")
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            if select.select([self.conn], [], [], min(left, 0.2))[0]:
                data = self.conn.recv(8192)
                if not data:
                    raise EOFError("Miracast display disconnected")
                self.buf.extend(data)
        return None

    def setup(self, want_audio):
        self.request("OPTIONS", headers="Require: org.wfa.wfd1.0\r\n")
        options = accepted = False
        mode = port = None
        transport = False
        deadline = time.monotonic() + 40
        while not self.done.is_set():
            msg = self.receive(deadline - time.monotonic())
            if not msg:
                break
            first, headers, body = msg
            seq = int(headers["cseq"])
            method = first.split()[0]
            if method == "OPTIONS":
                self.send("RTSP/1.0 200 OK", seq, f"Public: {PUBLIC}\r\n")
                options = True
            elif method == "RTSP/1.0":
                if not first.startswith("RTSP/1.0 200 "):
                    raise RuntimeError(f"Display rejected Miracast negotiation: {first}")
                if seq != self.cseq:
                    continue
                if seq == 1:
                    accepted = True
                elif seq == 2:
                    mode, port, audio = negotiate(body, want_audio)
                    level = 2 if mode == 6 else 1
                    video = f"00 00 01 {level:02x} {1 << mode:08x} 00000000 00000000 00 0000 0000 00 none none"
                    self.request("SET_PARAMETER",
                                 f"wfd_video_formats: {video}\r\n"
                                 f"wfd_audio_codecs: {'AAC 00000001 00' if audio else 'none'}\r\n"
                                 f"wfd_presentation_URL: {self.url}/streamid=0 none\r\n"
                                 f"wfd_client_rtp_ports: RTP/AVP/UDP;unicast {port} 0 mode=play\r\n")
                elif seq == 3:
                    self.request("SET_PARAMETER", "wfd_trigger_method: SETUP\r\n")
            elif method == "SETUP" and port:
                value = headers.get("transport", "")
                match = re.search(r"client_port=(\d+)", value, re.IGNORECASE)
                if not match or int(match[1]) != port or "TCP" in value.upper():
                    raise RuntimeError("Unsupported Miracast RTP transport")
                self.send("RTSP/1.0 200 OK", seq,
                          f"Session: {self.session};timeout=30\r\n"
                          f"Transport: RTP/AVP/UDP;unicast;client_port={port}\r\n")
                transport = True
            elif method == "PLAY" and transport:
                self.send("RTSP/1.0 200 OK", seq, f"Session: {self.session}\r\n")
                return mode, port, audio
            else:
                self.send("RTSP/1.0 405 Method Not Allowed", seq)
            if options and accepted and self.cseq == 1:
                self.request("GET_PARAMETER", "wfd_video_formats\r\nwfd_audio_codecs\r\n"
                             "wfd_client_rtp_ports\r\nwfd_content_protection\r\n")
        if not self.done.is_set():
            raise RuntimeError("Timed out negotiating with the Miracast display")

    def monitor(self, video):
        session = f"Session: {self.session}\r\n"
        last = ping = time.monotonic()
        while not self.done.is_set():
            video.check()
            if time.monotonic() - last > 35:
                raise RuntimeError("Miracast display stopped responding")
            if time.monotonic() - ping >= 12:
                self.request("GET_PARAMETER", headers=session)
                ping = time.monotonic()
            msg = self.receive(0.25)
            if not msg:
                continue
            last = time.monotonic()
            first, headers, body = msg
            method = first.split()[0]
            if method == "RTSP/1.0":
                continue
            self.send("RTSP/1.0 200 OK", int(headers["cseq"]), session)
            if method == "TEARDOWN" or "wfd_trigger_method: TEARDOWN" in body:
                return
            if method == "PAUSE":
                video.pipe.set_state(video.Gst.State.PAUSED)
            if method == "PLAY":
                video.pipe.set_state(video.Gst.State.PLAYING)
            if method == "PLAY" or "wfd_idr_request" in body:
                video.request_key_frame()
        self.request("SET_PARAMETER", "wfd_trigger_method: TEARDOWN\r\n", session)


def output(ip, port):
    # WFD assigns the program map to PID 0x100, video to 0x1011 and AAC to 0x1100.
    return ('mpegtsmux name=out alignment=7 '
            'prog-map="program_map,sink_4113=(int)1,sink_4352=(int)1,PMT_1=(uint)256,PCR_1=(string)sink_4113" '
            '! rtpmp2tpay pt=33 mtu=1400 ! '
            f"udpsink host={ip} port={port} sync=false async=false")


def cast(args, target, src, done, state):
    with ExitStack() as stack:
        if target.peer:
            log.info("connecting via Wi-Fi Direct")
            local = stack.enter_context(NetworkManager().connect(target, done))
        else:
            local = local_ip_towards(target.ip)
        listener = stack.enter_context(socket.create_server((local, PORT)))
        listener.settimeout(0.25)
        if not target.peer:
            control = stack.enter_context(socket.create_connection((target.ip, target.port), 6))
            control.sendall(source_ready(args.name))
        log.info("waiting for Miracast display")
        deadline = time.monotonic() + 45
        while not done.is_set():
            if time.monotonic() > deadline:
                raise RuntimeError("No Miracast response. Check TCP port 7236 and receiver approval.")
            try:
                conn, (ip, _) = listener.accept()
            except TimeoutError:
                continue
            if target.ip and ip != target.ip:
                conn.close()
                continue
            stack.enter_context(conn)
            conn.settimeout(3)
            rtsp = RTSP(conn, done)
            params = rtsp.setup(args.audio)
            if not params:
                return
            mode, port, audio = params
            with Pipeline(args, src, MODES[mode], output(ip, port), audio) as video:
                state.update(video=video, sound=audio)
                log.info("sharing")
                rtsp.monitor(video)
            return
