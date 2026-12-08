#!/usr/bin/env python3
"""Exercise the real Wi-Fi listener and audio server with the tray stopped.

This test rotates the local token. Run with .venv/bin/python test_security.py.
"""

import array
import asyncio
from contextlib import asynccontextmanager
import math
import os
from pathlib import Path
import signal
import ssl
import stat
import subprocess
import sys
import traceback
from urllib.parse import urlencode

import aiohttp

import server as source_server
from server import BAN_SECONDS, ROOT, FailedAttempts, read_token, wifi_endpoint


frozen_server = os.environ.get("LOCAL_WEB_MIC_TEST_SERVER")
if frozen_server:
    bundle = Path(frozen_server).resolve().parent
    source_server.TOKEN = bundle.parent / "state/.secret_token"
    source_server.CERT = bundle.parent / "state/certs/cert.pem"
    source_server.KEY = bundle.parent / "state/certs/key.pem"
CERT, KEY, TOKEN = source_server.CERT, source_server.KEY, source_server.TOKEN


def command(*args):
    return subprocess.check_output(args, text=True)


def assert_clean():
    assert not command("ss", "-H", "-ltn", "sport = :8443")
    assert "PhoneWebMic" not in command("pactl", "list", "short", "sources")
    assert "PhoneWebMic" not in command("pactl", "list", "short", "modules")


def playback_running(server):
    return subprocess.run(["pgrep", "-P", str(server.pid), "-x", "pacat"],
                          stdout=subprocess.DEVNULL).returncode == 0


async def wait_playback(server, state):
    for _ in range(50):
        if playback_running(server) == state:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Unexpected playback state")


