"""Monitor layout from Hyprland (hyprctl), used for capture size and pointer mapping."""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass


@dataclass
class Monitor:
    name: str
    x: int            # layout position (logical px)
    y: int
    width: int        # physical pixels (what wf-recorder captures)
    height: int
    scale: float
    transform: int
    focused: bool

    @property
    def logical_size(self) -> tuple[float, float]:
        w, h = self.width / self.scale, self.height / self.scale
        return (h, w) if self.transform % 2 else (w, h)

    @property
    def rect(self) -> Rect:
        return (self.x, self.y, *self.logical_size)

    @property
    def pixel_size(self) -> tuple[int, int]:
        """Size of the picture as shown (rotation applied), in physical pixels."""
        return (self.height, self.width) if self.transform % 2 else (self.width, self.height)


Rect = tuple[float, float, float, float]      # x, y, width, height in layout (logical) px


def monitors() -> list[Monitor]:
    if not shutil.which("hyprctl"):
        raise RuntimeError("hyprctl not found: this client currently needs Hyprland")
    out = subprocess.run(["hyprctl", "monitors", "-j"], check=True,
                         capture_output=True, text=True).stdout
    return [Monitor(m["name"], m["x"], m["y"], m["width"], m["height"], m["scale"],
                    m.get("transform", 0), m.get("focused", False))
            for m in json.loads(out) if not m.get("disabled")]


def pick(name: str | None) -> Monitor:
    mons = monitors()
    if name:
        for m in mons:
            if m.name == name:
                return m
        raise RuntimeError(f"monitor {name!r} not found; have {[m.name for m in mons]}")
    return next((m for m in mons if m.focused), mons[0])


def size_matches(m: Monitor, size: tuple[int, int] | None) -> bool:
    lw, lh = m.logical_size
    return size in ((round(lw), round(lh)), m.pixel_size)


def match_stream(position: tuple[int, int] | None, size: tuple[int, int] | None,
                 mons: list[Monitor], expect: Monitor | None = None
                 ) -> tuple[Rect | None, tuple[int, int] | None]:
    """Where a portal stream sits in the layout, and its size in physical pixels.

    Hyprland's portal reports every monitor at position (0, 0), so a stream is
    matched by its size: to ``expect`` (the monitor the user was told to pick)
    if the size fits, else to the only monitor of that size. Windows, regions
    and ambiguous cases get no rect (touches cannot be placed).
    """
    if size is None:
        return None, None
    if expect and size_matches(expect, size):
        return expect.rect, expect.pixel_size
    same = [m for m in mons if size_matches(m, size)]
    if len(same) == 1:
        return same[0].rect, same[0].pixel_size
    return None, size


class LayoutMapper:
    """Maps board coordinates (0..65535 over the shared area) to the absolute
    device range (0..65535 over the bounding box of all monitors), which is how
    the compositor maps an absolute pointer that is not bound to an output."""

    def __init__(self, target: Rect, all_monitors: list[Monitor]) -> None:
        boxes = [m.rect for m in all_monitors]
        self.bx = min(b[0] for b in boxes)
        self.by = min(b[1] for b in boxes)
        self.bw = max(b[0] + b[2] for b in boxes) - self.bx
        self.bh = max(b[1] + b[3] for b in boxes) - self.by
        self.tx, self.ty, self.tw, self.th = target

    def __call__(self, x: float, y: float) -> tuple[int, int]:
        lx = self.tx + x / 65535 * self.tw
        ly = self.ty + y / 65535 * self.th
        return (round((lx - self.bx) / self.bw * 65535),
                round((ly - self.by) / self.bh * 65535))
