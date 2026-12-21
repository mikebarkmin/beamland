"""Find receivers by name. Clevershare boards announce themselves as AirPlay
receivers (``_airplay._tcp``) under their room name, e.g. ``Demo-Room-1``."""
from __future__ import annotations

import ipaddress
import shutil
import socket
import subprocess


def is_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def browse(timeout: float = 6.0) -> dict[str, list[str]]:
    """Return {receiver name: [IPv4 addresses]} for all AirPlay receivers seen
    (a board can announce several, e.g. Wi-Fi and LAN)."""
    if not shutil.which("avahi-browse"):
        raise RuntimeError("avahi-browse not found; pass the board's IP address instead")
    try:
        out = subprocess.run(["avahi-browse", "-rtp", "_airplay._tcp"], capture_output=True,
                             text=True, timeout=timeout).stdout
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
    found: dict[str, list[str]] = {}
    for line in out.splitlines():
        f = line.split(";")
        if len(f) > 7 and f[0] == "=" and f[2] == "IPv4":
            ips = found.setdefault(_unescape(f[3]), [])
            if f[7] not in ips:
                ips.append(f[7])
    return found


def pick_address(ips: list[str]) -> str:
    """Pick the first address where a Clevershare control port answers."""
    from .session import CONTROL_PORTS
    for ip in ips:
        for port in CONTROL_PORTS:
            try:
                with socket.create_connection((ip, port), timeout=1.5):
                    return ip
            except OSError:
                continue
    return ips[0]


def resolve(board: str) -> str:
    if is_ip(board):
        return board
    found = browse()
    q = board.lower()
    # prefer names ending with the query ("Room-1" → "Demo-Room-1", not "…-Room-10"),
    # then any name containing it
    for test in (lambda n: n.lower() == q,
                 lambda n: n.lower().endswith(q),
                 lambda n: q in n.lower()):
        matches = [(n, ips) for n, ips in found.items() if test(n)]
        if len(matches) == 1:
            return pick_address(matches[0][1])
        if len(matches) > 1:
            raise RuntimeError(f"{board!r} is ambiguous: {sorted(n for n, _ in matches)}")
    raise RuntimeError(f"board {board!r} not found via mDNS")


def _unescape(s: str) -> str:
    # avahi escapes as \DDD (decimal)
    out, i = "", 0
    while i < len(s):
        if s[i] == "\\" and s[i + 1:i + 4].isdigit():
            out += chr(int(s[i + 1:i + 4]))
            i += 4
        else:
            out += s[i]
            i += 1
    return out
