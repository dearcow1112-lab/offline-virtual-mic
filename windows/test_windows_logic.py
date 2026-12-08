"""Offline security and audio tests with no VB-Cable driver required."""

import asyncio
import base64
import hashlib
import ipaddress
from pathlib import Path
import socket
import ssl
import tempfile
import unittest
from unittest.mock import Mock, patch

import aiohttp
from aiohttp import web
from cryptography import x509

from server_win import (BAN_SECONDS, ROOT, CableOutput, Credentials, FailedAttempts,
                        MicServer, cable_devices, is_private)


class LocalTests(unittest.TestCase):
    def test_credentials_and_tls(self):
        with tempfile.TemporaryDirectory() as directory:
            credentials = Credentials(Path(directory) / "state")
            first = credentials.token()
            self.assertEqual(len(base64.urlsafe_b64decode(first + b"=")), 32)
            self.assertEqual(first, credentials.token())
            second = credentials.rotate()
            self.assertNotEqual(first, second)
            self.assertEqual(second, credentials.token())

            address = ipaddress.IPv4Address("192.168.7.10")
            tls = credentials.tls(address)
            self.assertEqual(tls.minimum_version, ssl.TLSVersion.TLSv1_2)
            original = credentials.cert.read_bytes()
            cert = x509.load_pem_x509_certificate(original)
            cert.verify_directly_issued_by(cert)
            names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            self.assertEqual(names.get_values_for_type(x509.IPAddress), [address])
            credentials.tls(address)
            self.assertEqual(credentials.cert.read_bytes(), original)
            credentials.tls(ipaddress.IPv4Address("10.1.2.3"))
            self.assertNotEqual(credentials.cert.read_bytes(), original)

    def test_ip_and_ban_boundaries(self):
        for address in ("0.0.0.0", "127.0.0.1", "169.254.1.3", "8.8.8.8", "::1"):
            self.assertFalse(is_private(ipaddress.ip_address(address)))
        self.assertTrue(is_private(ipaddress.ip_address("172.31.0.1")))
        attempts = FailedAttempts()
        for stamp in (0, 300, 301):
            attempts.fail("peer", stamp)
        with self.assertRaises(web.HTTPTooManyRequests):
            attempts.fail("peer", 302)
        with self.assertRaises(web.HTTPTooManyRequests):
            attempts.check("peer", 302 + BAN_SECONDS - 1)
        attempts.check("other", 303)
        attempts.check("peer", 302 + BAN_SECONDS)

    def test_device_selection_and_mute(self):
        sd = Mock()
        sd.PortAudioError = OSError
        sd.query_devices.return_value = [
            {"name": "Speakers", "max_output_channels": 2, "hostapi": 1},
            {"name": "CABLE Output", "max_output_channels": 0, "hostapi": 1},
            {"name": "CABLE Input", "max_output_channels": 2, "hostapi": 0},
            {"name": "CABLE Input (VB-Audio Virtual Cable)", "max_output_channels": 2, "hostapi": 1},
        ]
        sd.query_hostapis.side_effect = lambda i: {"name": ("MME", "Windows WASAPI")[i]}
        self.assertEqual([entry[1] for entry in cable_devices(sd)], [3, 2])
        output = CableOutput(sd)
        pcm = b"\x01\x02" * 960
        output.feed(pcm)
        received = bytearray(1920)
        output.callback(received, 960, None, None)
        self.assertEqual(received, pcm)
        output.feed(pcm)
        output.mute(True)
        output.callback(received, 960, None, None)
        self.assertEqual(received, bytes(1920))
        output.close()
        sd.RawOutputStream.return_value.abort.assert_called_once()
        sd.RawOutputStream.return_value.close.assert_called_once()


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_https_and_websocket(self):
        # A local TLS connection works even on CI machines without Wi-Fi.
        with tempfile.TemporaryDirectory() as directory, patch("server_win.is_private", return_value=True):
            credentials = Credentials(Path(directory) / "state")
            address = ipaddress.IPv4Interface("127.0.0.1/32")
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            player = Mock()
            token = credentials.token()
            mic = MicServer(address, port, token, lambda: player)
            runner = await mic.start(credentials.tls(address.ip))
            self.addAsyncCleanup(runner.cleanup)
            origin = f"https://{mic.host}"
            tls = ssl.create_default_context(cafile=str(credentials.cert))
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls)) as client:
                async with client.get(origin, params={"token": token.decode()}) as response:
                    self.assertEqual(response.status, 200)
                    script = (ROOT / "index.html").read_text(encoding="utf-8").split("<script>", 1)[1].split("</script>", 1)[0]
                    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
                    self.assertIn(f"'sha256-{digest}'", response.headers["Content-Security-Policy"])
                    self.assertNotIn("blob:", response.headers["Content-Security-Policy"])
                    self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
                    self.assertNotIn(token.decode(), await response.text())
                async with client.get(origin + "/worklet.js") as response:
                    self.assertEqual(await response.read(), (ROOT / "worklet.js").read_text(encoding="utf-8").encode())
                    self.assertEqual(response.content_type, "application/javascript")

                async def connect(credential=token, request_origin=origin, **kwargs):
                    return await client.ws_connect(origin + "/ws", origin=request_origin,
                                                    params={"token": credential.decode()}, **kwargs)

                async def reject(status, *args, **kwargs):
                    with self.assertRaises(aiohttp.WSServerHandshakeError):
                        try:
                            await connect(*args, **kwargs)
                        except aiohttp.WSServerHandshakeError as error:
                            self.assertEqual(error.status, status)
                            raise

                await reject(403, request_origin=None)
                await reject(403, request_origin="https://wrong.invalid")
                await reject(403, headers={"Host": "wrong.invalid"})
                async with await connect() as ws:
                    await reject(409)
                    await ws.send_bytes(bytes(1920))
                    for _ in range(100):
                        if player.feed.called:
                            break
                        await asyncio.sleep(0.01)
                    player.feed.assert_called_once()
                    new_token = credentials.rotate()
                    task = asyncio.create_task(mic.rotate(new_token))
                    self.assertEqual((await ws.receive(timeout=2)).data, 4001)
                    await task
                await reject(401)
                async with await connect(new_token, autoping=False) as ws:
                    await ws.ping()
                    self.assertEqual((await ws.receive(timeout=2)).data, 1003)
                async with await connect(new_token) as ws:
                    await ws.send_bytes(bytes(65537))
                    self.assertEqual((await ws.receive(timeout=2)).data, 1009)
                await reject(401, b"invalid")
                await reject(429, b"invalid")
                await reject(429, new_token)
                player.close.assert_called()


    async def test_idle_shutdown(self):
        with tempfile.TemporaryDirectory() as directory, patch("server_win.is_private", return_value=True):
            address = ipaddress.IPv4Interface("127.0.0.1/32")
            credentials = Credentials(Path(directory) / "state")
            mic = MicServer(address, 0, credentials.token(), Mock(), idle_seconds=0.03)
            runner = await mic.start(credentials.tls(address.ip))
            port = runner.addresses[0][1]
            try:
                await asyncio.wait_for(mic.stop.wait(), timeout=2)
            finally:
                await runner.cleanup()
            with self.assertRaises(OSError):
                await asyncio.open_connection("127.0.0.1", port)


if __name__ == "__main__":
    unittest.main(verbosity=2)
