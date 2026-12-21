"""Loopback receiver tests. No screen, external display or Wi-Fi changes required."""
import importlib.util
import socket
import struct
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import urlopen

from clevershare_linux import capture, cli, miracast, receivers


def plugins(*names):
    if not capture.gst_available():
        return False
    from gi.repository import Gst
    Gst.init(None)
    return all(Gst.ElementFactory.find(name) for name in names)


class Displays(unittest.TestCase):
    def test_video_receivers_only(self):
        data = """=;wlan0;IPv4;cc;_googlecast._tcp;local;cc.local;192.0.2.1;8009;"fn=Living Room" "ca=5"
=;wlan0;IPv4;audio;_googlecast._tcp;local;speaker.local;192.0.2.2;8009;"ca=4"
=;wlan0;IPv6;cc;_googlecast._tcp;local;cc.local;::1;8009;"ca=5" """
        devices = receivers.parse_services("chromecast", data)
        self.assertEqual(devices, [receivers.Receiver("chromecast", "Living Room", "192.0.2.1", 8009)])

    def test_manual(self):
        self.assertEqual(receivers.manual("miracast", "192.0.2.3").port, 7250)
        with self.assertRaises(RuntimeError):
            receivers.manual("chromecast", "not an address")

    def test_wifi_direct_cleanup(self):
        nm = receivers.NetworkManager.__new__(receivers.NetworkManager)
        nm.V = lambda sig, data: data
        nm.call = Mock(return_value=("/profile", "/active", {}))
        nm.properties = Mock(side_effect=[{"State": 2, "Ip4Config": "/ip"},
                                          {"AddressData": [{"address": "192.0.2.1"}]}])
        target = receivers.Receiver("miracast", "TV", device="/device", peer="/peer", mac="mac")
        with self.assertRaisesRegex(RuntimeError, "test"), nm.connect(target, threading.Event()) as ip:
            self.assertEqual(ip, "192.0.2.1")
            raise RuntimeError("test")
        self.assertEqual(nm.call.call_args.args[2:], ("DeactivateConnection", ("/active",)))

    def test_no_udp(self):
        with self.assertRaises(RuntimeError):
            miracast.negotiate("wfd_client_rtp_ports: RTP/AVP/TCP;unicast 10000 0 mode=play", False)


