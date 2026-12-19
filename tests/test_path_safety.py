"""Request-Dateinamen duerfen das Upload-Verzeichnis nicht verlassen."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from api import DreameApi
from device import Device
from paths import safe_path
from web import Web


async def _publish(_topic, _payload):
    return 0


class PathSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.data = self.base / "data"
        (self.data / "uploads" / "ali_dreame").mkdir(parents=True)
        (self.data / "uploads" / "ali_dreame" / "9").write_text("MAP")
        (self.data / "certs").mkdir()
        (self.data / "certs" / "ca.key").write_text("SECRET")
        self.dev = Device("1", "u", "m", "eu", _publish, "", self.data)

    async def client(self, app):
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    def test_safe_path(self):
        root = self.data / "uploads"
        self.assertEqual(safe_path(root, "ali_dreame/9"), (root / "ali_dreame/9").resolve())
        for bad in ("", ".", "..", "../certs/ca.key", "a/../../certs/ca.key", "/etc/passwd", "a\0b"):
            with self.subTest(name=bad):
                self.assertIsNone(safe_path(root, bad))
        (root / "link").symlink_to(self.data / "certs")
        self.assertIsNone(safe_path(root, "link/ca.key"))

    async def test_device_file(self):
        client = await self.client(DreameApi(self.dev, 0, "", "", self.data).app)

        async def fetch(name):
            body = {"fileinfo": json.dumps({"filename": name})}
            resp = await client.post("/file-bridge/user/getDeiviceFile", json=body)
            return resp.status, await resp.text()

        self.assertEqual(await fetch("ali_dreame/9"), (200, "MAP"))
        for bad in ("../certs/ca.key", "ali_dreame/../../certs/ca.key", "", "ali_dreame"):
            with self.subTest(name=bad):
                status, text = await fetch(bad)
                self.assertEqual(status, 404)
                self.assertNotIn("SECRET", text)

    async def test_files_route(self):
        client = await self.client(DreameApi(self.dev, 0, "", "", self.data).app)
        resp = await client.get("/files/ali_dreame/9?Expires=1&current=2")
        self.assertEqual((resp.status, await resp.text()), (200, "MAP"))
        for bad in ("/files/%2e%2e/certs/ca.key", "/files/fehlt", "/files/"):
            with self.subTest(path=bad):
                resp = await client.get(URL(bad, encoded=True))
                self.assertEqual(resp.status, 404)

    async def test_web_upload(self):
        client = await self.client(Web(self.dev, 0, self.data).app)
        resp = await client.put("/upload/ali_dreame/8", data=b"ok")
        self.assertEqual(resp.status, 200)
        self.assertEqual((self.data / "uploads/ali_dreame/8").read_bytes(), b"ok")
        outside = self.base / "outside.txt"
        resp = await client.put(URL(f"/upload/{outside}", encoded=True), data=b"x")
        self.assertEqual(resp.status, 400)
        self.assertFalse(outside.exists())

    async def test_mapcheck_does_not_leak(self):
        client = await self.client(Web(self.dev, 0, self.data).app)
        resp = await client.get("/api/mapcheck", params={"name": "../certs/ca.key"})
        self.assertNotIn("SECRET", await resp.text())


if __name__ == "__main__":
    unittest.main()
