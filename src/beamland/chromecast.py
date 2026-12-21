"""Google Cast Default Media Receiver with a private, sliding HLS playlist."""
import logging
import re
import secrets
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .castmedia import Pipeline
from .session import local_ip_towards

log = logging.getLogger(__name__)


@contextmanager
def publish(folder, receiver):
    prefix = "/" + secrets.token_urlsafe(24) + "/"
    local = local_ip_towards(receiver)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # do not log the secret URL

        def end_headers(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Range, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def do_OPTIONS(self):
            self.send_response(204)
            self.end_headers()

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            name = self.path.partition("?")[0].removeprefix(prefix)
            if (self.client_address[0] != receiver or not self.path.startswith(prefix)
                    or not re.fullmatch(r"live\.m3u8|part[0-9]+\.ts", name)):
                self.send_error(404)
                return
            try:
                data = (folder / name).read_bytes()
            except FileNotFoundError:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t" if name.endswith(".ts")
                             else "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command == "GET":
                with suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(data)

    with ThreadingHTTPServer((local, 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        worker.start()
        try:
            yield f"http://{local}:{server.server_port}{prefix}live.m3u8"
        finally:
            server.shutdown()
            worker.join()


def hls_output(folder):
    return (f'hlssink2 name=out target-duration=1 playlist-length=6 max-files=10 '
            f'location="{folder}/part%06d.ts" playlist-location="{folder}/live.m3u8"')


def cast(args, target, src, done, state):
    try:
        import pychromecast
        from pychromecast.const import CAST_TYPE_CHROMECAST
        from pychromecast.models import CastInfo, HostServiceInfo
    except ImportError as e:
        raise RuntimeError("Install PyChromecast to use Chromecast receivers") from e

    log.info("preparing Chromecast")
    # The display type is already known. Avoid a blocking HTTP device-type probe.
    info = CastInfo({HostServiceInfo(target.ip, target.port)},
                    uuid.uuid5(uuid.NAMESPACE_URL, target.ip), "Chromecast", target.name,
                    target.ip, target.port, CAST_TYPE_CHROMECAST, None)
    device = pychromecast.Chromecast(info, tries=2, retry_wait=1, timeout=5)
    media = device.media_controller
    url = None
    try:
        device.start()
        deadline = time.monotonic() + 12
        while not device.status_event.wait(0.1):
            if done.is_set():
                return
            if time.monotonic() > deadline or not device.socket_client.is_alive():
                raise RuntimeError("Could not connect to Chromecast")
        with tempfile.TemporaryDirectory(prefix="beamland-") as directory:
            folder = Path(directory)
            playlist = folder / "live.m3u8"
            mode = (1280, 720, min(30, max(1, args.fps)))
            with publish(folder, target.ip) as url, Pipeline(
                    args, src, mode, hls_output(folder), args.audio) as video:
                deadline = time.monotonic() + 20
                while not done.wait(0.1):
                    video.check()
                    if playlist.exists() and playlist.read_bytes().count(b"#EXTINF") >= 3:
                        break
                    if time.monotonic() > deadline:
                        raise RuntimeError("Chromecast video did not start")
                if done.is_set():
                    return
                log.info("waiting for Chromecast playback on TCP port %s", urlsplit(url).port)
                media.play_media(url, "application/x-mpegURL", title="Beamland", stream_type="LIVE",
                                 media_info={"hlsSegmentFormat": "TS", "hlsVideoSegmentFormat": "MPEG2_TS"})
                deadline = time.monotonic() + 30
                playing = False
                while not done.wait(0.2):
                    video.check()
                    status = media.status
                    if not device.socket_client.is_alive():
                        raise RuntimeError("Lost connection to Chromecast")
                    if status.content_id == url and status.player_state == "PLAYING":
                        if not playing:
                            playing = True
                            state.update(video=video, sound=args.audio)
                            log.info("sharing")
                    elif playing and (status.content_id != url or status.player_is_idle):
                        return
                    elif not playing and time.monotonic() > deadline:
                        raise RuntimeError("Chromecast did not start playback. Check receiver access "
                                           "to this computer’s HTTP port.")
    finally:
        if url and media.status and media.status.content_id == url:
            with suppress(Exception):
                media.stop(timeout=3)
        with suppress(Exception):
            device.disconnect(timeout=3)
