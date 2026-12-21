import os
import unittest
from unittest.mock import Mock, patch

from clevershare_linux import cli, desktop, portal, remote
from clevershare_linux.hyprland import Monitor
from clevershare_linux.uinput import BTN_LEFT

try:
    from gi.repository import Gio, GLib
except ImportError:
    Gio = GLib = None


def session():
    sc = portal.ScreenCast.__new__(portal.ScreenCast)
    sc.session = "/test"
    sc.stream = portal.Stream(42, -1, 1, (100, 200), (800, 600))
    sc.Gio, sc.GLib = Gio, GLib
    sc.bus = Mock()
    sc.requested = sc.granted = portal.POINTER
    sc.remember = True
    sc.hint = None
    sc._n = 0
    return sc


class Picker(unittest.TestCase):
    @patch.object(cli.capture, "gst_available", return_value=True)
    @patch.object(cli, "portal_source")
    def test_default_skips_application_picker(self, source, gst):
        with patch.object(cli, "choose_share", side_effect=AssertionError):
            cli.make_source(cli.parse_args([]), [])
        source.assert_called_once()

    @patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "KDE"}, clear=True)
    @patch.object(desktop.hyprland, "monitors", side_effect=AssertionError)
    def test_installed_hyprctl_is_not_a_running_session(self, monitors):
        self.assertEqual(desktop.monitors(), [])

    @patch.dict(os.environ, {"SWAYSOCK": "/test"}, clear=True)
    @patch.object(desktop.subprocess, "run")
    def test_sway_layout(self, run):
        run.return_value.stdout = """[{"active":true,"rect":{"x":-540,"y":0},
          "name":"DP-1","current_mode":{"width":1920,"height":1080},
          "scale":2,"transform":"90","focused":true},{"active":false}]"""
        self.assertEqual(desktop.monitors()[0].rect, (-540, 0, 540, 960))

    def share(self, flags, monitors):
        sc = session()
        sc.requested = sc.granted = 0
        sc._property = Mock(return_value=3)
        sc.open = Mock(return_value=sc.stream)
        with patch.object(cli, "ScreenCast", return_value=sc), \
                patch.object(cli.desktop, "monitors", return_value=monitors), \
                patch.object(cli.os, "access", return_value=True), \
                patch.object(cli.GstEncoder, "portal", return_value=Mock(width=800, height=600)):
            return cli.portal_source(cli.parse_args(flags), []), sc

    def test_native_layout_keeps_uinput(self):
        monitor = Monitor("DP-1", 100, 200, 800, 600, 1, 0, True)
        share, sc = self.share([], [monitor])
        self.assertIsNone(share.remote)
        self.assertEqual(share.rect, monitor.rect)
        sc._property.assert_not_called()

    def test_remote_denial_does_not_fall_back_to_uinput(self):
        monitor = Monitor("DP-1", 100, 200, 800, 600, 1, 0, True)
        share, sc = self.share(["--input-backend", "portal"], [monitor])
        self.assertIsNone(share.rect)
        self.assertIsNone(remote.create_pointer(share.remote, "portal"))

    def test_mirror_only_never_requests_input(self):
        for flag in ("--no-touch", "--log-touch"):
            share, sc = self.share([flag], [])
            sc._property.assert_not_called()
            self.assertIsNone(share.remote)

    def test_keyboard_only_for_gestures(self):
        for flags, devices in (([], 2), (["--xournal-gestures"], 3)):
            share, sc = self.share(flags, [])
            self.assertIs(share.remote, sc)
            self.assertEqual(sc.requested, devices)
            self.assertFalse(sc.remember)


@unittest.skipUnless(Gio, "requires PyGObject")
class PortalMessages(unittest.TestCase):
    def test_combined_session(self):
        sc = session()
        sc._property = Mock(return_value=3)
        sc.request_input(True)
        calls = []

        def request(method, build, interface=portal.IFACE):
            calls.append((interface, method, build("token").unpack()))
            return {"session_handle": "/test", "devices": 2,
                    "streams": [(42, {"size": (800, 600), "mapping_id": "test"})]}

        sc._request = request
        sc._call = Mock(return_value=(GLib.Variant("(h)", (0,)), Mock()))
        self.assertEqual(sc.open().mapping_id, "test")
        self.assertEqual([(i, m) for i, m, args in calls], [
            (portal.REMOTE, "CreateSession"), (portal.REMOTE, "SelectDevices"),
            (portal.IFACE, "SelectSources"), (portal.REMOTE, "Start")])
        self.assertEqual(calls[1][2][1]["types"], 3)
        self.assertNotIn("persist_mode", calls[2][2][1])
        self.assertEqual(sc.granted, portal.POINTER)

    def test_missing_logical_size_disables_dbus_input(self):
        sc = session()
        sc.stream.size = None
        with self.assertLogs(remote.log, "WARNING"):
            self.assertIsNone(remote.create_pointer(sc, "dbus"))

    def test_order_and_stream_coordinates(self):
        sc = session()
        sc.granted |= portal.KEYBOARD
        pointer = remote.create_pointer(sc, "dbus")
        pointer.move(-10, 65535)
        pointer.zoom(1)
        pointer.button(BTN_LEFT, True)
        pointer.close()
        msgs = [c.args[0] for c in sc.bus.send_message.call_args_list]
        self.assertEqual([m.get_member() for m in msgs], [
            "NotifyPointerMotionAbsolute", "NotifyKeyboardKeycode", "NotifyPointerAxisDiscrete",
            "NotifyKeyboardKeycode", "NotifyPointerButton", "NotifyPointerButton"])
        self.assertEqual(msgs[0].get_body().unpack(), ("/test", {}, 42, 0, 599))
        self.assertEqual(msgs[2].get_body().unpack()[2:], (0, -1))
        self.assertEqual(msgs[-1].get_body().unpack()[-1], 0)


class EIS(unittest.TestCase):
    @patch("clevershare_linux.eis.Sender")
    def test_no_dbus_after_eis_connection(self, sender):
        sc = session()
        sc.stream.mapping_id = "board"
        sc._property = Mock(return_value=2)
        sender.return_value.ready = False
        with self.assertLogs(remote.log, "WARNING"):
            self.assertIsNone(remote.create_pointer(sc, "auto"))
        sender.return_value.close.assert_called_once()

    def test_mapping_id_selects_correct_region(self):
        from clevershare_linux.eis import ABSOLUTE, Sender
        sender = Sender.__new__(Sender)
        sender.lib = lib = Mock()
        sender.mapping = b"board"
        sender.devices = {}
        sender.caps = [ABSOLUTE]
        sender.sequence = 0
        lib.ei_device_get_region.side_effect = [1, 2]
        lib.ei_region_get_mapping_id.side_effect = [b"laptop", b"board"]
        lib.ei_region_get_x.return_value = 1920
        sender._resume(5)
        self.assertEqual(sender.rect[0], 1920)
        lib.ei_region_get_x.assert_called_once_with(2)
