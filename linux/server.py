#!/usr/bin/env python3
"""Serve and receive the phone microphone on the selected Wi-Fi interface."""

import argparse
import base64
import hashlib
import asyncio
from collections import deque
import fcntl
import hmac
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time

from aiohttp import WSMsgType, web


FROZEN = getattr(sys, "frozen", False)
ROOT = Path(sys._MEIPASS) if FROZEN else Path(__file__).resolve().parent
data_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
if FROZEN and (ROOT / ".deb-install").is_file():
    STATE = data_home / "local-web-mic"
elif FROZEN:
    STATE = Path(sys.executable).resolve().parent.parent / "state"
else:
    STATE = ROOT / "state" if (ROOT / ".managed-install").is_file() else data_home / "local-web-mic"
TOKEN = STATE / ".secret_token"
CERTS = STATE / "certs"
CERT = CERTS / "cert.pem"
KEY = CERTS / "key.pem"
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


def system_env():
    env = os.environ.copy()
    if FROZEN:
        if "LD_LIBRARY_PATH_ORIG" in env:
            env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
        else:
            env.pop("LD_LIBRARY_PATH", None)
    return env


def wifi_endpoint(interface):
    links = json.loads(subprocess.check_output(["ip", "-j", "-4", "addr", "show", "up"], env=system_env()))
    routes = json.loads(subprocess.check_output(["ip", "-j", "-4", "route", "show", "default"], env=system_env()))
    priority = {
        route["dev"]: route.get("metric", 0)
        for route in sorted(routes, key=lambda route: route.get("metric", 0), reverse=True)
        if "dev" in route
    }
    candidates = []
    for link in links:
        name = link["ifname"]
        wireless = any((Path("/sys/class/net") / name / entry).exists()
                       for entry in ("wireless", "phy80211"))
        if not wireless or (interface and name != interface) or "LOWER_UP" not in link["flags"]:
            continue
        for address in link["addr_info"]:
            ipv4 = ipaddress.IPv4Interface(f'{address["local"]}/{address["prefixlen"]}')
            if any(ipv4.ip in network for network in PRIVATE_NETWORKS):
                candidates.append((priority.get(name, float("inf")), name, ipv4))
    if not candidates:
        raise RuntimeError("Connect this PC to Wi-Fi with a private IPv4 address, then retry.")
    _, name, ipv4 = min(candidates)
    return name, ipv4


def openssl(*arguments, check=True):
    return subprocess.run(["openssl", *arguments], check=check,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=system_env())


def ensure_state():
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if STATE.is_symlink() or STATE.stat().st_uid != os.getuid():
        raise RuntimeError("Unsafe microphone state directory.")
    STATE.chmod(0o700)


def prepare_tls(address):
    CERTS.mkdir(mode=0o700, exist_ok=True)
    if CERTS.is_symlink() or CERTS.stat().st_uid != os.getuid():
        raise RuntimeError("Unsafe certificate directory.")
    CERTS.chmod(0o700)
    if KEY.exists() or KEY.is_symlink():
        with private_file(KEY):
            pass
    if CERT.exists() and KEY.exists():
        names = openssl("x509", "-in", CERT, "-noout", "-subject", "-issuer", check=False)
        lines = names.stdout.splitlines()
        self_issued = len(lines) == 2 and lines[0].partition(b"=")[2] == lines[1].partition(b"=")[2]
        valid = self_issued and openssl(
            "verify", "-no-CAfile", "-no-CApath", "-no-CAstore",
            "-trusted", CERT, "-check_ss_sig", "-purpose", "sslserver",
            "-verify_ip", str(address), CERT, check=False,
        ).returncode == 0 and openssl(
            "x509", "-checkend", "86400", "-noout", "-in", CERT, check=False,
        ).returncode == 0
        if valid:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            try:
                context.load_cert_chain(CERT, KEY)
            except ssl.SSLError:
                pass
            else:
                return

    with tempfile.TemporaryDirectory(dir=CERTS) as directory:
        temp = Path(directory)
        openssl(
            "req", "-x509", "-newkey", "rsa:2048", "-noenc", "-sha256", "-days", "90",
            "-subj", "/CN=Local Phone Web Mic", "-addext", "subjectAltName=IP:" + str(address),
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", "keyUsage=critical,digitalSignature,keyEncipherment",
            "-addext", "extendedKeyUsage=serverAuth",
            "-keyout", temp / KEY.name, "-out", temp / CERT.name,
        )
        (temp / KEY.name).chmod(0o600)
        (temp / KEY.name).replace(KEY)
        (temp / CERT.name).replace(CERT)


