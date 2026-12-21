"""Find a board from the PIN on its screen, without the network search (mDNS).

The PIN encodes the board's IPv4 address and which control port it listens on
(an index into ``CONTROL_PORTS``). Reimplemented from the Android client's
native libraries (``libPinCodeService.so`` ``ParsePinCodeImpl`` and
``libpin.so`` ``parse_pin``/``parse_pin_hex``):

* 6 characters, not all digits (e.g. ``TAA BBB``): base 32 (0-9, A-V); W X Y Z
  stand for 0 1 I O, which the board avoids showing. The top two of the 30 bits
  give the kind of address:

  - 3: 10.x.y.z, each byte XORed with a 2-bit key repeated in both nibbles;
  - 2: 172.16-31.y.z, the same with a 4-bit key and a 2-bit check;
  - 0, 1: an internet ("WAN") code that only the vendor's server resolves.

* 6 digits: 192.168.y.z (new format) or, in the old format, the last 13 bits
  of an address in the laptop's own subnet. Both are tried.
* 9 hex digits (old format): a full address, XORed with a 2-bit key.

The PIN also changes over time (a random key), and the board checks it again
when connecting, so a decoded address is only a hint: ``locate`` keeps the
first candidate where a control port answers.
"""
from __future__ import annotations

import fcntl
import ipaddress
import socket
import struct

from .session import CONTROL_PORTS

B32 = "0123456789ABCDEFGHIJKLMNOPQRSTUV"
SUBST = {"W": "0", "X": "1", "Y": "I", "Z": "O"}


class PinError(ValueError):
    pass


def normalize(pin: str) -> str:
    return "".join(pin.split()).upper()


def looks_like_pin(text: str) -> bool:
    p = normalize(text)
    return (len(p) == 6 and p.isalnum() and p.isascii()) or \
        (len(p) == 9 and all(c in "0123456789ABCDEF" for c in p))


def _ip(b0: int, b1: int, b2: int, b3: int) -> str:
    return f"{b0 & 255}.{b1 & 255}.{b2 & 255}.{b3 & 255}"


def _xor(byte: int, key: int) -> int:
    return (byte ^ (key << 4 | key)) & 255


def decode_new(pin: str) -> tuple[str, int]:
    """6 characters, libPinCodeService format → (ip, port index)."""
    p = "".join(SUBST.get(c, c) for c in normalize(pin))
    if len(p) != 6:
        raise PinError("a PIN has 6 characters")
    if p.isdigit():
        v = int(p)
        return _ip(192, 168, v, v >> 8), (v >> 16) & 3
    if any(c not in B32 for c in p):
        raise PinError("Invalid Clevershare PIN")
    v = int(p, 32)
    kind = (v >> 28) & 3
    if kind == 3:
        key = (v >> 26) & 3
        return _ip(10, _xor(v >> 16, key), _xor(v >> 8, key), _xor(v, key)), (v >> 24) & 3
    if kind == 2:
        if (v >> 24) & 3 != (v >> 22) & 3:
            raise PinError("Invalid PIN (check bits do not match)")
        key = (v >> 24) & 15
        return (_ip(172, 0x10 | (v >> 16) & 15, _xor(v >> 8, key), _xor(v, key)),
                (v >> 20) & 3)
    raise PinError("this PIN is an internet (WAN) code, which only the vendor's server "
                   "can resolve; enter the board's name or IP address instead")


def decode_old(pin: str, local_ip: str) -> tuple[str, int]:
    """6 digits relative to the laptop's subnet, libpin format → (ip, port index)."""
    p = normalize(pin)
    if not (len(p) == 6 and p.isdigit()):
        raise PinError("the old format has 6 digits")
    v = int(p)
    a, b, c, _ = (int(x) for x in local_ip.split("."))
    return _ip(a, b, (c & 0xE0) | (v >> 8) & 0x1F, v), (v >> 13) & 3


def decode_hex(pin: str) -> tuple[str, int]:
    """9 hex digits, libpin format → (ip, port index)."""
    p = normalize(pin)
    if len(p) != 9 or any(c not in "0123456789ABCDEF" for c in p):
        raise PinError("the hex format has 9 hex digits")
    v = int(p, 16)
    key = (v >> 32) & 0xC
    return _ip(*(_xor(v >> s, key) for s in (24, 16, 8, 0))), (v >> 32) & 3


def local_ipv4() -> list[str]:
    """The laptop's IPv4 addresses, except loopback."""
    out = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _, name in socket.if_nameindex():
            try:
                req = struct.pack("256s", name.encode()[:15])
                addr = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, req)[20:24])  # SIOCGIFADDR
            except OSError:
                continue
            if not ipaddress.ip_address(addr).is_loopback and addr not in out:
                out.append(addr)
    return out


def candidates(pin: str, local_ips: list[str] | None = None) -> list[tuple[str, int]]:
    """All (ip, control port) the PIN can stand for, most likely first.

    Raises PinError if it cannot stand for any (e.g. an internet code).
    """
    p = normalize(pin)
    found: list[tuple[str, int]] = []
    err: PinError | None = None
    if len(p) == 9:
        found.append(decode_hex(p))
    elif len(p) == 6:
        try:
            found.append(decode_new(p))
        except PinError as e:
            err = e
        if p.isdigit():
            for local in local_ips if local_ips is not None else local_ipv4():
                found.append(decode_old(p, local))
    else:
        raise PinError("Enter a six-character PIN or nine hexadecimal digits")
    if not found:
        raise err or PinError("Invalid Clevershare PIN")
    out = []
    for ip, idx in found:
        item = (ip, CONTROL_PORTS[idx])
        if item not in out:
            out.append(item)
    return out


def locate(pin: str, timeout: float = 2.0) -> tuple[str, int]:
    """The (ip, control port) the PIN stands for where a board answers."""
    tried = candidates(pin)
    for ip, port in tried:
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                return ip, port
        except OSError:
            continue
    where = ", ".join(f"{ip}:{port}" for ip, port in tried)
    raise PinError(f"no board answers at the address in the PIN ({where}); "
                   "the PIN may be mistyped or out of date, or the board is not reachable")
