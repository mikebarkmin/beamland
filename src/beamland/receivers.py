"""Network display discovery. Keep the receiver's transport separate from its label."""
from __future__ import annotations

import ipaddress
import logging
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass

from . import discovery

log = logging.getLogger(__name__)
NAMES = {"chromecast": "Chromecast", "miracast": "Miracast"}
NM = "org.freedesktop.NetworkManager"
ROOT = "/org/freedesktop/NetworkManager"
P2P = NM + ".Device.WifiP2P"


@dataclass(frozen=True)
class Receiver:
    protocol: str
    name: str
    ip: str = ""
    port: int = 0
    device: str = ""
    peer: str = ""
    mac: str = ""

    @property
    def label(self):
        method = " · Wi-Fi Direct" if self.peer else ""
        return f"{self.name} · {NAMES[self.protocol]}{method}"


def manual(protocol, address):
    try:
        ip = ipaddress.IPv4Address(address)
        if ip.is_multicast or ip.is_unspecified or int(ip) == 0xffffffff:
            raise ValueError
    except ValueError:
        raise RuntimeError("Enter the receiver’s IPv4 address") from None
    return Receiver(protocol, str(ip), str(ip), 8009 if protocol == "chromecast" else 7250)


def parse_services(protocol, text):
    found = {}
    for line in text.splitlines():
        fields = line.split(";", 9)
        if len(fields) < 9 or fields[0] != "=" or fields[2] != "IPv4":
            continue
        try:
            ip = manual(protocol, fields[7]).ip
            port = int(fields[8])
        except (RuntimeError, ValueError):
            continue
        if not 0 < port <= 65535:
            continue
        name = discovery._unescape(fields[3])
        if protocol == "chromecast" and len(fields) == 10:
            txt = dict(re.findall(r'"(\w+)=([^"]*)"', fields[9]))
            if re.fullmatch(r"[0-9]{1,10}", txt.get("ca", "")) and not int(txt["ca"]) & 1:
                continue  # speakers and audio groups
            name = discovery._unescape(txt.get("fn") or fields[3])
        found[ip, port] = Receiver(protocol, name, ip, port)
    return list(found.values())


def _mdns(protocol):
    service = "_googlecast._tcp" if protocol == "chromecast" else "_display._tcp"
    try:
        out = subprocess.run(["avahi-browse", "-rtp", service], timeout=5,
                             capture_output=True, text=True, errors="replace", check=False).stdout
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode(errors="replace")
    except OSError as e:
        log.info("mDNS unavailable: %s", e)
        return []
    return parse_services(protocol, out)


class NetworkManager:
    def __init__(self):
        from gi.repository import Gio, GLib
        self.V = GLib.Variant
        self.error = GLib.Error
        try:
            self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except GLib.Error as e:
            raise RuntimeError(e.message) from e

    def call(self, path, interface, method, args=None):
        try:
            result = self.bus.call_sync(NM, path, interface, method, args, None, 0, 5000, None)
        except self.error as e:
            raise RuntimeError(f"NetworkManager {method}: {e.message}") from e
        return result.unpack()

    def properties(self, path, interface):
        return self.call(path, "org.freedesktop.DBus.Properties", "GetAll",
                         self.V("(s)", (interface,)))[0]

    def discover(self):
        devices = []
        for path in self.call(ROOT, NM, "GetDevices")[0]:
            if self.properties(path, NM + ".Device")["DeviceType"] == 30:
                self.call(path, P2P, "StartFind", self.V("(a{sv})", ({"timeout": self.V("i", 6)},)))
                devices.append(path)
        if devices:
            time.sleep(5)
        for device in devices:
            for path in self.properties(device, P2P)["Peers"]:
                try:
                    info = self.properties(path, NM + ".WifiP2PPeer")
                except RuntimeError:
                    continue  # peer left during discovery
                if info.get("WfdIEs"):
                    yield Receiver("miracast", info["Name"] or info["HwAddress"],
                                   device=device, peer=path, mac=info["HwAddress"])

    @contextmanager
    def connect(self, target, done):
        """Create a temporary, non-default Wi-Fi Direct connection for this share."""
        V = self.V
        settings = {
            "connection": {"id": V("s", "Beamland"), "type": V("s", "wifi-p2p"),
                           "autoconnect": V("b", False)},
            "wifi-p2p": {"peer": V("s", target.mac),
                         "wfd-ies": V("ay", bytes.fromhex("00 0006 0090 1c44 00c8"))},
            "ipv4": {"method": V("s", "auto"), "never-default": V("b", True)},
            "ipv6": {"method": V("s", "disabled")},
        }
        options = {"persist": V("s", "volatile"), "bind-activation": V("s", "dbus-client")}
        _, active, _ = self.call(ROOT, NM, "AddAndActivateConnection2",
                                 V("(a{sa{sv}}ooa{sv})", (settings, target.device,
                                                           target.peer, options)))
        try:
            deadline = time.monotonic() + 60
            while not done.is_set() and time.monotonic() < deadline:
                props = self.properties(active, NM + ".Connection.Active")
                if props["State"] == 2 and props["Ip4Config"] != "/":
                    data = self.properties(props["Ip4Config"], NM + ".IP4Config")["AddressData"]
                    if data:
                        yield data[0]["address"]
                        return
                if props["State"] >= 3:
                    break
                done.wait(0.25)
            raise RuntimeError("Wi-Fi Direct connection failed. Refresh displays and retry.")
        finally:
            try:
                self.call(ROOT, NM, "DeactivateConnection", V("(o)", (active,)))
            except RuntimeError as e:
                log.info("Wi-Fi Direct cleanup: %s", e)


def _direct():
    try:
        return list(NetworkManager().discover())
    except (ImportError, RuntimeError, KeyError) as e:
        log.info("Wi-Fi Direct discovery unavailable: %s", e)
        return []


def discover(protocol=None):
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(_mdns, p) for p in NAMES if not protocol or p == protocol]
        if protocol != "chromecast":
            jobs.append(pool.submit(_direct))
        return sorted((r for job in jobs for r in job.result()), key=lambda r: r.label.casefold())


def select(protocol, name):
    from . import prompt
    if name and discovery.is_ip(name):
        return manual(protocol, name)
    devices = discover(protocol)
    if name:
        devices = [d for d in devices if name.casefold() in (d.name.casefold(), d.mac.casefold())]
    if not devices:
        raise RuntimeError(f"No matching {NAMES[protocol]} display found")
    if len(devices) == 1 and name:
        return devices[0]
    options = [(str(i), f"{d.label} ({d.ip or d.mac})") for i, d in enumerate(devices)]
    return devices[int(prompt.choose("Select a display", options))]


def run(args, done, state):
    from . import castmedia, chromecast, miracast
    if args.pin or args.output or args.workspace or args.capture == "wf-recorder":
        raise RuntimeError("Use the desktop picker without a PIN, -o or -w for network displays")
    target = getattr(args, "receiver", None) or select(args.protocol, args.board)
    backend = chromecast if target.protocol == "chromecast" else miracast
    log.info("connecting to %s", target.label)
    try:
        if not done.is_set():
            with castmedia.source(args, done) as src:
                if not done.is_set():
                    backend.cast(args, target, src, done, state)
    except Exception as e:
        if not done.is_set():
            raise RuntimeError(f"{NAMES[target.protocol]}: {e}") from e
    finally:
        state.pop("video", None)
        state.pop("sound", None)
    return 0
