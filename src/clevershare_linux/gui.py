"""beamland-gui: a small GTK window around the same sharing code as the CLI."""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from . import capture, cli, discovery, pincode, prompt, receivers, tray  # noqa: E402
from .session import SessionError  # noqa: E402

log = logging.getLogger("clevershare")

APP_ID = "io.github.beamland.Beamland"
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") \
    / "clevershare" / "gui.json"
PIN_ONLY = "Use PIN only"
OTHER = "Enter address…"
MANUAL = {"Chromecast by IP": "chromecast", "Miracast by IP": "miracast"}
CAST_RATES = (2500, 5000, 8000)
GESTURE_PROFILES = (None, "xournal", "classi")
# Log messages that mark a stage of the session, and how the window shows it.
# Worth a notification while the window is hidden in the tray.
NOTIFY_PHASES = ("waiting for 'Allow'", "the board stopped showing",
                 "connection to the board lost")

PHASES = (
    ("preparing Chromecast", "Preparing Chromecast…"),
    ("waiting for Chromecast", "Waiting for playback…"),
    ("connecting via Wi-Fi Direct", "Connecting via Wi-Fi Direct…"),
    ("waiting for Miracast display", "Waiting for display approval…"),
    ("the PIN points to", "Connecting …"),
    ("connected to", "Connected"),
    ("waiting for 'Allow'", "Tap “Allow” on the board"),
    ("sharing", "Sharing"),
    ("the board stopped showing", "Stopped on the board, waiting until it asks again"),
    ("connection to the board lost", "Connection lost, reconnecting …"),
)


def load_config() -> dict:
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    try:
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(json.dumps(cfg, indent=2))
    except OSError:
        pass


class UiLogHandler(logging.Handler):
    """Sends log lines to the window (on the GTK thread)."""

    def __init__(self, window: Window) -> None:
        super().__init__(logging.INFO)
        self.window = window
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        GLib.idle_add(self.window.on_log, record.levelno, record.getMessage(),
                      self.format(record))


