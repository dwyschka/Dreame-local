"""Keepalive, Zugriffsfilter und Startfehler. Nur lokale Testverbindungen."""
import asyncio
from pathlib import Path
import socket
import ssl
import struct
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

from aiohttp import web as aioweb
from aiohttp.test_utils import TestClient, TestServer

APP = Path(__file__).resolve().parents[1] / "dreame_local" / "app"
sys.path.insert(0, str(APP))
import main
from access import ClientFilter
from api import access_middleware
from broker import MqttBroker, _enc_str, _packet
from device import Device
from web import Web


def connect(client_id, keepalive):
    return _packet(1, 0, _enc_str("MQTT") + b"\x04\x02" + struct.pack("!H", keepalive) + _enc_str(client_id))


class ClientFilterTests(unittest.TestCase):
    def test_empty_list_allows_everyone(self):
        self.assertTrue(ClientFilter("", "192.0.2.5").allows("198.51.100.1"))

    def test_only_listed_hosts_networks_and_robot(self):
        access = ClientFilter("192.0.2.10, 172.30.32.0/23", "192.0.2.5")
        for host in ("192.0.2.10", "192.0.2.5", "172.30.33.7", "127.0.0.1", "::ffff:192.0.2.10"):
            self.assertTrue(access.allows(host), host)
        for host in ("192.0.2.11", "172.30.34.1", "", None, "unfug"):
            self.assertFalse(access.allows(host), host)

    def test_unreadable_entry_does_not_open_access(self):
        with self.assertLogs("access", "ERROR"):
            access = ClientFilter("roboter.local")
        self.assertFalse(access.allows("192.0.2.5"))

    def test_repeated_rejection_is_logged_once(self):
        access = ClientFilter("192.0.2.10")
        with self.assertLogs("access", "WARNING") as logs:
            for _ in range(3):
                self.assertFalse(access.check("198.51.100.1", "MQTT-Broker"))
        self.assertEqual(len(logs.output), 1)


class BrokerTests(unittest.IsolatedAsyncioTestCase):
    async def broker(self, access=None):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.offline = AsyncMock()
        broker = MqttBroker(port, str(APP / "certs/server_chain.pem"), str(APP / "certs/server.key"),
                            AsyncMock(), AsyncMock(), self.offline, access=access)
        await broker.listen()
        task = asyncio.create_task(broker.start())

        async def stop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(stop)
        return broker

    async def client(self, broker):
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        ctx.set_ciphers("ALL:@SECLEVEL=0")
        reader, writer = await asyncio.open_connection("127.0.0.1", broker.port, ssl=ctx)
        self.addCleanup(writer.close)
        return reader, writer

    async def test_silent_robot_goes_offline_after_keepalive(self):
        broker = await self.broker()
        reader, writer = await self.client(broker)
        writer.write(connect("device_1", 1))
        self.assertEqual(await reader.readexactly(4), b"\x20\x02\x00\x00")
        with self.assertLogs("broker", "WARNING"):
            await asyncio.sleep(2.2)
        self.assertEqual(broker.sessions, {})
        self.offline.assert_awaited_once()

    async def test_pings_keep_the_session(self):
        broker = await self.broker()
        reader, writer = await self.client(broker)
        writer.write(connect("device_1", 1))
        await reader.readexactly(4)
        for _ in range(4):
            await asyncio.sleep(0.6)
            writer.write(_packet(12, 0, b""))
            self.assertEqual(await reader.readexactly(2), b"\xd0\x00")
        self.assertIn("device_1", broker.sessions)
        self.offline.assert_not_awaited()

    async def test_zero_keepalive_has_no_mqtt_timeout(self):
        broker = await self.broker()
        reader, writer = await self.client(broker)
        writer.write(connect("device_1", 0))
        await reader.readexactly(4)
        await asyncio.sleep(1.8)
        self.assertIn("device_1", broker.sessions)

    async def test_rejected_client_cannot_send(self):
        access = ClientFilter("192.0.2.10")
        access.allows = Mock(return_value=False)  # Loopback gilt sonst als erlaubt
        broker = await self.broker(access)
        reader, writer = await self.client(broker)
        writer.write(connect("fremd", 60) + _packet(3, 0, _enc_str("/ctrl/1/") + b"{}"))
        try:
            self.assertEqual(await asyncio.wait_for(reader.read(10), 3), b"")
        except ConnectionError:
            pass
        broker.on_publish.assert_not_awaited()
        self.assertEqual(broker.sessions, {})

    async def test_occupied_port_raises(self):
        first = await self.broker()
        second = MqttBroker(first.port, str(APP / "certs/server_chain.pem"),
                            str(APP / "certs/server.key"), AsyncMock())
        with self.assertRaises(OSError):
            await second.listen()
        self.assertTrue(first.listening)
        self.assertFalse(second.listening)


class ApiAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_rejects_unlisted_hosts(self):
        for allowed, status in ((True, 200), (False, 403)):
            app = aioweb.Application(middlewares=[access_middleware])
            app["access"] = Mock(check=Mock(return_value=allowed))
            app.router.add_post("/x", AsyncMock(return_value=aioweb.Response()))
            async with TestClient(TestServer(app)) as client:
                self.assertEqual((await client.post("/x")).status, status)


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_follows_the_broker(self):
        with tempfile.TemporaryDirectory() as tmp:
            dev = Device("1", "u", "dreame.vacuum.r2469a", "eu", AsyncMock(return_value=1), data_dir=Path(tmp))
            for listening, status in ((True, 200), (False, 503)):
                ui = Web(dev, 0, Path(tmp), health_fn=lambda: listening)
                async with TestClient(TestServer(ui.app)) as client:
                    self.assertEqual((await client.get("/health")).status, status)


class RunServicesTests(unittest.IsolatedAsyncioTestCase):
    async def test_broker_failure_ends_with_error_code(self):
        async def broken():
            raise OSError("belegt")

        stopped = asyncio.Event()

        async def web_ui():
            try:
                await asyncio.sleep(60)
            finally:
                stopped.set()

        async def critical():
            await asyncio.sleep(0.05)
            await broken()

        with self.assertLogs("main", "ERROR"):
            code = await asyncio.wait_for(main.run_services(critical(), {"web": web_ui()}), 5)
        self.assertEqual(code, 1)
        self.assertTrue(stopped.is_set())

    async def test_other_failures_are_logged_and_do_not_stop_the_broker(self):
        async def broken():
            raise RuntimeError("kaputt")

        running = asyncio.Event()

        async def critical():
            await asyncio.sleep(0.1)
            running.set()

        with self.assertLogs("main", "ERROR") as logs:
            await main.run_services(critical(), {"web": broken()})
        self.assertTrue(running.is_set())
        self.assertIn("Dienst web ausgefallen", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
