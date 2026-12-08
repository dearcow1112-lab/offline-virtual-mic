"""Windows tray and Tk controls for Offline Virtual Mic."""

import asyncio
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from tkinter import messagebox
import webbrowser

from PIL import Image, ImageDraw, ImageTk
import pystray
import qrcode
import sounddevice as sd

from server_win import AudioUnavailable, CableOutput, Credentials, MicServer, PORT, cable_devices, reject_links, wifi_address


DRIVER_URL = "https://vb-audio.com/Cable/"


@contextmanager
def single_instance(path):
    import msvcrt

    lock_path = path / "tray.lock"
    if lock_path.exists() or lock_path.is_symlink():
        reject_links(lock_path)
    with lock_path.open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


class Service:
    def __init__(self, credentials, events):
        self.credentials = credentials
        self.events = events
        self.mic = self.task = None

    async def start(self):
        if not cable_devices(sd):
            return ("driver", None)
        address = await asyncio.to_thread(wifi_address)
        token = await asyncio.to_thread(self.credentials.token)
        tls = await asyncio.to_thread(self.credentials.tls, address.ip)
        # Verify a usable audio format before opening the network listener.
        CableOutput(sd).close()
        mic = MicServer(address, PORT, token, lambda: CableOutput(sd))
        runner = await mic.start(tls)
        self.mic = mic
        self.task = asyncio.create_task(self.watch(mic, runner))
        return ("state", self.state())

    def state(self):
        if self.mic is None:
            return None
        return (f"https://{self.mic.host}/?token={self.mic.token.decode('ascii')}", self.mic.muted)

    async def watch(self, mic, runner):
        await mic.stop.wait()
        try:
            await runner.cleanup()
        finally:
            self.mic = self.task = None
            self.events.put(("state", None))

    async def stop(self):
        if self.mic is not None:
            self.mic.stop.set()
            await self.task
        return ("state", None)

    async def mute(self):
        if self.mic is not None:
            self.mic.set_muted(not self.mic.muted)
        return ("state", self.state())

    async def rotate(self):
        token = await asyncio.to_thread(self.credentials.rotate)
        if self.mic is not None:
            await self.mic.rotate(token)
        return ("rotated", self.state())

    async def quit(self):
        await self.stop()
        return ("quit", None)


def make_icon(color):
    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((24, 6, 40, 37), radius=8, fill=color)
    draw.arc((16, 17, 48, 46), 0, 180, fill=color, width=4)
    draw.line((32, 46, 32, 54), fill=color, width=4)
    draw.line((23, 55, 41, 55), fill=color, width=4)
    return image