class Window(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title="Beamland", default_width=480,
                         default_height=680)
        self.cfg = load_config()
        self.boards: dict[str, list[str]] = {}
        self.board_names: list[str] = []
        self.receivers = {}
        self.protocol = None

        self.done: threading.Event | None = None
        self.state: dict = {}
        self.running = False
        self.stopping = False
        self.quit_after_stop = False
        self.pin_dialog: Adw.AlertDialog | None = None
        self.told_tray = False
        self.last_stats = None
        self.stats_timer = None
        self.live_since = None
        self.first_scan = True
        self._build()
        self.connect("close-request", self.on_close)
        self.refresh_boards()

    # -- layout -------------------------------------------------------------
    def _build(self) -> None:
        self.toasts = Adw.ToastOverlay()
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        details = Gtk.Button(icon_name="view-list-symbolic", tooltip_text="Session log")
        details.connect("clicked", self._show_log)
        header.pack_start(details)
        view.add_top_bar(header)
        self.toasts.set_child(view)
        self.set_content(self.toasts)

        self.pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        view.set_content(self.pages)
        page = Adw.PreferencesPage()
        self.pages.add_named(page, "setup")

        board_group = Adw.PreferencesGroup(title="Destination")
        page.add(board_group)
        self.board_row = Adw.ComboRow(title="Display", model=Gtk.StringList.new([PIN_ONLY, OTHER, *MANUAL]))
        self.board_row.add_prefix(Gtk.Image(icon_name="video-display-symbolic", css_classes=["accent"]))
        self.board_spinner = Adw.Spinner(visible=False)
        self.refresh = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER,
                                  tooltip_text="Search for nearby displays", css_classes=["flat"])
        self.refresh.connect("clicked", lambda *_: self.refresh_boards())
        self.board_row.add_suffix(self.board_spinner)
        self.board_row.add_suffix(self.refresh)
        board_group.add(self.board_row)
        self.address_row = Adw.EntryRow(title="Board name or IP address")
        self.address_row.set_text(self.cfg.get("address", ""))
        self.address_row.connect("entry-activated", lambda *_: self.on_share() if self.protocol
                                 else self.pin_row.grab_focus())
        board_group.add(self.address_row)
        self.pin_row = Adw.EntryRow(title="PIN shown on the board",
                                    input_hints=Gtk.InputHints.UPPERCASE_CHARS |
                                    Gtk.InputHints.NO_SPELLCHECK)
        self.pin_row.add_prefix(Gtk.Image(icon_name="dialog-password-symbolic",
                                          css_classes=["accent"]))
        self.pin_row.connect("entry-activated", lambda *_: self.on_share())
        self.pin_row.connect("changed", lambda *_: self.pin_row.remove_css_class("error"))
        board_group.add(self.pin_row)
        self.board_row.connect("notify::selected", lambda *_: self._board_changed())

        options = Adw.PreferencesGroup(title="Sharing options")
        page.add(options)

        def switch(title, icon, key, default, subtitle=""):
            row = Adw.SwitchRow(title=title, subtitle=subtitle, active=self.cfg.get(key, default))
            row.add_prefix(Gtk.Image(icon_name=icon))
            options.add(row)
            return row

        self.options = options
        rate = self.cfg.get("cast_rate", 5000)
        self.rate_row = Adw.ComboRow(
            title="Video bitrate", subtitle="Lower this if playback stutters",
            model=Gtk.StringList.new(["2.5 Mbit/s", "5 Mbit/s", "8 Mbit/s"]),
            selected=CAST_RATES.index(rate) if rate in CAST_RATES else 1)
        self.rate_row.add_prefix(Gtk.Image(icon_name="network-transmit-receive-symbolic"))
        options.add(self.rate_row)
        self.audio_row = switch("Computer audio", "audio-volume-high-symbolic", "audio", False)
        self.full_row = switch("Full screen on board", "view-fullscreen-symbolic", "fullscreen", True)
        self.touch_row = switch("Touch control", "input-mouse-symbolic", "touch", True,
                                "Control this computer from the board")
        self.handwriting_row = switch("Handwriting", "document-edit-symbolic", "handwriting", False,
                                      "Start strokes immediately and hold to draw a dot")
        profile = self.cfg.get("gestures")
        self.gestures_row = Adw.ComboRow(
            title="Two-finger gestures",
            model=Gtk.StringList.new(["Scroll", "Xournal++", "Classi"]),
            selected=GESTURE_PROFILES.index(profile) if profile in GESTURE_PROFILES else 0)
        self.gestures_row.add_prefix(Gtk.Image(icon_name="input-touchpad-symbolic"))
        self.gestures_row.connect("notify::selected", self._gesture_hint)
        self._gesture_hint(self.gestures_row)
        options.add(self.gestures_row)
        self.touch_row.connect("notify::active", lambda *_: self._touch_options())
        self._board_changed()
        if not capture.gst_available():
            self.audio_row.set_active(False)
            self.audio_row.set_sensitive(False)
            self.audio_row.set_subtitle("Requires GStreamer")

        self._build_live()
        footer = Gtk.Box(spacing=12, margin_start=18, margin_end=18, margin_top=12, margin_bottom=14)
        status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True,
                         valign=Gtk.Align.CENTER, spacing=2)
        self.status_title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END,
                                      css_classes=["heading"])
        self.status_detail = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END,
                                       css_classes=["caption", "dim-label"])
        status.append(self.status_title)
        status.append(self.status_detail)
        self.status_icon = Gtk.Image(icon_name="video-display-symbolic", pixel_size=24,
                                     css_classes=["accent"])
        self.status_spinner = Adw.Spinner(visible=False, width_request=24)
        self.button = Gtk.Button(label="Share", valign=Gtk.Align.CENTER, width_request=112,
                                 css_classes=["pill", "suggested-action"])
        self.button.connect("clicked", lambda *_: self.on_share())
        for widget in (self.status_icon, self.status_spinner, status, self.button):
            footer.append(widget)
        view.add_bottom_bar(footer)
        view.set_bottom_bar_style(Adw.ToolbarStyle.RAISED)
        self._status("Ready", "Select a screen or window next")
        self.log_view = Gtk.TextView(editable=False, monospace=True, cursor_visible=False,
                                     wrap_mode=Gtk.WrapMode.WORD_CHAR, left_margin=14,
                                     right_margin=14, top_margin=12, bottom_margin=12)
        self.pin_row.grab_focus()

    def _gesture_hint(self, row, *_args):
        row.set_subtitle("Drag to pan. Slide up or down at the right edge to zoom."
                         if row.get_selected() else "")

    def _show_log(self, _button):
        dialog = Adw.Dialog(title="Session log", content_width=560, content_height=420)
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy log")
        copy.connect("clicked", lambda *_: self.get_clipboard().set(
            self.log_view.get_buffer().props.text))
        header.pack_end(copy)
        view.add_top_bar(header)
        scroll = Gtk.ScrolledWindow(child=self.log_view)
        view.set_content(scroll)
        dialog.set_child(view)
        dialog.connect("closed", lambda *_: scroll.set_child(None))
        dialog.present(self)
        self.log_view.scroll_to_iter(self.log_view.get_buffer().get_end_iter(), 0, False, 0, 0)

    def _build_live(self):
        page = Adw.PreferencesPage()
        self.pages.add_named(page, "live")
        hero = Adw.PreferencesGroup()
        page.add(hero)
        hero.add(Gtk.Image(icon_name="screen-shared-symbolic", pixel_size=52,
                           css_classes=["accent"], margin_top=12, margin_bottom=12))
        self.destination = Gtk.Label(css_classes=["title-1"], wrap=True, justify=Gtk.Justification.CENTER)
        self.elapsed = Gtk.Label(css_classes=["dim-label", "numeric"], margin_top=6)
        hero.add(self.destination)
        hero.add(self.elapsed)
        stats = Adw.PreferencesGroup(title="Session")
        page.add(stats)
        self.metrics = []
        self.metric_rows = []
        for label in ("Frame rate", "Bitrate", "Board lag", "Touch control", "Computer audio"):
            row = Adw.ActionRow(title=label)
            value = Gtk.Label(label="—", css_classes=["numeric", "heading"])
            row.add_suffix(value)
            self.metrics.append(value)
            self.metric_rows.append(row)
            stats.add(row)

    def _status(self, title, detail="", *, error=False):
        self.status_title.set_text(title)
        self.status_detail.set_text(detail)
        self.status_detail.set_visible(bool(detail))
        self.status_detail.set_tooltip_text(detail or None)
        self.status_title.set_tooltip_text(title)
        live = title == "Sharing"
        busy = self.running and not live
        self.status_spinner.set_visible(busy)
        self.status_icon.set_visible(not busy)
        icon = "screen-shared-symbolic" if live else "video-display-symbolic"
        self.status_icon.set_from_icon_name("dialog-warning-symbolic" if error else icon)
        self.status_icon.set_css_classes(["error" if error else "success" if live else "accent"])
        if live:
            self.pages.set_visible_child_name("live")
        elif not self.running:
            self.pages.set_visible_child_name("setup")

    # -- lists --------------------------------------------------------------
    def _touch_options(self):
        visible = self.protocol is None and self.touch_row.get_active()
        self.handwriting_row.set_visible(visible)
        self.gestures_row.set_visible(visible)

    def _board_changed(self) -> None:
        item = self.board_row.get_selected_item()
        if not item:
            return
        label = item.get_string()
        device = self.receivers.get(label)
        self.protocol = device.protocol if device else MANUAL.get(label)
        self.address_row.set_visible(label == OTHER or label in MANUAL)
        self.address_row.set_title("Receiver IPv4 address" if self.protocol else "Board name or IP address")
        for row in (self.pin_row, self.full_row, self.touch_row):
            row.set_visible(self.protocol is None)
        self._touch_options()
        subtitle = receivers.NAMES.get(self.protocol, "Clevershare")
        self.board_row.set_use_subtitle(bool(device))
        self.board_row.set_title("Display" if device else subtitle)
        if not device:
            self.board_row.set_subtitle("")
        self.rate_row.set_visible(bool(self.protocol))
        if self.protocol == "chromecast":
            hint = "Chromecast buffers a few seconds of video. Keep both devices on the same network."
        elif self.protocol == "miracast":
            hint = ("Accept the connection on the display if prompted. "
                    "Audio requires a display that supports stereo AAC.")
        else:
            hint = ""
        self.options.set_description(hint)

    def refresh_boards(self) -> None:
        self.board_row.set_title("Searching…")
        self.refresh.set_visible(False)
        self.board_spinner.set_visible(True)

        def work() -> None:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1) as pool:
                displays = pool.submit(receivers.discover)
                try:
                    found = discovery.browse()
                except (RuntimeError, ValueError, OSError) as e:
                    log.warning("Board discovery failed: %s", e)
                    found = {}
                try:
                    network = displays.result()
                except (RuntimeError, ValueError, OSError) as e:
                    log.warning("Display discovery failed: %s", e)
                    network = []
                GLib.idle_add(self._set_boards, found, network)

        threading.Thread(target=work, daemon=True).start()

    def _set_boards(self, found: dict[str, list[str]], displays=()) -> None:
        self.board_spinner.set_visible(False)
        self.refresh.set_visible(True)
        current = self.board_row.get_selected_item().get_string()
        if (self.first_scan and not self.running and not self.pin_row.get_text()
                and current == PIN_ONLY):
            current = self.cfg.get("board") or self.cfg.get("mode")
            if not current and self.address_row.get_text():
                current = OTHER
        self.first_scan = False
        self.boards = found
        self.board_names = sorted(set(found).difference([PIN_ONLY, OTHER, *MANUAL]))
        self.receivers = {}
        for device in displays:
            label = device.label
            if label in self.receivers or label in found:
                label += f" ({device.ip or device.mac})"
            self.receivers[label] = device
        choices = self.board_names + [PIN_ONLY, OTHER, *self.receivers, *MANUAL]
        self.board_row.set_model(Gtk.StringList.new(choices))
        index = choices.index(current) if current in choices else (len(self.board_names) if current else 0)
        self.board_row.set_selected(index)
        self._board_changed()

    # -- sharing ------------------------------------------------------------
    def _set_running(self, running: bool) -> None:
        self.running = running
        for row in (self.board_row, self.address_row, self.pin_row, self.audio_row, self.touch_row,
                    self.rate_row, self.handwriting_row, self.gestures_row, self.full_row):
            row.set_sensitive(not running and (row is not self.audio_row
                                               or capture.gst_available()))
        self.button.set_sensitive(True)
        self.button.set_label("Stop" if running else "Share")
        self.button.remove_css_class("destructive-action" if not running else "suggested-action")
        self.button.add_css_class("destructive-action" if running else "suggested-action")

    def on_share(self) -> None:
        if self.running:
            self.stop()
            return
        i = self.board_row.get_selected()
        if self.board_names and i < len(self.board_names):
            board, ips = self.board_names[i], self.boards[self.board_names[i]]
        else:
            board = self.address_row.get_text().strip() if self.address_row.get_visible() else ""
            ips = None
        pin = self.pin_row.get_text().replace(" ", "").strip()
        if not self.protocol and not pin:
            self.pin_row.add_css_class("error")
            self.toast("Enter the PIN shown on the board")
            self.pin_row.grab_focus()
            return
        if self.address_row.get_visible() and not board:
            self.toast("Enter the receiver IP address" if self.protocol else "Enter a board name or IP address")
            self.address_row.grab_focus()
            return
        if not self.protocol and not board and not pincode.looks_like_pin(pin):
            self.toast("Check the PIN or choose a board")
            self.pin_row.grab_focus()
            return
        # No board: the PIN holds its address.
        a = cli.parse_args([])
        a.board = board or None
        label = self.board_row.get_selected_item().get_string()
        a.protocol = self.protocol
        if a.protocol:
            try:
                a.receiver = self.receivers.get(label) or receivers.manual(a.protocol, board)
            except RuntimeError as e:
                self.toast(str(e))
                self.address_row.grab_focus()
                return
            board = a.receiver.name
            a.bitrate = CAST_RATES[self.rate_row.get_selected()]
            self.cfg["cast_rate"] = a.bitrate
        a.pin = None if a.protocol else pin
        a.ask_pin = self.ask_pin           # the board has a new PIN after a reconnect
        if ips:
            a.board_ips = ips
        a.audio = self.audio_row.get_active()
        a.no_touch = not self.touch_row.get_active()
        a.handwriting = self.handwriting_row.get_active()
        a.gestures = GESTURE_PROFILES[self.gestures_row.get_selected()]
        a.window = not self.full_row.get_active()
        a.capture = "portal" if capture.gst_available() else "auto"
        a.no_remember = True

        self.cfg.pop("share", None)
        self.cfg.pop("board_size", None)
        self.destination.set_text(board or "Connected board")
        self.elapsed.set_text("00:00")
        for row in self.metric_rows[2:4]:
            row.set_visible(not self.protocol)
        for metric in self.metrics:
            metric.set_text("—")
        self.cfg.update(board=board if ips else None, address=self.address_row.get_text(),
                        mode=label if not ips else PIN_ONLY,
                        audio=a.audio, touch=not a.no_touch,
                        handwriting=a.handwriting, gestures=a.gestures,
                        fullscreen=not a.window)
        save_config(self.cfg)

        self.done, self.state = threading.Event(), {}
        a.cancel_event = self.done
        self.stopping = False
        self.last_stats = self.live_since = None
        self._set_running(True)
        self._status("Connecting…")
        self.stats_timer = GLib.timeout_add_seconds(1, self.update_stats)
        threading.Thread(target=self._worker, args=(a, self.done, self.state),
                         daemon=True).start()

    def _worker(self, a, done: threading.Event, state: dict) -> None:
        rc, err, code = 1, None, 0
        try:
            rc = cli.run(a, done, state)
        except SessionError as e:
            err, code = str(e), e.code
        except prompt.Cancelled:
            pass
        except Exception as e:      # shown in the window, also logged in Details
            err = str(e) or type(e).__name__
            log.debug("sharing failed", exc_info=True)
        GLib.idle_add(self._finished, rc, err, code)

    def stop(self) -> None:
        if not self.done or self.stopping:
            return
        self.stopping = True
        self.button.set_sensitive(False)
        self._status("Stopping…")
        self.done.set()
        if self.pin_dialog:
            self.pin_dialog.close()
        session = self.state.get("session")
        if session:
            session.cancel()        # e.g. still waiting for "Allow"

    def ask_pin(self, board: str, error: str | None = None) -> str:
        """For the worker thread: ask for the PIN now shown on the board."""
        answered = threading.Event()
        answer = {"pin": ""}

        def show() -> bool:
            body = f"Enter the PIN now shown on {board}."
            dialog = Adw.AlertDialog(heading="New PIN",
                                     body=f"{error}\n\n{body}" if error else body)
            entry = Gtk.Entry(activates_default=True)
            dialog.set_extra_child(entry)
            dialog.add_response("cancel", "Stop")
            dialog.add_response("ok", "Connect")
            dialog.set_default_response("ok")
            dialog.set_close_response("cancel")
            dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)

            def on_response(_d, response: str) -> None:
                answer["pin"] = entry.get_text() if response == "ok" else ""
                self.pin_dialog = None
                answered.set()
            dialog.connect("response", on_response)
            self.pin_dialog = dialog
            if not self.is_visible():
                self.get_application().notify("New PIN needed", f"Enter the PIN shown on {board}.")
            self.present()
            dialog.present(self)
            return False

        GLib.idle_add(show)
        answered.wait()
        pin = answer["pin"].replace(" ", "").strip()
        if not pin:
            raise prompt.Cancelled()
        GLib.idle_add(self.pin_row.set_text, pin)
        return pin

    def _finished(self, rc: int, err: str | None, code: int) -> None:
        stopped_by_user = self.stopping
        if self.stats_timer:
            GLib.source_remove(self.stats_timer)
            self.stats_timer = None
        self._set_running(False)
        self.done = None
        if err and not stopped_by_user:
            if not self.is_visible():
                self.get_application().notify("Sharing ended", err)
            self._status("Sharing ended", err, error=True)
            self.toast(err)
            if code == -100:
                self.pin_row.set_text("")
                self.pin_row.grab_focus()
        else:
            self._status("Ready", "Select a screen or window next")
        if self.quit_after_stop:
            self.get_application().quit()

    def update_stats(self) -> bool:
        if not self.running:
            return False
        video = self.state.get("video")
        if not video or self.stopping:
            self.last_stats = None
            return True
        now = time.monotonic()
        fps = "—"
        if self.last_stats and self.last_stats[0] is video:
            _, t, frames = self.last_stats
            fps = f"{(video.frames - frames) / max(now - t, 0.001):.0f} fps"
        self.last_stats = (video, now, video.frames)
        if not video.frames:
            return True
        if self.live_since is None:
            self.live_since = now
        minutes, seconds = divmod(int(now - self.live_since), 60)
        self.elapsed.set_text(f"{minutes:02}:{seconds:02}")
        link = self.state.get("link")
        lag = link.lag() if link and not link.disabled else None
        delay = f"{lag * 1000:.0f} ms" if lag is not None else "—"
        touch = self.state.get("touch")
        values = (fps, f"{video.kbps / 1000:.1f} Mbit/s", delay,
                  f"{touch.events} events" if touch else "Off",
                  "On" if self.state.get("sound") else "Off")
        for label, value in zip(self.metrics, values):
            label.set_text(value)
        session = self.state.get("session")
        if session and not self.cfg.get("board") and self.cfg.get("mode") == PIN_ONLY:
            self.destination.set_text(session.ip)
        self._status("Sharing", " · ".join(v for v in values[:3] if v != "—"))
        return True

    # -- messages -----------------------------------------------------------
    def on_log(self, level: int, message: str, line: str) -> None:
        buf = self.log_view.get_buffer()
        buf.insert(buf.get_end_iter(), line + "\n")
        if buf.get_line_count() > 2000:
            buf.delete(buf.get_start_iter(), buf.get_iter_at_line(200)[1])
        if level >= logging.WARNING:
            self.toast(message)
        if self.running and not self.stopping:
            if message.startswith("choose what to share in the picker: "):
                self._status("Choose what to share", "Use the desktop picker")
            for start, title in PHASES:
                if message.startswith(start):
                    self._status(title)
                    if not self.is_visible() and start in NOTIFY_PHASES:
                        self.get_application().notify(title)
                    break

    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=5))

    def on_close(self, *_args) -> bool:
        app = self.get_application()
        if app.tray_ready() and (self.running or app.tray_mode):
            # Keep sharing (or waiting) in the tray.
            self.set_visible(False)
            if self.running and not self.told_tray:
                self.told_tray = True
                app.notify("Still sharing", "Stop it from the Beamland tray icon.")
            return True
        if self.running:
            self.quit_after_stop = True
            self.stop()
            return True             # close when the session has ended
        app.quit()                  # held for the tray: quit explicitly
        return False

    def quit(self) -> None:
        if self.running:
            self.quit_after_stop = True
            self.stop()
        else:
            self.get_application().quit()

    def toggle_visible(self) -> None:
        # Not is_active(): a click in the tray takes the focus from the window.
        if self.is_visible():
            self.set_visible(False)
        else:
            self.present()

    def share_from_tray(self) -> None:
        if not self.protocol and not self.pin_row.get_text().strip():
            self.present()
            self.pin_row.add_css_class("error")
            self.toast("Enter the PIN shown on the board")
            self.pin_row.grab_focus()
            return
        self.on_share()

    def tray_state(self) -> tray.TrayState:
        title = self.status_title.get_text()
        detail = self.status_detail.get_text()
        icon, status = "beamland-symbolic", "Active"
        if self.running and not self.stopping:
            if title == "Sharing":
                icon = "beamland-sharing-symbolic"
            elif title.startswith("Connection lost") or self.pin_dialog:
                icon, status = "beamland-warning-symbolic", "NeedsAttention"
            elif "Allow" in title:
                status = "NeedsAttention"
        shown = self.is_visible()
        items = [
            tray.MenuItem(title + (f" ({detail})" if detail and self.running else "")),
            tray.MenuItem(separator=True),
            tray.MenuItem("Hide window", lambda: self.set_visible(False)) if shown
            else tray.MenuItem("Show window", self.present),
            tray.MenuItem("Stop sharing", self.stop, enabled=not self.stopping)
            if self.running else tray.MenuItem("Share", self.share_from_tray),
            tray.MenuItem(separator=True),
            tray.MenuItem("Quit", self.quit),
        ]
        return tray.TrayState(icon=icon, status=status, title="Beamland",
                              tooltip=f"{title}\n{detail}" if detail else title, items=items)