def private_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise RuntimeError(f"Unsafe local file: {path.name}")
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_token():
    with private_file(TOKEN) as secret:
        token = secret.read(64).removesuffix(b"\n")
    return token


def rotate_token():
    token = secrets.token_urlsafe(32).encode("ascii")
    with tempfile.NamedTemporaryFile(dir=STATE, delete=False) as temporary:
        path = Path(temporary.name)
        try:
            temporary.write(token + b"\n")
            temporary.flush()
            os.fsync(temporary.fileno())
            path.replace(TOKEN)
        finally:
            path.unlink(missing_ok=True)
    return token


def prepare_token():
    try:
        token = read_token()
    except FileNotFoundError:
        return rotate_token()
    if re.fullmatch(TOKEN_PATTERN.encode("ascii"), token):
        return token
    if re.fullmatch(rb"[0-9]{6}", token):
        return rotate_token()
    raise RuntimeError("Invalid local token file. Rotate the secret token from the tray.")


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
    def __init__(self, address, port, token, idle_seconds, stop):
        self.host = f"{address.ip}:{port}"
        self.network = address.network
        self.token = token
        self.token_generation = 0
        self.failures = FailedAttempts()
        self.websocket = None
        self.player = None
        self.player_pidfd = None
        self.idle_seconds = idle_seconds
        self.idle_timer = None
        self.stop = stop
        self.rotation_task = None
        self.index_html = (ROOT / "index.html").read_text(encoding="utf-8")

        self.worklet_js = (ROOT / "worklet.js").read_text(encoding="utf-8")
        script = self.index_html.split("<script>", 1)[1].split("</script>", 1)[0]
        self.script_hash = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()

        @web.middleware
        async def local_only(request, handler):
            peer = request.transport.get_extra_info("peername") if request.transport else None
            ip = ipaddress.IPv4Address(peer[0]) if peer else None
            if not ip or ip not in self.network or not any(ip in subnet for subnet in PRIVATE_NETWORKS):
                raise web.HTTPForbidden()
            now = time.monotonic()
            self.failures.check(ip, now)
            if request.headers.getall("Host", []) != [self.host]:
                raise web.HTTPForbidden()
            request["peer_ip"] = ip
            request["auth_time"] = now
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
        self.failures.fail(request["peer_ip"], request["auth_time"])
        return False

    async def index(self, request):
        if "token" not in request.query:
            return web.Response(text=SIGN_IN, content_type="text/html")
        if self.authenticated(request):
            return web.Response(text=self.index_html, content_type="text/html")
        return web.Response(text=SIGN_IN.replace(
            "<form", "<p>Invalid or expired link. Open the QR code from the tray.</p><form", 1,
        ), status=401, content_type="text/html")

    def cancel_idle(self):
        if self.idle_timer:
            self.idle_timer.cancel()
            self.idle_timer = None

    def arm_idle(self):
        self.cancel_idle()
        if not self.stop.is_set():
            self.idle_timer = asyncio.get_running_loop().call_later(
                self.idle_seconds, self.stop.set,
            )

    def rotate(self):
        if self.stop.is_set():
            return
        try:
            self.token = rotate_token()
        except OSError:
            print("ROTATION_FAILED", flush=True)
            return
        self.token_generation += 1
        self.kill_player()
        ws = self.websocket
        if ws and ws.prepared and not ws.closed:
            if self.rotation_task is None or self.rotation_task.done():
                self.rotation_task = asyncio.create_task(
                    ws.close(code=4001, message=b"Secret token rotated", drain=False),
                )
        print("TOKEN_ROTATED", flush=True)

    def kill_player(self):
        if self.player_pidfd is None:
            return
        try:
            signal.pidfd_send_signal(self.player_pidfd, signal.SIGKILL)
        except ProcessLookupError:
            pass
        finally:
            os.close(self.player_pidfd)
            self.player_pidfd = None

    async def shutdown(self, app):
        self.cancel_idle()
        self.kill_player()
        if self.rotation_task:
            await self.rotation_task
        if self.websocket and self.websocket.prepared:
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
        self.cancel_idle()
        try:
            await ws.prepare(request)
            if self.stop.is_set() or generation != self.token_generation or ws.closed:
                return ws
            self.player = await asyncio.create_subprocess_exec(
                "pacat", "--playback", "--device=PhoneWebMicSink", "--raw", "--format=s16le",
                "--rate=48000", "--channels=1", "--latency-msec=20",
                "--process-time-msec=10", stdin=asyncio.subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=system_env(),
            )
            try:
                self.player_pidfd = os.pidfd_open(self.player.pid)
            except ProcessLookupError:
                return ws
            writer = self.player.stdin
            fcntl.fcntl(writer.transport.get_extra_info("pipe").fileno(), fcntl.F_SETPIPE_SZ, 4096)
            writer.transport.set_write_buffer_limits(high=FRAME_BYTES, low=0)
            while not ws.closed and not self.stop.is_set() and generation == self.token_generation:
                message = await ws.receive(timeout=2.0)
                if self.stop.is_set() or generation != self.token_generation:
                    break
                if message.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
                if message.type != WSMsgType.BINARY or len(message.data) != FRAME_BYTES:
                    self.kill_player()
                    await ws.close(code=1003, message=b"Expected 20 ms of PCM", drain=False)
                    break
                if writer.is_closing():
                    break
                writer.write(message.data)
                await asyncio.wait_for(writer.drain(), timeout=0.15)
        except (ConnectionError, TimeoutError, OSError):
            pass
        finally:
            self.kill_player()
            try:
                if self.player:
                    transport = self.player.stdin.transport
                    if not transport.is_closing():
                        transport.abort()
                    await self.player.wait()
                    self.player = None
                if ws.prepared and not ws.closed:
                    await ws.close(code=1001, drain=False)
            finally:
                self.websocket = None
                self.arm_idle()
        return ws