class Tray:
    def __init__(self, root, credentials):
        self.root = root
        self.loop = asyncio.new_event_loop()
        self.worker = threading.Thread(target=self.run_loop)
        self.events = queue.Queue()
        self.service = Service(credentials, self.events)
        self.state = self.qr = None
        self.busy = False
        self.off = make_icon("#a0a8af")
        self.on = make_icon("#41d879")
        item = pystray.MenuItem
        self.icon = pystray.Icon("OfflineVirtualMic", self.off, "Offline Virtual Mic — OFF",
            pystray.Menu(
                item(lambda _: "Stop Phone Mic" if self.state else "Start Phone Mic",
                     self.action("toggle"), enabled=lambda _: not self.busy),
                item(lambda _: "Unmute Mic" if self.state and self.state[1] else "Mute Mic",
                     self.action("mute"), enabled=lambda _: bool(self.state) and not self.busy),
                item("Show Phone URL & QR Code", self.action("qr"),
                     enabled=lambda _: bool(self.state) and not self.busy),
                item("Rotate Secret Token", self.action("rotate"), enabled=lambda _: not self.busy),
                item("Quit (Kill All)", self.action("quit"), enabled=lambda _: not self.busy),
            ))
        self.worker.start()
        self.icon.run_detached()
        root.after(50, self.poll)

    def run_loop(self):
        asyncio.set_event_loop(self.loop)
        # Network errors can include the authentication URL.
        self.loop.set_exception_handler(lambda _loop, _context: None)
        try:
            self.loop.run_forever()
            self.loop.run_until_complete(self.loop.shutdown_default_executor())
        finally:
            self.loop.close()

    def action(self, name):
        return lambda _icon, _item: self.events.put(("action", name))

    def finished(self, future):
        try:
            result = future.result()
        except AudioUnavailable:
            result = ("error", "Windows could not open VB-Cable at 48 kHz. Check the device in Sound settings.")
        except RuntimeError as error:
            # Only show messages owned by the application.
            known = ("Connect Windows to a Wi-Fi network or phone hotspot with a private IPv4 address.",
                     "Invalid local token. Choose Rotate Secret Token.")
            result = ("error", str(error) if str(error) in known else "Offline Virtual Mic could not complete the operation.")
        except Exception:
            result = ("error", "Check Wi-Fi, VB-Cable, and whether port 8443 is available, then try again.")
        self.events.put(("result", result))

    def poll(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "action" and not self.busy:
                if value == "qr":
                    self.show_qr()
                    continue
                if value == "toggle":
                    value = "stop" if self.state else "start"
                self.busy = True
                self.icon.update_menu()
                task = asyncio.run_coroutine_threadsafe(getattr(self.service, value)(), self.loop)
                task.add_done_callback(self.finished)
            elif kind == "state":
                self.update_state(value)
            elif kind == "result":
                self.busy = False
                status, payload = value
                if status == "quit":
                    self.icon.stop()
                    self.loop.call_soon_threadsafe(self.loop.stop)
                    self.worker.join()
                    self.root.destroy()
                    return
                if status in ("state", "rotated"):
                    self.update_state(payload)
                    if status == "rotated" and payload is None:
                        messagebox.showinfo("Offline Virtual Mic", "Secret token rotated.", parent=self.root)
                elif status == "driver":
                    self.show_driver()
                elif status == "error":
                    messagebox.showerror("Offline Virtual Mic", payload, parent=self.root)
                self.icon.update_menu()
        self.root.after(50, self.poll)

    def update_state(self, state):
        self.state = state
        self.icon.icon = self.on if state else self.off
        self.icon.title = "Offline Virtual Mic — " + ("ON" if state else "OFF")
        self.icon.update_menu()
        if self.qr is not None:
            if state:
                self.render_qr()
            else:
                self.close_qr()

    def show_driver(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Set up the virtual microphone")
        dialog.resizable(False, False)
        tk.Label(dialog, text="Install VB-Cable once, then try Start Phone Mic again.\n"
                              "In your Windows apps, select CABLE Output as the microphone.",
                 justify="left", padx=20, pady=16).pack()
        tk.Button(dialog, text="Open VB-Cable download",
                  command=lambda: webbrowser.open(DRIVER_URL)).pack(pady=(0, 14))
        dialog.lift()

    def show_qr(self):
        if not self.state:
            return
        if self.qr is not None:
            self.qr.lift()
            return
        self.qr = tk.Toplevel(self.root, bg="#151a20")
        self.qr.title("Connect your phone")
        self.qr.resizable(False, False)
        self.qr.protocol("WM_DELETE_WINDOW", self.close_qr)
        self.qr_image = tk.Label(self.qr, bg="#151a20")
        self.qr_image.pack(padx=20, pady=16)
        self.qr_link = tk.StringVar()
        tk.Entry(self.qr, textvariable=self.qr_link, state="readonly", width=60,
                 readonlybackground="#28323c", fg="#ffffff").pack(padx=20, pady=(0, 8))
        tk.Button(self.qr, text="Copy link", command=self.copy_url).pack(pady=(0, 14))
        self.render_qr()

    def render_qr(self):
        url = self.state[0]
        qr = qrcode.QRCode(box_size=5, border=4)
        qr.add_data(url)
        qr.make(fit=True)
        self.qr_bitmap = ImageTk.PhotoImage(qr.make_image().get_image(), master=self.qr)
        self.qr_image.configure(image=self.qr_bitmap)
        self.qr_link.set(url)

    def copy_url(self):
        if self.state:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.state[0])

    def close_qr(self):
        self.qr.destroy()
        self.qr = None
        self.qr_link = self.qr_bitmap = None


def main():
    network_log = logging.getLogger("aiohttp")
    network_log.addHandler(logging.NullHandler())
    network_log.propagate = False
    root = tk.Tk()
    root.withdraw()
    path = Path(os.environ["LOCALAPPDATA"]) / "OfflineVirtualMic"
    try:
        credentials = Credentials(path)
        try:
            with single_instance(path):
                Tray(root, credentials)
                root.mainloop()
        except OSError:
            messagebox.showerror("Offline Virtual Mic",
                                 "The tray is already running or its local lock is unavailable.", parent=root)
    except (OSError, RuntimeError, KeyError):
        messagebox.showerror("Offline Virtual Mic", "The private local settings folder is unavailable.",
                             parent=root)


if __name__ == "__main__":
    # A non-interactive executable smoke check for the Windows build runner.
    if sys.argv[1:] == ["--build-smoke-test"]:
        assert Path(sys._MEIPASS, "index.html").is_file()
        assert Path(sys._MEIPASS, "worklet.js").is_file()
        assert sd.get_portaudio_version()[0] > 0
    else:
        main()
