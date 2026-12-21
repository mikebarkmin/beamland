"""Discover native monitor layouts once per share, independently of portal input."""
import json
import logging
import os
import subprocess

from . import hyprland

log = logging.getLogger(__name__)


def monitors():
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":")
    try:
        if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or "hyprland" in desktop:
            return hyprland.monitors()
        if os.environ.get("SWAYSOCK") or "sway" in desktop:
            result = subprocess.run(["swaymsg", "-t", "get_outputs", "-r"], check=True,
                                    capture_output=True, text=True, timeout=3)
            return [_sway_monitor(m) for m in json.loads(result.stdout) if m["active"]]
    except (RuntimeError, OSError, subprocess.SubprocessError, KeyError, ValueError) as e:
        log.warning("cannot read monitor layout: %s", e)
    return []


def _sway_monitor(m):
    rect, mode = m["rect"], m["current_mode"]
    rotated = m["transform"].endswith(("90", "270"))
    return hyprland.Monitor(m["name"], rect["x"], rect["y"], mode["width"], mode["height"],
                            m["scale"], int(rotated), m["focused"])
