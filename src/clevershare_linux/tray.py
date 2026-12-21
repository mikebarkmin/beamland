"""Tray icon (StatusNotifierItem) with a menu (com.canonical.dbusmenu), over D-Bus.

GTK 4 has no tray API and libayatana-appindicator is GTK 3 only, so both
interfaces are served directly with Gio. Works with tray hosts that implement
StatusNotifierWatcher (waybar, KDE; GNOME with the AppIndicator extension).
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib  # noqa: E402

log = logging.getLogger(__name__)

WATCHER = "org.kde.StatusNotifierWatcher"
ITEM_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"

ITEM_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate"><arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/></method>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/></method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
</node>"""

MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{sv}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{sv})" name="properties" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="name" direction="in"/>
      <arg type="v" name="value" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="eventId" direction="in"/>
      <arg type="v" name="data" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" name="events" direction="in"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="ai" name="updatesNeeded" direction="out"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg type="a(ia{sv})" name="updatedProps"/>
      <arg type="a(ia{sas})" name="removedProps"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg type="u" name="revision"/>
      <arg type="i" name="parent"/>
    </signal>
  </interface>
</node>"""


PIXMAP_SIZES = (16, 22, 24, 32, 48, 64)
LIGHT, DARK = "#ffffff", "#2e3436"      # icon colour on a dark / light bar
# Share of the icon's square the symbol fills; the rest is a transparent margin
# (hosts scale the pixmap to their icon size, so this makes it look smaller).
ICON_SCALE = 0.75


ICON_DIR = Path(__file__).parent / "icons"     # Beamland's own icons


def _icon_file(name: str) -> Path | None:
    own = ICON_DIR / f"{name}.svg"
    if own.exists():
        return own
    dirs = [os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")]
    dirs += (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    for d in dirs:
        for theme in ("Adwaita", "hicolor"):
            found = sorted(Path(d, "icons", theme).glob(f"**/{name}.svg"))
            if found:
                return found[0]
    return None


@lru_cache(maxsize=32)
def icon_pixmaps(name: str, color: str) -> tuple[tuple[int, int, bytes], ...]:
    """A symbolic icon drawn in ``color``, as SNI pixmaps (ARGB32, big-endian).

    Tray hosts such as waybar draw symbolic icons as they are (dark grey), which
    is unreadable on a dark bar; pixmaps in the right colour avoid that.
    """
    path = _icon_file(name)
    if path is None:
        return ()
    svg = re.sub(r"(fill|stroke)(=\"|:\s*)#[0-9a-fA-F]{3,8}", rf"\g<1>\g<2>{color}",
                 path.read_text())
    out = []
    for size in PIXMAP_SIZES:
        stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(svg.encode()))
        inner = max(1, round(size * ICON_SCALE))
        try:
            glyph = GdkPixbuf.Pixbuf.new_from_stream_at_scale(stream, inner, inner, True, None)
        except GLib.Error as e:
            log.debug("tray icon %s: %s", name, e.message)
            return ()
        if not glyph.get_has_alpha():
            glyph = glyph.add_alpha(False, 0, 0, 0)
        pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, size, size)
        pb.fill(0)                          # transparent
        gw, gh = glyph.get_width(), glyph.get_height()
        glyph.copy_area(0, 0, gw, gh, pb, (size - gw) // 2, (size - gh) // 2)
        w, h, stride = pb.get_width(), pb.get_height(), pb.get_rowstride()
        data = pb.get_pixels()
        argb = bytearray(w * h * 4)
        for y in range(h):
            row = data[y * stride:y * stride + w * 4]
            o = y * w * 4
            argb[o + 0:o + w * 4:4] = row[3::4]
            argb[o + 1:o + w * 4:4] = row[0::4]
            argb[o + 2:o + w * 4:4] = row[1::4]
            argb[o + 3:o + w * 4:4] = row[2::4]
        out.append((w, h, bytes(argb)))
    return tuple(out)


@dataclass
class MenuItem:
    label: str = ""
    action: Callable[[], None] | None = None
    enabled: bool = True
    visible: bool = True
    separator: bool = False
    icon: str = ""

    def props(self) -> dict[str, GLib.Variant]:
        if self.separator:
            return {"type": GLib.Variant("s", "separator"),
                    "visible": GLib.Variant("b", self.visible)}
        p = {"label": GLib.Variant("s", self.label),
             "enabled": GLib.Variant("b", self.enabled and self.action is not None),
             "visible": GLib.Variant("b", self.visible)}
        if self.icon:
            p["icon-name"] = GLib.Variant("s", self.icon)
        return p


@dataclass
class TrayState:
    icon: str = "beamland-symbolic"
    status: str = "Active"              # Active, Passive or NeedsAttention
    title: str = "Beamland"
    tooltip: str = ""
    items: list[MenuItem] = field(default_factory=list)


class Tray:
    """A tray icon. ``on_activate`` runs on a left click; the menu comes from ``set()``."""

    def __init__(self, app_id: str, on_activate: Callable[[], None]) -> None:
        self.app_id = app_id
        self.on_activate = on_activate
        self.state = TrayState()
        self.dark = False               # the bar is dark: draw the icon white
        self.revision = 1
        self.available = False          # a tray host has the icon
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        item_info = Gio.DBusNodeInfo.new_for_xml(ITEM_XML).interfaces[0]
        menu_info = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
        self._ids = [
            self.bus.register_object(ITEM_PATH, item_info, self._item_call, self._item_prop),
            self.bus.register_object(MENU_PATH, menu_info, self._menu_call, self._menu_prop),
        ]
        self._own = Gio.bus_own_name_on_connection(
            self.bus, self.name, Gio.BusNameOwnerFlags.NONE, None, None)
        # The tray host may start later or restart (waybar reload): register each time.
        self._watch = Gio.bus_watch_name_on_connection(
            self.bus, WATCHER, Gio.BusNameWatcherFlags.NONE,
            lambda *_: self._register(), lambda *_: self._lost())

    # -- registration -------------------------------------------------------
    def _register(self) -> None:
        def done(bus, result) -> None:
            try:
                bus.call_finish(result)
                self.available = True
                log.debug("tray icon registered")
            except GLib.Error as e:
                log.info("no tray icon: %s", e.message)
        self.bus.call(WATCHER, "/StatusNotifierWatcher", WATCHER, "RegisterStatusNotifierItem",
                      GLib.Variant("(s)", (self.name,)), None, Gio.DBusCallFlags.NONE, -1,
                      None, done)

    def _lost(self) -> None:
        self.available = False

    def close(self) -> None:
        for i in self._ids:
            self.bus.unregister_object(i)
        Gio.bus_unown_name(self._own)
        Gio.bus_unwatch_name(self._watch)

    # -- updates ------------------------------------------------------------
    def set(self, state: TrayState) -> None:
        old, self.state = self.state, state
        emit = []
        if state.icon != old.icon:
            emit.append(("NewIcon", None))
        if state.status != old.status:
            emit.append(("NewStatus", GLib.Variant("(s)", (state.status,))))
        if state.title != old.title:
            emit.append(("NewTitle", None))
        if (state.tooltip, state.title) != (old.tooltip, old.title):
            emit.append(("NewToolTip", None))
        for name, args in emit:
            self._signal(ITEM_PATH, "org.kde.StatusNotifierItem", name, args)
        if [i.props() for i in state.items] != [i.props() for i in old.items]:
            self.revision += 1
            self._signal(MENU_PATH, "com.canonical.dbusmenu", "LayoutUpdated",
                         GLib.Variant("(ui)", (self.revision, 0)))

    def set_dark(self, dark: bool) -> None:
        if dark != self.dark:
            self.dark = dark
            self._signal(ITEM_PATH, "org.kde.StatusNotifierItem", "NewIcon", None)

    def _signal(self, path: str, iface: str, name: str, args) -> None:
        try:
            self.bus.emit_signal(None, path, iface, name, args)
        except GLib.Error as e:
            log.debug("tray signal %s failed: %s", name, e.message)

    # -- org.kde.StatusNotifierItem ----------------------------------------
    def _item_prop(self, _bus, _sender, _path, _iface, name):
        s = self.state
        pixmaps = icon_pixmaps(s.icon, LIGHT if self.dark else DARK)
        if name == "IconPixmap":
            return GLib.Variant("a(iiay)", list(pixmaps))
        if name == "IconName" and pixmaps:
            return GLib.Variant("s", "")    # use the coloured pixmaps
        return {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", self.app_id),
            "Title": GLib.Variant("s", s.title),
            "Status": GLib.Variant("s", s.status),
            "IconName": GLib.Variant("s", s.icon),
            "IconThemePath": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", (s.icon, [], s.title, s.tooltip)),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }.get(name)

    def _item_call(self, _bus, _sender, _path, _iface, method, _params, invocation):
        if method in ("Activate", "SecondaryActivate"):
            GLib.idle_add(self._run, self.on_activate)
        invocation.return_value(None)

    # -- com.canonical.dbusmenu ----------------------------------------------
    def _menu_prop(self, _bus, _sender, _path, _iface, name):
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }.get(name)

    def _item_props(self, item_id: int) -> dict[str, GLib.Variant]:
        if item_id == 0:
            return {"children-display": GLib.Variant("s", "submenu")}
        items = self.state.items
        return items[item_id - 1].props() if 0 < item_id <= len(items) else {}

    def _layout(self) -> GLib.Variant:
        children = [GLib.Variant("(ia{sv}av)", (i, self._item_props(i), []))
                    for i in range(1, len(self.state.items) + 1)]
        return GLib.Variant("(ia{sv}av)", (0, self._item_props(0), children))

    def _menu_call(self, _bus, _sender, _path, _iface, method, params, invocation):
        args = params.unpack()
        if method == "GetLayout":
            layout = self._layout()
            invocation.return_value(GLib.Variant.new_tuple(
                GLib.Variant("u", self.revision), layout))
        elif method == "GetGroupProperties":
            ids = args[0] or range(len(self.state.items) + 1)
            invocation.return_value(GLib.Variant(
                "(a(ia{sv}))", ([(i, self._item_props(i)) for i in ids],)))
        elif method == "GetProperty":
            value = self._item_props(args[0]).get(args[1])
            if value is None:
                invocation.return_dbus_error("com.canonical.dbusmenu.Error",
                                             f"no property {args[1]}")
            else:
                invocation.return_value(GLib.Variant("(v)", (value,)))
        elif method == "Event":
            self._event(args[0], args[1])
            invocation.return_value(None)
        elif method == "EventGroup":
            for item_id, event_id, _data, _ts in args[0]:
                self._event(item_id, event_id)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _event(self, item_id: int, event_id: str) -> None:
        items = self.state.items
        if event_id == "clicked" and 0 < item_id <= len(items):
            action = items[item_id - 1].action
            if action and items[item_id - 1].enabled:
                GLib.idle_add(self._run, action)

    @staticmethod
    def _run(fn: Callable[[], None]) -> bool:
        try:
            fn()
        except Exception:
            log.exception("tray action failed")
        return False
