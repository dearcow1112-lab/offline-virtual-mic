#!/usr/bin/env python3
"""Xfce tray controls for the local phone microphone."""

import fcntl
from importlib import import_module
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
import zlib

import gi
import qrcode

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from server import CERT, FROZEN, KEY, ROOT, STATE, TOKEN, ensure_state, read_token, system_env

GdkPixbuf, Gio, GLib, Gtk, Gdk = (
    import_module(f"gi.repository.{name}") for name in ("GdkPixbuf", "Gio", "GLib", "Gtk", "Gdk")
)


def server_command(*args):
    if FROZEN:
        return [str(Path(sys.executable).with_name("server")), *args]
    return [sys.executable, str(ROOT / "server.py"), *args]

MIC_ICON = (
    "................", "......####......", ".....######.....", ".....######.....",
    ".....######.....", ".....######.....", "..#..######..#..", "..#..######..#..",
    "..#...####...#..", "..##........##..", "...##......##...", "....########....",
    ".......##.......", ".......##.......", ".....######.....", "................",
)


def mic_pixbuf(color, path):
    size = len(MIC_ICON)
    opaque = bytes.fromhex(color.removeprefix("#")) + b"\xff"
    rows = [b"".join(opaque if pixel == "#" else bytes(4) for pixel in row)
            for row in MIC_ICON]

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    # The status notifier reads a PNG. Encode the tiny icon directly so it
    # also works when external image loaders cannot launch from a sandbox.
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + row for row in rows)))
        + chunk(b"IEND", b"")
    )
    return GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(b"".join(rows)), GdkPixbuf.Colorspace.RGB, True, 8, size, size, size * 4,
    )


def qr_pixbuf(url):
    code = qrcode.QRCode(box_size=5, border=4)
    code.add_data(url)
    code.make(fit=True)
    matrix = code.get_matrix()
    scale = code.box_size
    pixels = b"".join(
        b"".join((b"\0\0\0" if dark else b"\xff\xff\xff") * scale for dark in row) * scale
        for row in matrix
    )
    size = len(matrix) * scale
    return GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(pixels), GdkPixbuf.Colorspace.RGB, False, 8, size, size, size * 3,
    )


def status_notifier_available():
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "NameHasOwner", GLib.Variant("(s)", ("org.kde.StatusNotifierWatcher",)),
            GLib.VariantType.new("(b)"), Gio.DBusCallFlags.NONE, 1000, None,
        ).unpack()[0]
    except GLib.Error:
        return False


