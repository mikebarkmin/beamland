"""Which monitor did the user pick in the portal's picker?

Hyprland's portal reports a monitor stream's size but not which monitor it is
(position is always 0,0, and the PipeWire node carries no name). When more than
one monitor has that size, one small frame of the stream is compared with a
screenshot of each candidate (grim); the clearly closest one wins.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile

log = logging.getLogger(__name__)

W, H = 64, 36
SCALE = f"videoconvert ! videoscale ! video/x-raw,format=GRAY8,width={W},height={H}"


def _grab(desc: str, timeout_s: float = 3) -> bytes | None:
    import gi
    gi.require_version("Gst", "1.0")
    gi.require_version("GstApp", "1.0")
    from gi.repository import Gst, GstApp  # noqa: F401 (GstApp: appsink methods)
    Gst.init(None)
    pipe = Gst.parse_launch(f"{desc} ! {SCALE} ! appsink name=sink sync=false max-buffers=1")
    try:
        pipe.set_state(Gst.State.PLAYING)
        sample = pipe.get_by_name("sink").try_pull_sample(int(timeout_s * Gst.SECOND))
        if sample is None:
            return None
        buf = sample.get_buffer()
        return buf.extract_dup(0, buf.get_size())[:W * H]
    finally:
        pipe.set_state(Gst.State.NULL)


def _diff(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / max(len(a), 1)


def which_monitor(stream, candidates: list):
    """Return the candidate monitor that the stream shows, or None if unsure."""
    if not shutil.which("grim"):
        log.debug("grim not found: cannot tell the picked monitor apart")
        return None
    fd = os.dup(stream.fd)          # pipewiresrc may close it; the encoder needs the original
    frame = _grab(f"pipewiresrc fd={fd} path={stream.node_id} always-copy=true")
    if frame is None:
        log.debug("no frame from the portal stream to compare")
        return None
    scores = []
    with tempfile.TemporaryDirectory() as tmp:
        for m in candidates:
            path = os.path.join(tmp, f"{m.name}.png")
            r = subprocess.run(["grim", "-o", m.name, path], capture_output=True)
            if r.returncode != 0:
                continue
            shot = _grab(f"filesrc location={path} ! pngdec ! imagefreeze num-buffers=1")
            if shot:
                scores.append((_diff(frame, shot), m))
    scores.sort(key=lambda s: s[0])
    log.debug("picture differences: %s", ", ".join(f"{m.name} {d:.1f}" for d, m in scores))
    if not scores:
        return None
    if len(scores) == 1 or scores[0][0] < 0.5 * scores[1][0] and scores[1][0] > 2:
        return scores[0][1]
    return None                      # the monitors look alike: do not guess
