"""Die echte Live-Karte des Roboters hat Vorrang vor der Ersatzkarte."""
import base64
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock
import zlib

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from api import DreameApi
from device import Device
from maps import live_map

SESSION = 7  # Sitzungs-ID im Header, absichtlich anders als die Karten-ID


def frame(map_id, room, info, kind=b"I"):
    raw = bytearray(27)
    raw[0:2] = map_id.to_bytes(2, "little")
    raw[4:5] = kind
    raw[17:19] = (50).to_bytes(2, "little")
    raw[19:21] = (4).to_bytes(2, "little")
    raw[21:23] = (3).to_bytes(2, "little")
    body = bytes(raw) + bytes([room] * 12) + json.dumps(info).encode()
    return base64.b64encode(zlib.compress(body)).decode()


class LiveMapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = Path(tmp.name)
        self.root = data / "uploads/ali_dreame/u/1"
        self.root.mkdir(parents=True)
        self.floor(1)
        self.dev = Device("1", "u", "m", "eu", AsyncMock(), "", data)
        self.client = TestClient(TestServer(DreameApi(self.dev, 0, "", "", data).app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def floor(self, curr):
        (self.root / "9").write_text(json.dumps({"curr_id": curr, "mapstr": [
            {"id": 1, "name": "Oben", "map": frame(3, 5, {})},
            {"id": 0, "name": "Unten", "map": frame(1, 9, {})}]}))
        os.utime(self.root / "9", ns=(curr, curr))

    def live(self, name, stamp, curid="1", **kw):
        text = frame(SESSION, 36, {"curid": curid, "n": stamp}, **kw)
        (self.root / name).write_text(text)
        os.utime(self.root / name, ns=(stamp, stamp))
        return text

    def test_newest_of_active_floor(self):
        self.assertEqual(live_map(self.root), "")
        old = self.live("0", 10)
        self.assertEqual(live_map(self.root), old)
        new = self.live("1", 20)
        self.assertEqual(live_map(self.root), new)
        self.live("1", 30, curid="3")               # gehoert zur anderen Etage
        self.assertEqual(live_map(self.root), old)
        self.floor(3)
        self.assertNotEqual(live_map(self.root), old)
        self.floor(1)
        self.live("0", 40, kind=b"P")               # kein vollstaendiger Frame
        self.assertEqual(live_map(self.root), "")
        (self.root / "0").write_text("kaputt")
        self.assertEqual(live_map(self.root), "")

    async def request(self, out):
        self.dev.send = AsyncMock(return_value={"siid": 6, "aiid": 1, "code": 0, "out": copy.deepcopy(out)})
        body = {"data": {"method": "action", "params": {"siid": 6, "aiid": 1, "in": []}}}
        resp = await self.client.post("/dreame-iot-com-192/device/sendCommand", json=body)
        return {i["piid"]: i["value"] for i in (await resp.json())["data"]["result"]["out"]}

    async def test_robot_reference_is_untouched(self):
        self.live("0", 10)
        path = "ali_dreame/u/1/0"
        for piid, value in ((13, f"1,{path}"), (13, f"1,{path},key"), (3, path), (13, "0,BLOB")):
            with self.subTest(value=value):
                out = await self.request([{"piid": 1, "value": ""}, {"piid": piid, "value": value}])
                self.assertEqual((out[1], out[piid]), ("", value))
        self.assertEqual((await self.request([{"piid": 1, "value": "DIREKT"}]))[1], "DIREKT")

    async def test_fallbacks(self):
        empty = [{"piid": 1, "value": ""}, {"piid": 3, "value": ""}]
        # ohne echte Live-Karte: gespeicherte Karte mit ihrer Karten-ID
        raw = zlib.decompress(base64.b64decode((await self.request(empty))[1]))
        self.assertEqual(raw[0:2], (1).to_bytes(2, "little"))
        # mit Live-Karte: diese, Sitzungs-ID unveraendert
        text = self.live("0", 10)
        self.assertEqual((await self.request(empty))[1], text)
        # Verweis auf eine fehlende Datei zaehlt nicht
        missing = [{"piid": 1, "value": ""}, {"piid": 13, "value": "1,ali_dreame/u/1/7"}]
        self.assertEqual((await self.request(missing))[1], text)


if __name__ == "__main__":
    unittest.main()
