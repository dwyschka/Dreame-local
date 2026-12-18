"""api.log bleibt begrenzt; fehlende Liste der Karten-Sicherungen ist leer."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
import api
from device import Device


async def _publish(_topic, _payload):
    return 0


class LogAndRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.folder = self.data / "uploads" / "ali_dreame" / "u" / "1"
        self.folder.mkdir(parents=True)
        (self.folder / "9").write_text("MAP")
        dev = Device("1", "u", "m", "eu", _publish, "", self.data)
        self.client = TestClient(TestServer(api.DreameApi(dev, 0, "", "", self.data).app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def url(self, name):
        resp = await self.client.post("/dreame-user-iot/iotfile/getDownloadUrl", json={"filename": name})
        return (await resp.json())["data"]

    async def test_recovery_list(self):
        name = "ali_dreame/u/1/8"
        self.assertIn(f"/files/{name}?", await self.url(name))
        resp = await self.client.get(f"/files/{name}?Expires=1")
        self.assertEqual((resp.status, await resp.json()), (200, []))
        # Eine echte Liste vom Roboter hat Vorrang
        (self.folder / "8").write_text('[{"id": 1, "info": []}]')
        resp = await self.client.get(f"/files/{name}?Expires=1")
        self.assertEqual(await resp.text(), '[{"id": 1, "info": []}]')
        # Andere fehlende Dateien bleiben fehlend
        for other in ("ali_dreame/u/1/7", "ali_dreame/u/2/8"):
            self.assertEqual(await self.url(other), "")
            self.assertEqual((await self.client.get(f"/files/{other}")).status, 404)

    async def test_log_rotation(self):
        with patch.object(api, "API_LOG_MAX", 2000):
            for _ in range(60):
                await self.url("ali_dreame/u/1/9")
        logs = sorted(p.name for p in self.data.glob("api.log*"))
        self.assertEqual(logs, ["api.log", "api.log.1"])
        for name in logs:
            self.assertLess((self.data / name).stat().st_size, 2000 + 1200)


if __name__ == "__main__":
    unittest.main()
