import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    from clevershare_linux import gui, portal
except (ImportError, ValueError):
    gui = None


@unittest.skipUnless(gui, "requires GTK and libadwaita")
class Cancellation(unittest.TestCase):
    def test_stop_closes_pending_portal_request(self):
        sc = portal.ScreenCast.__new__(portal.ScreenCast)
        sc.GLib, sc.Gio = gui.GLib, gui.Gio
        sc.bus = Mock()
        sc._sender, sc._n, sc.timeout = "test", 0, 2
        sc.cancel_event = threading.Event()
        sc._call = lambda *_a, **_kw: sc.cancel_event.set()
        with self.assertRaisesRegex(portal.PortalError, "stopped"):
            sc._request("Start", lambda _: None)
        self.assertEqual(sc.bus.call.call_args.args[2:4], ("org.freedesktop.portal.Request", "Close"))


@unittest.skipUnless(gui and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")),
                     "requires GTK display")
class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = gui.Adw.Application()
        cls.app.register()

    def setUp(self):
        with patch.object(gui.Window, "refresh_boards"), patch.object(gui, "load_config",
                return_value={"share": "new", "address": "old-address"}):
            self.w = gui.Window(self.app)
        self.addCleanup(self.w.destroy)

    def test_pin_only_and_stop(self):
        w = self.w
        w.pin_row.set_text("TAA BBB")
        w._set_boards({"Room 1": ["192.0.2.1"]})
        self.assertFalse(w.address_row.get_visible())
        with patch.object(gui, "save_config"), patch.object(gui.threading, "Thread") as thread, \
                patch.object(gui.capture, "gst_available", return_value=True):
            w.on_share()
            args = thread.call_args.kwargs["args"][0]
            self.assertIsNone(args.board)
            self.assertEqual(args.pin, "TAABBB")
            self.assertEqual(args.capture, "portal")
            self.assertTrue(args.no_remember)
            self.assertFalse(args.workspace)
            self.assertEqual(w.button.get_label(), "Stop")
            w.stop()
            self.assertTrue(args.cancel_event.is_set())
            w._finished(0, None, 0)
            self.assertEqual(w.button.get_label(), "Share")
            self.assertIsNone(w.stats_timer)

    def test_refresh_and_touch_options(self):
        w = self.w
        w._set_boards({"Room 2": ["192.0.2.2"]})
        self.assertTrue(w.address_row.get_visible())
        w.board_row.set_selected(0)
        w._set_boards({"Room 1": ["192.0.2.1"], "Room 2": ["192.0.2.2"]})
        self.assertEqual(w.board_row.get_selected_item().get_string(), "Room 2")
        w.touch_row.set_active(False)
        self.assertFalse(w.handwriting_row.get_visible())
        self.assertFalse(w.gestures_row.get_visible())

    def test_display_protocols_do_not_send_a_board_pin(self):
        w = self.w
        cast = gui.receivers.Receiver("chromecast", "Living Room", "192.0.2.3", 8009)
        tv = gui.receivers.Receiver("miracast", "TV", "192.0.2.4", 7250)
        w.pin_row.set_text("TAA BBB")
        w._set_boards({}, [cast, tv])
        for i, receiver in enumerate((cast, tv), 2):
            w.board_row.set_selected(i)
            self.assertFalse(w.pin_row.get_visible())
            self.assertFalse(w.handwriting_row.get_visible())
            self.assertTrue(w.rate_row.get_visible())
            with patch.object(gui, "save_config"), patch.object(gui.threading, "Thread") as thread:
                w.on_share()
                args = thread.call_args.kwargs["args"][0]
                self.assertEqual(args.receiver, receiver)
                self.assertEqual(args.protocol, receiver.protocol)
                self.assertIsNone(args.pin)
                w._finished(0, None, 0)
        w.board_row.set_selected(0)
        self.assertTrue(w.pin_row.get_visible())
        self.assertFalse(w.rate_row.get_visible())

    def test_live_and_reconnect(self):
        w = self.w
        w._set_running(True)
        w.state = {"video": SimpleNamespace(frames=15, kbps=5000)}
        w.update_stats()
        self.assertEqual(w.pages.get_visible_child_name(), "live")
        self.assertFalse(w.status_spinner.get_visible())
        self.assertEqual(w.metrics[1].get_text(), "5.0 Mbit/s")
        w.state["video"] = SimpleNamespace(frames=1, kbps=3000)
        w.update_stats()
        self.assertEqual(w.metrics[0].get_text(), "—")
        w._finished(0, None, 0)
        self.assertEqual(w.pages.get_visible_child_name(), "setup")
