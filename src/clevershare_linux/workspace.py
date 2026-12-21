"""Share one workspace: a virtual (headless) monitor that only the board shows.

Hyprland can capture monitors and windows, not workspaces. So a headless
output is added to the right of the real monitors, the chosen workspace is
moved onto it, and that output is captured. Touches map onto it like onto any
monitor. When sharing stops, the workspace goes back where it was and the
virtual monitor is removed. A new headless output brings its own empty
workspace, which is what "new empty workspace" shares.

Hyprland with a Lua config (``hyprland.lua``) takes ``hyprctl eval``; the
classic config takes ``hyprctl keyword`` / ``dispatch``. Both are tried.
"""
from __future__ import annotations

import json
import logging
import subprocess
import time
from dataclasses import dataclass

from . import hyprland

log = logging.getLogger(__name__)

NAME = "CLEVERSHARE"


@dataclass
class Workspace:
    id: int
    name: str
    monitor: str
    windows: int
    title: str

    @property
    def label(self) -> str:
        what = self.title or ("empty" if not self.windows else f"{self.windows} windows")
        if len(what) > 50:
            what = what[:49] + "…"
        return f"Workspace {self.name}: {what}"


def _hyprctl(*args: str) -> str:
    r = subprocess.run(["hyprctl", *args], capture_output=True, text=True)
    return (r.stdout + r.stderr).strip()


def _lua(code: str) -> bool:
    return _hyprctl("eval", code) == "ok"


def _s(v: str) -> str:
    return json.dumps(v)          # a valid Lua string literal for plain names


def workspaces() -> list[Workspace]:
    """Normal (not special) workspaces, by id; our own output's are left out."""
    out = json.loads(_hyprctl("workspaces", "-j"))
    ws = [Workspace(w["id"], w["name"], w["monitor"], w.get("windows", 0),
                    w.get("lastwindowtitle", ""))
          for w in out if w.get("id", 0) > 0 and w.get("monitor") != NAME]
    return sorted(ws, key=lambda w: w.id)


def active_workspace(monitor: str) -> int | None:
    for m in json.loads(_hyprctl("monitors", "-j")):
        if m["name"] == monitor:
            return m["activeWorkspace"]["id"]
    return None


def move_workspace(ws: int, monitor: str) -> None:
    if _lua(f"hl.dispatch(hl.dsp.workspace.move({{ workspace = {_s(str(ws))}, "
            f"monitor = {_s(monitor)} }}))"):
        return
    out = _hyprctl("dispatch", "moveworkspacetomonitor", str(ws), monitor)
    if out != "ok":
        raise RuntimeError(f"could not move workspace {ws} to {monitor}: {out}")


def _focus(ws: int) -> None:
    if not _lua(f"hl.dispatch(hl.dsp.focus({{ workspace = {int(ws)} }}))"):
        _hyprctl("dispatch", "workspace", str(ws))


def _cursor() -> tuple[int, int] | None:
    try:
        x, y = _hyprctl("cursorpos").split(",")
        return int(x), int(y)
    except ValueError:
        return None


def _move_cursor(pos: tuple[int, int]) -> None:
    if not _lua(f"hl.dispatch(hl.dsp.cursor.move({{ x = {pos[0]}, y = {pos[1]} }}))"):
        _hyprctl("dispatch", "movecursor", str(pos[0]), str(pos[1]))


def _focused_workspace() -> int | None:
    try:
        return json.loads(_hyprctl("activeworkspace", "-j"))["id"]
    except (ValueError, KeyError):
        return None


def reveal(ws: int) -> None:
    """Make ``ws`` the visible workspace on its monitor, then give focus and the
    pointer back to where they were (Hyprland can only show one by focusing it)."""
    focused, pos = _focused_workspace(), _cursor()
    _focus(ws)
    if focused is not None and focused != ws:
        _focus(focused)
    if pos:
        _move_cursor(pos)


def _set_mode(width: int, height: int, fps: int, scale: float) -> None:
    sc = f"{scale:g}"
    if _lua(f"hl.monitor({{ output = {_s(NAME)}, mode = {_s(f'{width}x{height}@{fps}')}, "
            f"position = \"auto-right\", scale = {sc} }})"):
        return
    out = _hyprctl("keyword", "monitor", f"{NAME},{width}x{height}@{fps},auto-right,{sc}")
    if out != "ok":
        raise RuntimeError(f"could not set the virtual monitor's mode: {out}")


def _find() -> hyprland.Monitor | None:
    return next((m for m in hyprland.monitors() if m.name == NAME), None)


class VirtualMonitor:
    def __init__(self, width: int, height: int, fps: int, scale: float = 1) -> None:
        self.width, self.height, self.fps, self.scale = width, height, fps, scale
        self.monitor: hyprland.Monitor | None = None
        self._moved: tuple[int, str] | None = None     # (workspace, original monitor)

    def open(self) -> hyprland.Monitor:
        if _find():                     # left over from a run that was killed
            log.info("removing a leftover virtual monitor %s", NAME)
            _hyprctl("output", "remove", NAME)
            time.sleep(0.3)
        out = _hyprctl("output", "create", "headless", NAME)
        if out != "ok":
            raise RuntimeError(f"could not create a virtual monitor: {out}")
        try:
            m = self._apply()
        except BaseException:
            _hyprctl("output", "remove", NAME)
            raise
        self.monitor = m
        log.debug("virtual monitor %s %dx%d at %d,%d", NAME, m.width, m.height, m.x, m.y)
        return m

    def _apply(self) -> hyprland.Monitor:
        _set_mode(self.width, self.height, self.fps, self.scale)
        end = time.monotonic() + 3
        while True:
            m = _find()
            if m and (m.width, m.height) == (self.width, self.height) \
                    and abs(m.scale - self.scale) < 0.01:
                return m
            if time.monotonic() > end:
                raise RuntimeError("the virtual monitor did not get the requested size")
            time.sleep(0.1)

    def resize(self, width: int, height: int, scale: float) -> hyprland.Monitor:
        """Change the size while it exists (the workspace on it stays)."""
        self.width, self.height, self.scale = width, height, scale
        self.monitor = self._apply()
        log.debug("virtual monitor now %dx%d at scale %g", width, height, scale)
        return self.monitor

    def show(self, ws: Workspace) -> None:
        """Move an existing workspace onto the virtual monitor."""
        move_workspace(ws.id, NAME)
        self._moved = (ws.id, ws.monitor)
        if active_workspace(NAME) != ws.id:
            reveal(ws.id)
        log.info("moved workspace %s from %s to the board", ws.name, ws.monitor)

    def close(self) -> None:
        pos = _cursor()
        if self._moved:
            ws, home = self._moved
            self._moved = None
            try:
                shown = active_workspace(home)       # what the user looks at there now
                move_workspace(ws, home)
                if shown is not None and shown != ws and active_workspace(home) == ws:
                    reveal(shown)
            except RuntimeError as e:
                log.warning("%s", e)
        if self.monitor:
            self.monitor = None
            # Hyprland moves any workspace still on it to another monitor.
            _hyprctl("output", "remove", NAME)
        if pos:                                      # removing an output warps the pointer
            time.sleep(0.1)
            _move_cursor(pos)
