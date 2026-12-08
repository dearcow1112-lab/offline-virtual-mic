"""Local HTTPS and PCM service for Offline Virtual Mic."""

import asyncio
import base64
from collections import deque
import cryptography.x509 as x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time

from aiohttp import WSMsgType, web


PEER_IP = web.RequestKey("peer_ip", ipaddress.IPv4Address)
AUTH_TIME = web.RequestKey("auth_time", float)
ROOT = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1] / "linux"
PORT = 8443
FRAME_BYTES = 1920  # 960 mono samples at 48 kHz
PRIVATE_NETWORKS = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
)))
TOKEN_PATTERN = r"[A-Za-z0-9_\-]{42}[AEIMQUYcgkosw048]"
IDLE_SECONDS = 30 * 60
AUTH_WINDOW = 5 * 60
BAN_SECONDS = 10 * 60
SIGN_IN = f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Phone Mic sign-in</title>
<style>
body {{color-scheme:dark;background:#12161b;color:#f3f6fa;font:20px system-ui;
max-width:24rem;margin:12vh auto;padding:0 1.25rem}}
input,button {{font:inherit;padding:.65rem;margin:.5rem .25rem .5rem 0}}
</style>
<h1>Phone Mic</h1>
<form method="get" action="/">
<label for="token">Paste the secret token from the desktop tray URL</label><br>
<input id="token" name="token" type="password" autocapitalize="none" spellcheck="false"
pattern="{TOKEN_PATTERN}" maxlength="43" required autocomplete="off">
<button>Connect</button>
</form></html>"""


class FailedAttempts:
    def __init__(self):
        self.attempts = {}
        self.bans = {}
        self.prune_after = 0

    def check(self, ip, now):
        if now >= self.prune_after:
            self.attempts = {
                peer: times for peer, times in self.attempts.items()
                if now - times[-1] < AUTH_WINDOW
            }
            self.bans = {peer: expiry for peer, expiry in self.bans.items() if expiry > now}
            self.prune_after = now + 60
        expiry = self.bans.get(ip, 0)
        if expiry > now:
            raise web.HTTPTooManyRequests(
                text="Too many failed credentials.",
                headers={"Retry-After": str(math.ceil(expiry - now))},
            )

    def fail(self, ip, now):
        times = self.attempts.setdefault(ip, deque())
        while times and now - times[0] >= AUTH_WINDOW:
            times.popleft()
        times.append(now)
        if len(times) >= 3:
            del self.attempts[ip]
            self.bans[ip] = now + BAN_SECONDS
            self.check(ip, now)


class MicServer:
    def __init__(self, address, port, token, audio_factory, idle_seconds=IDLE_SECONDS):
        if not is_private(address.ip):
            raise ValueError("A private Wi-Fi IPv4 address is required.")
        self.address = address.ip
        self.port = port
        self.audio_factory = audio_factory
        self.host = f"{address.ip}:{port}"
        self.network = address.network
        self.token = token
        self.token_generation = 0
        self.failures = FailedAttempts()
        self.websocket = None
        self.player = None
        self.idle_seconds = idle_seconds
        self.idle_timer = None
        self.stop = asyncio.Event()
        self.muted = False
        self.index_html = (ROOT / "index.html").read_text(encoding="utf-8")

        self.worklet_js = (ROOT / "worklet.js").read_text(encoding="utf-8")
        script = self.index_html.split("<script>", 1)[1].split("</script>", 1)[0]
        self.script_hash = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()

        @web.middleware
        async def local_only(request, handler):
            peer = request.transport.get_extra_info("peername") if request.transport else None
            ip = ipaddress.IPv4Address(peer[0]) if peer else None
            if not ip or ip not in self.network or not is_private(ip):
                raise web.HTTPForbidden()
            now = time.monotonic()
            self.failures.check(ip, now)
            if request.headers.getall("Host", []) != [self.host]:
                raise web.HTTPForbidden()
            request[PEER_IP] = ip
            request[AUTH_TIME] = now
            return await handler(request)

        self.app = web.Application(middlewares=[local_only], client_max_size=4096)
        self.app.router.add_get("/", self.index, allow_head=False)
        self.app.router.add_get("/worklet.js", self.worklet, allow_head=False)
        self.app.router.add_get("/ws", self.stream, allow_head=False)
        self.app.on_response_prepare.append(self.headers)
        self.app.on_shutdown.append(self.shutdown)

    async def headers(self, request, response):
        response.headers.update({
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                f"default-src 'self'; script-src 'self' 'sha256-{self.script_hash}'; "
                f"worker-src 'self'; connect-src 'self' wss://{self.host}; img-src 'self' data:; "
                "frame-ancestors 'none'; style-src 'self' 'unsafe-inline'; "
                "form-action 'self'; base-uri 'none'; object-src 'none'"
            ),
            "Permissions-Policy": "microphone=(self), camera=(), screen-wake-lock=(self)",
        })

    async def worklet(self, request):
        # Public executable code contains no credentials or microphone data.
        return web.Response(text=self.worklet_js, content_type="application/javascript")

    def authenticated(self, request):
        tokens = request.query.getall("token", [])
        if len(tokens) == 1 and hmac.compare_digest(tokens[0].encode("utf-8"), self.token):
            return True
        self.failures.fail(request[PEER_IP], request[AUTH_TIME])
        return False

    async def index(self, request):
        if "token" not in request.query:
            return web.Response(text=SIGN_IN, content_type="text/html")
        if self.authenticated(request):
            return web.Response(text=self.index_html, content_type="text/html")
        return web.Response(text=SIGN_IN.replace(
            "<form", "<p>Invalid or expired link. Open the QR code from the tray.</p><form", 1,
        ), status=401, content_type="text/html")


    def arm_idle(self):
        if self.idle_timer:
            self.idle_timer.cancel()
        if not self.stop.is_set():
            self.idle_timer = asyncio.get_running_loop().call_later(
                self.idle_seconds, self.stop.set,
            )

    def close_audio(self):
        if self.player is not None:
            player, self.player = self.player, None
            player.close()

    def set_muted(self, muted):
        self.muted = muted
        if self.player is not None:
            self.player.mute(muted)

    async def rotate(self, token):
        self.token = token
        self.token_generation += 1
        self.close_audio()
        if self.websocket is not None and self.websocket.prepared:
            await self.websocket.close(code=4001, message=b"Secret token rotated", drain=False)

    async def shutdown(self, app):
        if self.idle_timer:
            self.idle_timer.cancel()
        self.close_audio()
        if self.websocket is not None and self.websocket.prepared:
            await self.websocket.close(code=1001, drain=False)

    async def stream(self, request):
        if request.headers.getall("Origin", []) != [f"https://{self.host}"]:
            raise web.HTTPForbidden()
        if not self.authenticated(request):
            raise web.HTTPUnauthorized()
        if self.stop.is_set():
            raise web.HTTPServiceUnavailable()
        if self.websocket is not None:
            raise web.HTTPConflict(text="A phone is already connected.")

        ws = web.WebSocketResponse(max_msg_size=65536, compress=False, autoping=False, timeout=0.5)
        generation = self.token_generation
        self.websocket = ws
        if self.idle_timer:
            self.idle_timer.cancel()
        try:
            await ws.prepare(request)
            if self.stop.is_set() or generation != self.token_generation or ws.closed:
                return ws
            self.player = self.audio_factory()
            self.player.mute(self.muted)
            while not ws.closed and not self.stop.is_set():
                message = await ws.receive(timeout=2)
                if self.stop.is_set() or generation != self.token_generation:
                    break
                if message.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
                if message.type != WSMsgType.BINARY or len(message.data) != FRAME_BYTES:
                    self.close_audio()
                    await ws.close(code=1003, message=b"Expected 20 ms of PCM", drain=False)
                    break
                self.player.feed(message.data)
        except (ConnectionError, TimeoutError, OSError, AudioUnavailable):
            pass
        finally:
            self.close_audio()
            try:
                if ws.prepared and not ws.closed:
                    await ws.close(code=1001, drain=False)
            finally:
                self.websocket = None
                self.arm_idle()
        return ws

    async def start(self, tls):
        logger = logging.Logger("offline-mic-http")
        logger.addHandler(logging.NullHandler())
        runner = web.AppRunner(self.app, access_log=None, logger=logger,
                               shutdown_timeout=1, keepalive_timeout=10)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if sys.platform == "win32":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((str(self.address), self.port))
            await runner.setup()
            await web.SockSite(runner, listener, ssl_context=tls).start()
            self.arm_idle()
            return runner
        except BaseException:
            listener.close()
            await runner.cleanup()
            raise


def is_private(ip):
    return isinstance(ip, ipaddress.IPv4Address) and any(ip in net for net in PRIVATE_NETWORKS)


def windows_command(relative, *args):
    path = Path(os.environ["SystemRoot"]) / "System32" / relative
    return subprocess.check_output([str(path), *args], stdin=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=15,
                                   creationflags=subprocess.CREATE_NO_WINDOW)


def wifi_address():
    script = """
    $ErrorActionPreference = 'Stop'
    $rows = foreach ($adapter in (Get-NetAdapter -Physical)) {
        if ($adapter.Status -ne 'Up' -or [int]($adapter.NdisPhysicalMedium) -notin @(1, 9)) { continue }
        $index = $adapter.ifIndex
        $ipv4 = Get-NetIPInterface -InterfaceIndex $index -AddressFamily IPv4 -ErrorAction SilentlyContinue
        if (!$ipv4 -or $ipv4.WeakHostReceive -ne 'Disabled') { continue }
        $metric = $ipv4.InterfaceMetric
        Get-NetIPAddress -InterfaceIndex $index -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.AddressState -eq 'Preferred' -and -not $_.SkipAsSource } |
            ForEach-Object { @{ ip = $_.IPAddress; prefix = $_.PrefixLength; metric = $metric; index = $index } }
    }
    ConvertTo-Json -Compress -InputObject @($rows)
    """
    result = windows_command(r"WindowsPowerShell\v1.0\powershell.exe", "-NoProfile",
                             "-NonInteractive", "-Command", script)
    candidates = []
    for row in json.loads(result):
        if not row:
            continue
        address = ipaddress.IPv4Interface(f'{row["ip"]}/{row["prefix"]}')
        if is_private(address.ip):
            candidates.append((row["metric"], row["index"], address))
    if not candidates:
        raise RuntimeError("Connect Windows to a Wi-Fi network or phone hotspot with a private IPv4 address.")
    return min(candidates)[2]


def reject_links(path):
    info = path.lstat()
    if (path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400
            or (not path.is_dir() and info.st_nlink != 1)):
        raise OSError("Credential paths cannot be links, hard links, or reparse points.")


def protect(path, sid):
    reject_links(path)
    if sys.platform != "win32":
        path.chmod(0o700 if path.is_dir() else 0o600)
        return

    import ctypes
    from ctypes import wintypes as w

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.DWORD)]
    convert.restype = w.BOOL
    apply = advapi.SetFileSecurityW
    apply.argtypes = [w.LPCWSTR, w.DWORD, w.LPVOID]
    apply.restype = w.BOOL
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID

    inherit = "OICI" if path.is_dir() else ""
    descriptor = w.LPVOID()
    sddl = f"D:P(A;{inherit};FA;;;{sid})(A;{inherit};FA;;;SY)"
    if not convert(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not apply(str(path), 0x80000004, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)


class Credentials:
    def __init__(self, path):
        self.path = path
        self.token_file = path / ".secret_token"
        self.certs = path / "certs"
        self.cert = self.certs / "cert.pem"
        self.key = self.certs / "key.pem"
        self.sid = None
        if sys.platform == "win32":
            result = windows_command("whoami.exe", "/user", "/fo", "csv", "/nh")
            sid = re.search(rb'"(S-1-(?:\d+-)*\d+)"', result)
            if not sid:
                raise RuntimeError("Cannot determine the Windows account for private credentials.")
            self.sid = sid[1].decode("ascii")
        for directory in (path, self.certs):
            directory.mkdir(mode=0o700, exist_ok=True)
            protect(directory, self.sid)

    def write(self, path, content):
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            try:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            except BaseException:
                file.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            protect(temporary, self.sid)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def rotate(self):
        token = secrets.token_urlsafe(32).encode("ascii")
        self.write(self.token_file, token + b"\n")
        return token

    def token(self):
        try:
            protect(self.token_file, self.sid)
        except FileNotFoundError:
            return self.rotate()
        with self.token_file.open("rb") as file:
            token = file.read(64).removesuffix(b"\n")
        if not re.fullmatch(TOKEN_PATTERN.encode("ascii"), token):
            raise RuntimeError("Invalid local token. Choose Rotate Secret Token.")
        return token

    def tls(self, address):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20:!aNULL:!eNULL:!SHA1:!DSS")
        now = datetime.now(timezone.utc)
        try:
            for path in (self.cert, self.key):
                protect(path, self.sid)
            cert = x509.load_pem_x509_certificate(self.cert.read_bytes())
            cert.verify_directly_issued_by(cert)
            names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            if (names.get_values_for_type(x509.IPAddress) == [address]
                    and cert.not_valid_before_utc <= now
                    and cert.not_valid_after_utc > now + timedelta(days=1)):
                context.load_cert_chain(self.cert, self.key)
                return context
        except (FileNotFoundError, InvalidSignature, ValueError, ssl.SSLError, x509.ExtensionNotFound):
            pass

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Offline Virtual Mic")])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=90))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .sign(key, hashes.SHA256()))
        self.write(self.key, key.private_bytes(serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        self.write(self.cert, cert.public_bytes(serialization.Encoding.PEM))
        context.load_cert_chain(self.cert, self.key)
        return context


class AudioUnavailable(RuntimeError):
    pass


def cable_devices(sd):
    candidates = []
    for index, device in enumerate(sd.query_devices()):
        name = device["name"].strip().casefold()
        if not device["max_output_channels"] or not re.match(r"^cable input(?:\s|$)", name):
            continue
        api = sd.query_hostapis(device["hostapi"])["name"]
        candidates.append((api != "Windows WASAPI", index, device["max_output_channels"]))
    return sorted(candidates)


class CableOutput:
    def __init__(self, sd):
        self.audio_error = sd.PortAudioError
        self.lock = threading.Lock()
        self.buffer = bytearray()
        self.muted = False
        self.stream = None
        for legacy, index, channels in cable_devices(sd):
            for count in range(1, min(2, channels) + 1):
                self.channels = count
                options = {} if legacy else {"extra_settings": sd.WasapiSettings(auto_convert=True)}
                try:
                    stream = sd.RawOutputStream(
                        device=index, samplerate=48000, channels=count, dtype="int16",
                        latency="low", callback=self.callback, **options,
                    )
                    try:
                        stream.start()
                    except sd.PortAudioError:
                        stream.close()
                        raise
                    self.stream = stream
                    return
                except sd.PortAudioError:
                    continue
        raise AudioUnavailable("Windows could not open VB-Cable at 48 kHz.")

    def callback(self, outdata, frames, time_info, status):
        target = memoryview(outdata).cast("B")
        target[:] = bytes(len(target))
        with self.lock:
            count = min(len(target), len(self.buffer))
            if not self.muted and count:
                target[:count] = self.buffer[:count]
                del self.buffer[:count]

    def feed(self, pcm):
        if self.channels == 2:
            import numpy as np
            pcm = np.repeat(np.frombuffer(pcm, dtype="<i2"), 2).tobytes()
        with self.lock:
            if not self.muted:
                self.buffer.extend(pcm)
                overflow = len(self.buffer) - 6 * FRAME_BYTES * self.channels
                if overflow > 0:
                    del self.buffer[:overflow]

    def mute(self, muted):
        with self.lock:
            self.muted = muted
            self.buffer.clear()

    def close(self):
        self.mute(True)
        if self.stream is not None:
            stream, self.stream = self.stream, None
            try:
                stream.abort()
            except self.audio_error:
                pass
            try:
                stream.close()
            except self.audio_error:
                pass