class App(Adw.Application):
    def __init__(self, tray_mode: bool = False) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.window: Window | None = None
        self.tray: tray.Tray | None = None
        self.tray_mode = tray_mode          # --tray: start hidden, closing only hides
        self._started = False

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        # The app icon, also when run from the checkout (not installed).
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(
            str(tray.ICON_DIR))
        Gtk.Window.set_default_icon_name(APP_ID)
        try:
            self.tray = tray.Tray(APP_ID, self.toggle_window)
        except GLib.Error as e:
            log.info("no tray icon: %s", e.message)
        if self.tray:
            self.hold()                     # the window may be hidden: stay running
            # The icon follows the system's dark/light setting (white on dark).
            style = Adw.StyleManager.get_default()
            self.tray.set_dark(style.get_dark())
            style.connect("notify::dark", lambda sm, _p: self.tray.set_dark(sm.get_dark()))
            GLib.timeout_add(500, self._sync_tray)

    def do_shutdown(self) -> None:
        if self.tray:
            self.tray.close()
        Adw.Application.do_shutdown(self)

    def do_activate(self) -> None:
        first = self.window is None
        if first:
            self.window = Window(self)
            handler = UiLogHandler(self.window)
            logging.getLogger().addHandler(handler)
        if first and self.tray_mode and self.tray:
            return                          # start in the tray only
        self.window.present()

    def tray_ready(self) -> bool:
        return bool(self.tray and self.tray.available)

    def toggle_window(self) -> None:
        if self.window:
            self.window.toggle_visible()

    def notify(self, title: str, body: str = "") -> None:
        n = Gio.Notification.new(title)
        if body:
            n.set_body(body)
        self.send_notification("beamland", n)

    def _sync_tray(self) -> bool:
        if self.tray and self.window:
            self.tray.set(self.window.tray_state())
            if not self.tray_ready() and not self.window.is_visible():
                self.window.present()       # tray host gone: don't leave it hidden
        return True


def main() -> int:
    logging.basicConfig(level=logging.DEBUG if "-v" in sys.argv else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    tray_mode = "--tray" in sys.argv
    return App(tray_mode).run([a for a in sys.argv if a not in ("-v", "--tray")])


if __name__ == "__main__":
    sys.exit(main())
