import unittest
from unittest.mock import Mock, patch

from clevershare_linux.capture import GstEncoder
from clevershare_linux.injector import TouchInjector
from clevershare_linux.protocol import Message, Touch
from clevershare_linux.uinput import BTN_LEFT
from clevershare_linux.video import VideoStreamer


class FramePacing(unittest.TestCase):
    def test_fractional_rates_and_idle(self):
        # Exercise the pacing logic without requiring a GStreamer installation.
        encoder = GstEncoder.__new__(GstEncoder)
        encoder.fps = 30
        for hz in (30, 60, 75):
            for target in (18, 26, 27, 30):
                with self.subTest(hz=hz, target=target):
                    encoder.set_max_fps(target)
                    count = sum(encoder._due(i * 10**9 // hz) for i in range(hz * 10))
                    self.assertEqual(count, target * 10)
                    self.assertTrue(encoder._due(20 * 10**9))
                    self.assertFalse(encoder._due(20 * 10**9 + 1))
                    self.assertTrue(encoder._due(0))


class Congestion(unittest.TestCase):
    def setUp(self):
        self.video = VideoStreamer("localhost", 1, Mock(can_control=True), kbps=5000)
        self.video.backlog = Mock(return_value=100000)

    def test_raw_frame_can_resume_immediately(self):
        self.assertTrue(self.video._skip_frame())
        self.video.backlog.return_value = 0
        self.assertFalse(self.video._skip_frame())
        self.video.source.set_bitrate.assert_not_called()

    def test_external_encoder_needs_keyframe(self):
        self.video.source.can_control = False
        self.assertTrue(self.video._skip_frame(True))
        self.video.backlog.return_value = 0
        self.assertTrue(self.video._skip_frame(False))
        self.assertFalse(self.video._skip_frame(True))

    @patch("clevershare_linux.video.time.monotonic")
    def test_tcp_stall_does_not_disable_receiver_feedback(self, clock):
        self.video.link = Mock(disabled=None)
        self.video.link.lag.return_value = 0
        clock.return_value = 10
        self.assertTrue(self.video._skip_frame())
        self.video.backlog.return_value = 0
        self.video.link.lag.return_value = 0.3
        clock.return_value = 11.2
        self.assertTrue(self.video._skip_frame())
        self.assertIsNone(self.video.link.disabled)
        clock.return_value = 12.3
        self.assertFalse(self.video._skip_frame())
        self.video.link.lag.return_value = 0
        self.assertFalse(self.video._skip_frame())
        self.video.link.lag.return_value = 0.3
        self.assertTrue(self.video._skip_frame())

    @patch("clevershare_linux.video.time.monotonic")
    def test_persistent_lag_and_recovery(self, clock):
        self.video.backlog.return_value = 0
        self.video.link = Mock()
        self.video.link.lag.return_value = 0.21
        clock.return_value = 10
        self.assertTrue(self.video._skip_frame())
        clock.return_value = 10.15
        self.assertTrue(self.video._skip_frame())
        self.assertEqual(self.video.kbps, 3500)
        self.video.link.lag.return_value = 0
        clock.return_value = 16
        self.assertFalse(self.video._skip_frame())
        self.assertGreater(self.video.kbps, 3500)


class Gestures(unittest.TestCase):
    def setUp(self):
        self.pointer = Mock()
        self.inject = TouchInjector(self.pointer, lambda x, y: (int(x), int(y)))
        self.addCleanup(self.inject.stop)

    @patch("clevershare_linux.injector.threading.Timer")
    def test_scroll_cancels_press(self, timer):
        self.inject(Message(3, Touch.LEFT_DOWN))
        self.inject(Message(3, Touch.WHEEL, {"y": 2}))
        timer.return_value.cancel.assert_called_once()
        self.pointer.button.assert_not_called()
        self.pointer.scroll.assert_called_once_with(-6, 0)

    @patch("clevershare_linux.injector.threading.Timer")
    def test_drag_does_not_wait_for_timer(self, timer):
        self.inject(Message(3, Touch.LEFT_DOWN))
        self.inject(Message(3, Touch.MOVE, {"x": 20}))
        self.pointer.button.assert_called_once_with(BTN_LEFT, True)
        self.inject(Message(3, Touch.LEFT_UP))
        self.pointer.button.assert_called_with(BTN_LEFT, False)

    @patch("clevershare_linux.injector.threading.Timer")
    def test_handwriting_starts_immediately_and_lifts_between_strokes(self, timer):
        from unittest.mock import call
        self.inject.handwriting = True
        self.inject(Message(3, Touch.LEFT_DOWN, {"x": 10}))
        self.pointer.button.assert_called_with(BTN_LEFT, True)
        timer.assert_not_called()
        self.pointer.reset_mock()
        self.inject(Message(3, Touch.LEFT_DOWN, {"x": 20}))
        self.assertEqual(self.pointer.method_calls, [
            call.button(BTN_LEFT, False), call.move(20, 0), call.button(BTN_LEFT, True)])
        self.inject(Message(3, Touch.WHEEL, {"y": 2}))
        self.pointer.button.assert_called_with(BTN_LEFT, False)

    def test_long_press_is_a_dot_only_in_handwriting_mode(self):
        from clevershare_linux.uinput import BTN_RIGHT
        press = Message(3, Touch.RIGHT_CLICK, {"x": 34, "y": 25})
        self.inject(press)
        self.pointer.click.assert_called_once_with(BTN_RIGHT)
        self.inject.handwriting = True
        self.inject(press)
        self.pointer.move.assert_called_with(34, 25)
        self.pointer.click.assert_called_with(BTN_LEFT)


class PointerCapabilities(unittest.TestCase):
    @patch("clevershare_linux.uinput.os.open", return_value=42)
    @patch("clevershare_linux.uinput.fcntl.ioctl")
    def test_avoid_two_button_emulation_delay(self, ioctl, _open):
        from clevershare_linux.uinput import BTN_MIDDLE, UI_SET_KEYBIT, VirtualPointer

        pointer = VirtualPointer()
        ioctl.assert_any_call(pointer.fd, UI_SET_KEYBIT, BTN_MIDDLE)


class XournalGestures(unittest.TestCase):
    def setUp(self):
        self.p = Mock()
        self.inject = TouchInjector(self.p, lambda x, y: (round(x), round(y)),
                                    handwriting=True, gestures="xournal")

    def send(self, command, x=0, y=0):
        self.inject(Message(3, command, {"x": x, "y": y}))

    def test_pen_preserves_contact_even_in_zoom_zone(self):
        from unittest.mock import call
        self.send(Touch.LEFT_DOWN, 60000, 50)
        self.send(Touch.MOVE, 60100, 80)
        self.send(Touch.LEFT_UP, 60200, 110)
        self.p.assert_has_calls([
            call.move(60000, 50), call.button(BTN_LEFT, True),
            call.move(60100, 80), call.move(60200, 110), call.release_all()])
        self.p.zoom.assert_not_called()

    def test_pan_uses_horizontal_accumulation_and_vertical_deltas(self):
        from clevershare_linux.uinput import BTN_MIDDLE
        self.send(Touch.LEFT_DOWN, 10000, 20000)
        self.send(Touch.WHEEL, 120, 40)
        self.send(Touch.WHEEL, 300, 60)
        self.p.move.assert_called_with(10300, 20100)
        self.send(Touch.WHEEL, -20, -40)
        self.p.move.assert_called_with(10280, 20060)
        self.p.button.assert_called_once_with(BTN_MIDDLE, True)
        self.inject.idle()
        self.p.button.assert_called_with(BTN_MIDDLE, False)
        self.send(Touch.LEFT_UP)
        self.p.zoom.assert_not_called()

    def test_zoom_no_ink_or_pointer_jump_from_trailing_move(self):
        from unittest.mock import call
        self.send(Touch.LEFT_DOWN, 58000, 32000)
        self.send(Touch.WHEEL, 0, -600)
        self.send(Touch.WHEEL, 0, -400)
        self.send(Touch.WHEEL, 20, 2000)
        self.send(Touch.MOVE, 31000, 24000)
        self.send(Touch.LEFT_UP)
        self.assertEqual(self.p.zoom.call_args_list, [call(1), call(-2)])
        self.p.move.assert_called_with(32768, 32768)
        self.p.button.assert_not_called()

    def test_zoom_releases_modifier_on_error(self):
        from clevershare_linux.uinput import EV_KEY, KEY_LEFTCTRL, VirtualPointer
        p = VirtualPointer.__new__(VirtualPointer)
        p._emit = Mock()
        p.scroll = Mock(side_effect=OSError)
        with self.assertRaises(OSError):
            p.zoom(1)
        p._emit.assert_called_with([(EV_KEY, KEY_LEFTCTRL, 0)])


class ClassiGestures(unittest.TestCase):
    def test_pan_and_zoom_without_mouse_buttons(self):
        from unittest.mock import call
        p = Mock()
        inject = TouchInjector(p, lambda x, y: (round(x), round(y)), gestures="classi")
        inject(Message(3, Touch.LEFT_DOWN, {"x": 32768, "y": 32768}))
        inject(Message(3, Touch.WHEEL, {"x": 300, "y": 270}))
        inject(Message(3, Touch.WHEEL, {"x": 450, "y": -270}))
        inject(Message(3, Touch.LEFT_UP))
        self.assertEqual(p.scroll.call_args_list, [call(10, -20), call(-10, -10)])
        inject(Message(3, Touch.LEFT_DOWN, {"x": 59000, "y": 32768}))
        inject(Message(3, Touch.WHEEL, {"y": -3000}))
        inject(Message(3, Touch.LEFT_UP))
        p.zoom.assert_called_once_with(1)
        p.button.assert_not_called()

    def test_cli_profiles(self):
        from clevershare_linux.cli import parse_args
        self.assertIsNone(parse_args([]).gestures)
        for profile in ("xournal", "classi"):
            self.assertEqual(parse_args([f"--{profile}-gestures"]).gestures, profile)