class Tray:
    def __init__(self, icon_dir):
        self.icons = {}
        for state, color in ((False, "#a0a8af"), (True, "#41d879")):
            name = f"phone-web-mic-{'on' if state else 'off'}"
            icon = mic_pixbuf(color, Path(icon_dir) / (name + ".png"))
            self.icons[state] = (name, icon)

        self.process = None
        self.url = None
        self.stopping = False
        self.quitting = False
        self.qr_dialog = None
        self.connect_on_start = False
        self.rotation_pending = False
        self.menu = Gtk.Menu()
        self.toggle = self.item("Start Phone Mic", self.toggle_server)
        self.mute = self.item("Mute Mic", self.toggle_mute)
        self.show_url = self.item("Show Phone URL & QR Code", self.show_qr)
        self.rotate_item = self.item("Rotate Secret Token", self.rotate)
        self.item("Quit (Kill All)", self.quit)
        self.menu.show_all()
        self.indicator = None

        if status_notifier_available():
            try:
                gi.require_version("AyatanaAppIndicator3", "0.1")
                Indicator = import_module("gi.repository.AyatanaAppIndicator3")
                self.indicator = Indicator.Indicator.new(
                    "local-web-mic", self.icons[False][0], Indicator.IndicatorCategory.HARDWARE,
                )
                self.indicator.set_icon_theme_path(icon_dir)
                self.indicator.set_menu(self.menu)
                self.indicator.set_status(Indicator.IndicatorStatus.ACTIVE)
            except (ImportError, ValueError):
                pass

        self.status_icon = None
        self.window = None
        display = Gdk.Display.get_default()
        if self.indicator is None and display and "X11" in type(display).__name__:
            self.status_icon = Gtk.StatusIcon()
            self.status_icon.set_visible(True)
            self.status_icon.connect("activate", self.toggle_server)
            self.status_icon.connect("popup-menu", self.popup)
        if self.indicator is None:
            GLib.timeout_add(1000, self.show_controls_if_needed)
        self.refresh()

    def show_controls_if_needed(self):
        if self.status_icon and self.status_icon.is_embedded():
            return GLib.SOURCE_REMOVE
        self.window = Gtk.Window(title="Local Web Mic")
        self.window.set_border_width(12)
        self.window.connect("delete-event", self.quit)
        self.window_button = Gtk.MenuButton()
        self.window_button.set_popup(self.menu)
        self.window.add(self.window_button)
        self.refresh()
        self.window.show_all()
        return GLib.SOURCE_REMOVE

    def item(self, label, callback):
        item = Gtk.MenuItem(label=label)
        item.connect("activate", callback)
        self.menu.append(item)
        return item

    def popup(self, icon, button, activation_time):
        self.menu.popup(None, None, Gtk.StatusIcon.position_menu, icon, button, activation_time)

    def refresh(self):
        active = bool(self.url and not self.stopping)
        self.toggle.set_label("Stop Phone Mic" if self.process else "Start Phone Mic")
        self.toggle.set_sensitive(not self.stopping)
        self.show_url.set_sensitive(active and not self.rotation_pending)
        self.rotate_item.set_sensitive(not self.rotation_pending and (active or not self.process))
        self.mute.set_sensitive(active)
        self.mute.set_label("Unmute Mic" if active and self.is_muted() else "Mute Mic")
        name, pixbuf = self.icons[active]
        title = "Phone Mic running" if active else "Phone Mic stopped"
        if self.indicator:
            self.indicator.set_icon_full(name, title)
        elif self.status_icon:
            self.status_icon.set_from_pixbuf(pixbuf)
            self.status_icon.set_tooltip_text(title)
        if self.window:
            self.window_button.set_label(title)

    def error(self, text):
        dialog = Gtk.MessageDialog(
            message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE,
            text="Local Web Mic",
        )
        dialog.format_secondary_text(text)
        dialog.connect("response", lambda window, _response: window.destroy())
        dialog.show()

    def toggle_server(self, *_):
        if self.process:
            self.stop_server()
            return
        try:
            launcher = Gio.SubprocessLauncher.new(
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE,
            )
            launcher.set_environ([f"{name}={value}" for name, value in system_env().items()])
            process = launcher.spawnv(server_command())
        except GLib.Error as error:
            self.error(str(error))
            return
        self.process = process
        self.message = None
        output = Gio.DataInputStream.new(process.get_stdout_pipe())
        output.read_line_async(GLib.PRIORITY_DEFAULT, None, self.server_output, process)
        self.refresh()

    def server_output(self, stream, result, process):
        line, _ = stream.read_line_finish_utf8(result)
        if line is None:
            process.wait_async(None, self.server_exited)
            return
        if line.startswith("https://") and not self.stopping:
            self.url = line
            self.refresh()
            if self.connect_on_start:
                self.connect_on_start = False
                self.show_qr()
        elif line in {"TOKEN_ROTATED", "ROTATION_FAILED"}:
            self.rotation_pending = False
            if line == "TOKEN_ROTATED" and self.qr_dialog:
                self.update_qr()
            elif line == "ROTATION_FAILED":
                self.error("Could not rotate the local secret token.")
            self.refresh()
        elif not line.startswith("https://"):
            self.message = line
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self.server_output, process)

    def stop_server(self):
        if self.stopping:
            return
        self.stopping = True
        if self.qr_dialog:
            self.qr_dialog.destroy()
        self.process.send_signal(signal.SIGTERM)
        self.refresh()

    def server_exited(self, process, result):
        process.wait_finish(result)
        self.process = None
        self.url = None
        self.stopping = False
        self.rotation_pending = False
        if self.qr_dialog:
            self.qr_dialog.destroy()
        self.refresh()
        if self.quitting:
            if process.get_if_exited() and not process.get_successful():
                dialog = Gtk.MessageDialog(
                    message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE,
                    text=self.message or "The microphone server could not finish cleanup.",
                )
                dialog.run()
                dialog.destroy()
            Gtk.main_quit()
        elif not process.get_successful() and (self.message or process.get_if_exited()):
            self.error(self.message or "The server exited. Check your Wi-Fi and audio connection.")

    def is_muted(self):
        check = subprocess.run(
            ["pactl", "get-source-mute", "PhoneWebMic"],
            capture_output=True, text=True, env={**system_env(), "LC_ALL": "C"},
        )
        return check.stdout.strip() == "Mute: yes"

    def toggle_mute(self, *_):
        action = "unmute" if self.is_muted() else "mute"
        result = subprocess.run([str(ROOT / "mic_ctl.sh"), action], capture_output=True, text=True, env=system_env())
        if result.returncode:
            self.error(result.stderr.strip() or "Could not change the microphone mute setting.")
        self.refresh()

    def show_qr(self, *_):
        if self.qr_dialog:
            self.qr_dialog.present()
            return
        dialog = Gtk.Dialog(title="Connect your phone")
        dialog.set_resizable(False)
        dialog.add_button("Close", Gtk.ResponseType.CLOSE)
        content = dialog.get_content_area()
        content.set_border_width(16)
        content.set_spacing(8)
        self.qr_image = Gtk.Image()
        self.qr_url = Gtk.Entry(editable=False, width_chars=46)
        content.add(self.qr_image)
        content.add(self.qr_url)
        content.add(Gtk.Label(label="Open in Chrome. At the certificate warning, choose Advanced → Proceed.\nThen tap MIC ON and allow microphone access."))
        dialog.connect("response", lambda window, _response: window.destroy())
        dialog.connect("destroy", self.qr_closed)
        self.qr_dialog = dialog
        if self.update_qr():
            dialog.show_all()

    def update_qr(self):
        try:
            token = read_token().decode("ascii")
        except (OSError, RuntimeError, UnicodeError):
            self.qr_dialog.destroy()
            self.error("Could not read the local secret token.")
            return False
        url = f"{self.url}?token={token}"
        self.qr_image.set_from_pixbuf(qr_pixbuf(url))
        self.qr_url.set_text(url)
        return True

    def rotate(self, *_):
        if self.process:
            if self.url and not self.stopping and not self.rotation_pending:
                self.rotation_pending = True
                self.refresh()
                self.process.send_signal(signal.SIGHUP)
            return
        try:
            result = subprocess.run(
                server_command("--rotate-token"), env=system_env(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            self.error("Could not rotate the local secret token.")
            return
        if result.returncode:
            self.error("Could not rotate the local secret token. Check whether a server is running.")


    def qr_closed(self, *_):
        self.qr_dialog = None

    def quit(self, *_):
        self.quitting = True
        if self.process:
            self.stop_server()
        else:
            Gtk.main_quit()
        return GLib.SOURCE_REMOVE


def main():
    os.umask(0o077)
    if sys.argv[1:] == ["--check-desktop-libraries"]:
        return
    if not Gtk.init_check()[0]:
        sys.exit("Local Web Mic requires a running graphical desktop.")
    if os.geteuid() == 0:
        sys.exit("Run Local Web Mic as your desktop user.")
    ensure_state()
    with (STATE / ".tray.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("The Local Web Mic tray is already open.")
        if not all(path.is_file() for path in (TOKEN, CERT, KEY)):
            setup = subprocess.run(server_command("--prepare"), env=system_env(),
                                   stdout=subprocess.DEVNULL, check=False)
            if setup.returncode:
                sys.exit("Could not initialize Local Web Mic credentials.")
        with tempfile.TemporaryDirectory(prefix="phone-web-mic-icons-") as directory:
            tray = Tray(directory)
            tray.connect_on_start = os.environ.get("PHONE_WEBMIC_CONNECT_NOW") == "1"
            if tray.connect_on_start:
                tray.toggle_server()
            try:
                gi.require_version("GLibUnix", "2.0")
                add_signal = import_module("gi.repository.GLibUnix").signal_add
            except (ImportError, ValueError, AttributeError):
                add_signal = GLib.unix_signal_add
            for sig in (signal.SIGINT, signal.SIGTERM):
                add_signal(GLib.PRIORITY_DEFAULT, sig, tray.quit)
            Gtk.main()


if __name__ == "__main__":
    main()