class LocalCasting(unittest.TestCase):
    @unittest.skipUnless(plugins("mpegtsmux", "rtpmp2tpay", "x264enc", "avenc_aac"),
                         "requires GStreamer RTP, H.264 and AAC")
    def test_miracast(self):
        with socket.create_server(("127.0.0.1", 0)) as signal, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp, \
                socket.create_server(("127.0.0.1", 0)) as reserved:
            port = reserved.getsockname()[1]
            reserved.close()
            signal.settimeout(4)
            udp.bind(("127.0.0.1", 0))
            udp.settimeout(4)
            rtp = udp.getsockname()[1]
            args = cli.parse_args(["--protocol", "miracast", "--test-pattern", "--audio"])
            args.receiver = receivers.Receiver("miracast", "TV", *signal.getsockname())
            done = threading.Event()
            with patch.object(miracast, "PORT", port), ThreadPoolExecutor(1) as pool:
                result = pool.submit(cli.run, args, done, {})
                try:
                    with closing(signal.accept()[0]) as conn:
                        header = conn.recv(4, socket.MSG_WAITALL)
                        length, version, command = struct.unpack("!HBB", header)
                        self.assertEqual((version, command), (1, 1))
                        self.assertIn(struct.pack("!H", port), conn.recv(length - 4, socket.MSG_WAITALL))
                        with socket.create_connection(("127.0.0.1", port), 3) as sock:
                            peer = miracast.RTSP(sock, done)
                            def receive(prefix):
                                first, headers, body = peer.receive(3)
                                self.assertTrue(first.startswith(prefix), first)
                                return int(headers["cseq"]), body

                            seq, _ = receive("OPTIONS")
                            peer.send("OPTIONS * RTSP/1.0", 10)
                            peer.send("RTSP/1.0 200 OK", seq)
                            receive("RTSP/1.0 200")
                            seq, _ = receive("GET_PARAMETER")
                            peer.send("RTSP/1.0 200 OK", seq, body=(
                                "wfd_video_formats: 00 00 01 01 00000021 00000000 00000000 00 0000 0000 00 none none\r\n"
                                "wfd_audio_codecs: AAC 00000001 00\r\n"
                                f"wfd_client_rtp_ports: RTP/AVP/UDP;unicast {rtp} 0 mode=play\r\n"))
                            seq, body = receive("SET_PARAMETER")
                            self.assertIn("00000020", body)
                            peer.send("RTSP/1.0 200 OK", seq)
                            seq, body = receive("SET_PARAMETER")
                            self.assertIn("SETUP", body)
                            peer.send("RTSP/1.0 200 OK", seq)
                            peer.send("SETUP rtsp://localhost/wfd1.0/streamid=0 RTSP/1.0", 11,
                                      f"Transport: RTP/AVP/UDP;unicast;client_port={rtp}\r\n")
                            receive("RTSP/1.0 200")
                            peer.send("PLAY rtsp://localhost/wfd1.0 RTSP/1.0", 12)
                            receive("RTSP/1.0 200")
                            pids = set()
                            for _ in range(50):
                                packet = udp.recv(2048)
                                self.assertEqual(packet[1] & 127, 33)
                                for i in range(12, len(packet), 188):
                                    self.assertEqual(packet[i], 0x47)
                                    pids.add(int.from_bytes(packet[i+1:i+3], "big") & 8191)
                                if {0, 256, 4113, 4352} <= pids:
                                    break
                            self.assertTrue({0, 256, 4113, 4352} <= pids, pids)
                            peer.send("TEARDOWN rtsp://localhost/wfd1.0 RTSP/1.0", 13)
                            receive("RTSP/1.0 200")
                            self.assertEqual(result.result(timeout=3), 0)
                finally:
                    done.set()

    @unittest.skipUnless(importlib.util.find_spec("pychromecast") and
                         plugins("hlssink2", "x264enc", "avenc_aac"), "requires Cast and HLS")
    def test_chromecast(self):
        args = cli.parse_args(["--protocol", "chromecast", "--test-pattern", "--audio", "127.0.0.1"])
        device = Mock()
        media = device.media_controller
        done, state = threading.Event(), {}
        def load(url, mime, **opts):
            with urlopen(url, timeout=2) as response:
                self.assertEqual(response.headers["Access-Control-Allow-Origin"], "*")
                playlist = response.read().decode()
            self.assertIn("#EXTM3U", playlist)
            part = next(p for p in playlist.splitlines() if p.endswith(".ts"))
            with urlopen(urljoin(url, part), timeout=2) as response:
                self.assertEqual(response.read(1), b"G")
            with self.assertRaises(HTTPError) as error:
                urlopen(urljoin(url, "/live.m3u8"), timeout=2)
            error.exception.close()
            media.status = SimpleNamespace(content_id=url, player_state="PLAYING",
                                           player_is_playing=True, player_is_idle=False)
        media.play_media.side_effect = load
        with patch("pychromecast.Chromecast", return_value=device), \
                ThreadPoolExecutor(1) as pool:
            result = pool.submit(cli.run, args, done, state)
            try:
                deadline = time.monotonic() + 12
                while "video" not in state and not result.done() and time.monotonic() < deadline:
                    time.sleep(.1)
                if result.done():
                    result.result()
                self.assertGreater(state["video"].frames, 0)
            finally:
                done.set()
            self.assertEqual(result.result(timeout=4), 0)
        media.stop.assert_called_once()
        device.disconnect.assert_called_once()