async def serve(interface, address, port, token, idle_seconds):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.set_ciphers(
        "ECDHE+AESGCM:ECDHE+CHACHA20:!aNULL:!eNULL:!SHA1:!DSS"
    )
    tls.load_cert_chain(CERT, KEY)
    app = MicServer(address, port, token, idle_seconds, stop)
    loop.add_signal_handler(signal.SIGHUP, app.rotate)
    # aiohttp exception messages can contain complete request URLs.
    logger = logging.Logger("phone-web-mic-http")
    logger.addHandler(logging.NullHandler())
    runner = web.AppRunner(app.app, access_log=None, logger=logger,
                           shutdown_timeout=1, keepalive_timeout=10)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((str(address.ip), port))
        mic_started = False
        try:
            process = await asyncio.create_subprocess_exec(str(ROOT / "mic_ctl.sh"), "start", env=system_env())
            if await process.wait():
                raise RuntimeError("Could not create the virtual audio source.")
            mic_started = True
            if not stop.is_set():
                await runner.setup()
                await web.SockSite(runner, listener, ssl_context=tls).start()
                app.arm_idle()
                print(f"https://{address.ip}:{port}/", flush=True)
                await stop.wait()
        finally:
            stop.set()
            app.cancel_idle()
            try:
                await runner.cleanup()
            finally:
                if mic_started:
                    process = await asyncio.create_subprocess_exec(str(ROOT / "mic_ctl.sh"), "stop", env=system_env())
                    if await process.wait():
                        raise RuntimeError("Could not unload the virtual audio source.")


def main():
    os.umask(0o077)
    if os.geteuid() == 0:
        sys.exit("Run Local Web Mic as your desktop user.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", action="store_true", help="Create local credentials and exit")
    parser.add_argument("--rotate-token", action="store_true", help="Rotate while the server is OFF")
    parser.add_argument("--idle-seconds", type=float,
                        default=os.environ.get("PHONE_WEBMIC_IDLE_SECONDS", str(IDLE_SECONDS)))
    parser.add_argument("--interface", default=os.environ.get("PHONE_WEBMIC_INTERFACE"))
    parser.add_argument("--port", type=int, default=os.environ.get("PHONE_WEBMIC_PORT", "8443"))
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("choose a port from 1024 to 65535")
    if not math.isfinite(args.idle_seconds) or args.idle_seconds <= 0:
        parser.error("choose a positive idle timeout")
    try:
        ensure_state()
        with (STATE / ".server.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.rotate_token:
                rotate_token()
                return
            token = prepare_token()
            try:
                interface, address = wifi_endpoint(args.interface)
            except RuntimeError as error:
                if not args.prepare:
                    raise
                prepare_tls(ipaddress.IPv4Address("127.0.0.1"))
                print("Wi-Fi unavailable. The TLS certificate will use the Wi-Fi IP when the server starts.")
                return
            prepare_tls(address.ip)
            if not args.prepare:
                asyncio.run(serve(interface, address, args.port, token, args.idle_seconds))
    except BlockingIOError:
        sys.exit("Local Web Mic is already running.")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Local Web Mic: {error}")


if __name__ == "__main__":
    main()