@asynccontextmanager
async def running(idle=60):
    entry = [frozen_server] if frozen_server else [sys.executable, str(ROOT / "server.py")]
    server = await asyncio.create_subprocess_exec(
        *entry, "--port", "8443", "--idle-seconds", str(idle),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        ready = await asyncio.wait_for(server.stdout.readline(), 12)
        assert ready.startswith(b"https://")
        yield server, ready.decode().strip().rstrip("/")
    finally:
        if server.returncode is None:
            try:
                server.terminate()
            except ProcessLookupError:
                pass
        await asyncio.wait_for(server.communicate(), 12)
        assert server.returncode == 0
        assert_clean()


async def request_failure(client, url, token, origin, status, **kwargs):
    params = urlencode({"token": token.decode("ascii")})
    try:
        async with await client.ws_connect(url + "/ws?" + params, origin=origin, **kwargs):
            raise AssertionError("Unexpected WebSocket upgrade")
    except aiohttp.WSServerHandshakeError as error:
        assert error.status == status
        assert error.headers["X-Frame-Options"] == "DENY"


def check_clock():
    attempts = FailedAttempts()
    for now in (0, 300, 301):
        attempts.fail("address-a", now)
    try:
        attempts.fail("address-a", 302)
    except Exception as error:
        assert error.status == 429
    else:
        raise AssertionError("Third recent failure did not ban the address")
    attempts.check("address-b", 303)
    attempts.check("address-a", 302 + BAN_SECONDS)


async def test_security():
    assert_clean()
    original_source = command("pactl", "get-default-source")
    routes = command("ip", "-4", "route")
    interface, address = wifi_endpoint(None)
    check_clock()
    subprocess.run(["node", str(ROOT / "test_worklet.js")], check=True)


    async with running() as (server, origin):
        token = read_token()
        assert len(token) == 43
        assert all(stat.S_IMODE(file.stat().st_mode) == 0o600 for file in (TOKEN, KEY))
        listener = command("ss", "-H", "-ltn", "sport = :8443").splitlines()
        assert len(listener) == 1
        assert listener[0].split()[3] == f"{address.ip}%{interface}:8443"

        tls = ssl.create_default_context(cafile=str(CERT))
        tls.minimum_version = ssl.TLSVersion.TLSv1_3
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls)) as client:
            async with client.get(origin) as response:
                assert response.status == 200
                assert "PcmCapture" not in await response.text()
                for key, value in {
                    "X-Frame-Options": "DENY",
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                    "Cache-Control": "no-store",
                }.items():
                    assert response.headers[key] == value
                assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]

            async with client.get(origin + "/worklet.js") as response:
                assert response.status == 200
                assert response.content_type == "application/javascript"
                assert await response.text() == (ROOT / "worklet.js").read_text()
                policy = response.headers["Content-Security-Policy"]
                assert "blob:" not in policy and "connect-src 'self' wss:;" not in policy
                assert "script-src 'self' 'sha256-" in policy
            async with client.get(origin, params={"token": token.decode()}) as response:
                html = await response.text()
                assert "replaceState({}, document.title, window.location.pathname)" in html
                assert "localStorage" not in html and "document.cookie" not in html
            assert token not in Path(f"/proc/{server.pid}/cmdline").read_bytes()

            async def connect(current):
                params = {"token": current.decode("ascii")}
                return await client.ws_connect(origin + "/ws", origin=origin, params=params)

            await request_failure(client, origin, token, None, 403)
            await request_failure(client, origin, token, "https://unrelated.invalid", 403)
            await request_failure(client, origin, token, origin, 403, headers={"Host": "wrong.invalid:8443"})
            async with await connect(token) as ws:
                await request_failure(client, origin, token, origin, 409)
                await ws.send_bytes(bytes(1920))
                await wait_playback(server, True)
                server.send_signal(signal.SIGHUP)
                assert await asyncio.wait_for(server.stdout.readline(), 3) == b"TOKEN_ROTATED\n"
                event = await ws.receive(timeout=3)
                assert event.type == aiohttp.WSMsgType.CLOSE and event.data == 4001
            await wait_playback(server, False)
            replacement = read_token()
            assert replacement != token
            await request_failure(client, origin, token, origin, 401)

            async with await connect(replacement) as ws:
                await ws.send_str("Text is not PCM")
                event = await ws.receive(timeout=3)
                assert event.type == aiohttp.WSMsgType.CLOSE and event.data == 1003
            await wait_playback(server, False)

            async with await connect(replacement) as ws:
                await ws.ping(b"keepalive")
                event = await ws.receive(timeout=3)
                assert event.type == aiohttp.WSMsgType.CLOSE and event.data == 1003
            await wait_playback(server, False)

            async with await connect(replacement) as ws:
                await ws.send_bytes(bytes(65537))
                event = await ws.receive(timeout=3)
                assert event.type == aiohttp.WSMsgType.CLOSE and event.data == 1009
            await wait_playback(server, False)

            async with await connect(replacement) as ws:
                recorder = await asyncio.create_subprocess_exec(
                    "pacat", "--record", "--device=PhoneWebMic", "--raw", "--format=s16le",
                    "--rate=48000", "--channels=1", "--latency-msec=20",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    tone = array.array("h", (int(12000 * math.sin(2 * math.pi * 440 * i / 48000))
                                             for i in range(960))).tobytes()
                    for _ in range(40):
                        await ws.send_bytes(tone)
                        await asyncio.sleep(0.02)
                    data = await asyncio.wait_for(recorder.stdout.readexactly(48000), 3)
                    assert max(array.array("h", data)) > 4000
                finally:
                    recorder.kill()
                    await recorder.wait()

                # The revoked token counted as the first failure for this address.
                await request_failure(client, origin, b"invalid", origin, 401)
                await request_failure(client, origin, b"invalid", origin, 429)
                async with client.get(origin, params={"token": replacement.decode()}) as response:
                    assert response.status == 429
                    assert int(response.headers["Retry-After"]) in range(595, 601)
                # A ban on new requests leaves the already authorized client connected.
                await ws.send_bytes(tone)
                assert playback_running(server)
                server.terminate()
                assert (await ws.receive(timeout=3)).type == aiohttp.WSMsgType.CLOSE
            await wait_playback(server, False)
        stdout, stderr = await server.communicate()
        assert not stderr and token not in stdout and replacement not in stdout
    assert command("pactl", "get-default-source") == original_source
    assert command("ip", "-4", "route") == routes

    async with running(idle=0.8) as (server, origin):
        tls = ssl.create_default_context(cafile=str(CERT))
        tls.maximum_version = ssl.TLSVersion.TLSv1_2
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls)) as client:
            async with await client.ws_connect(
                origin + "/ws", origin=origin, params={"token": read_token().decode()},
            ) as ws:
                for _ in range(50):
                    await ws.send_bytes(bytes(1920))
                    await asyncio.sleep(0.02)
                assert playback_running(server)
                assert server.returncode is None
            await wait_playback(server, False)
            assert await asyncio.wait_for(server.wait(), 8) == 0
    print("PASS: private binding, TLS 1.2 and 1.3, 0600 files, authentication, headers and per-IP ban")
    print("PASS: single client, rotation, binary and size checks, live PCM, stop and idle cleanup")


if __name__ == "__main__":
    try:
        asyncio.run(test_security())
    except Exception as error:
        # Network exception messages can include the credential-bearing URL.
        location = traceback.extract_tb(error.__traceback__)[-1]
        print(f"FAIL: {type(error).__name__} at {Path(location.filename).name}:{location.lineno}",
              file=sys.stderr)
        sys.exit(1)
