"""Mehrere Etagen: curr_id bezeichnet die Karten-ID im Frame-Header."""
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import zlib

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from api import DreameApi
from device import Device
from maps import active_map, load_map_list, parse_map_list
from web import Web


def blob(map_id, room):
    raw = bytearray(27)
    raw[0:2] = map_id.to_bytes(2, "little")
    raw[19:21] = (4).to_bytes(2, "little")
    raw[21:23] = (3).to_bytes(2, "little")
    return base64.b64encode(zlib.compress(bytes(raw) + bytes([room] * 12) + b"{}")).decode()


def listing(curr):
    # Wie beim echten Geraet: Listen-ID 1 gehoert zu Header-ID 3.
    return {"curr_id": curr, "mapstr": [
        {"id": 1, "name": "Oben", "map": blob(3, 5)},
        {"id": 0, "name": "Erdgeschoss ", "map": blob(1, 9)},
    ]}


class FloorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.file = self.data / "uploads/ali_dreame/u/1/9"
        self.file.parent.mkdir(parents=True)
        self.sent = []

        async def publish(topic, payload):
            self.sent.append(payload)
            return 0

        self.dev = Device("1", "u", "m", "eu", publish, "", self.data)

    def store(self, curr, stamp=1):
        self.file.write_text(json.dumps(listing(curr)))
        os.utime(self.file, ns=(stamp, stamp))

    def test_curr_id_is_header_id(self):
        active = [m["name"] for m in parse_map_list(listing(1)) if m["active"]]
        self.assertEqual(active, ["Erdgeschoss"])
        active = [m["name"] for m in parse_map_list(listing(3)) if m["active"]]
        self.assertEqual(active, ["Oben"])

    def test_unknown_curr_id_uses_first_map(self):
        for curr in (None, 99):
            self.assertEqual([m["active"] for m in parse_map_list(listing(curr))], [True, False])

    def test_broken_lists(self):
        for data in (None, [], {}, {"mapstr": None}, {"mapstr": [None, {"map": "x"}, {}]}):
            self.assertEqual(parse_map_list(data), [])
        self.assertEqual(load_map_list(self.data / "fehlt"), [])

    def test_floor_change_is_noticed(self):
        self.store(1, 1)
        self.assertEqual(active_map(self.file)["map_id"], 1)
        self.store(3, 2)
        self.assertEqual(active_map(self.file)["map_id"], 3)

    def test_integration_gets_active_floor(self):
        self.store(1)
        raw = zlib.decompress(base64.b64decode(
            DreameApi(self.dev, 0, "", "", self.data)._live_map_blob()))
        self.assertEqual(raw[0:2], (1).to_bytes(2, "little"))
        self.assertEqual(raw[27] >> 2, 9)

    async def test_web_shows_both_floors_and_guards_actions(self):
        self.store(1)
        client = TestClient(TestServer(Web(self.dev, 0, self.data).app))
        await client.start_server()
        self.addAsyncCleanup(client.close)

        async def rooms(query=""):
            data = await (await client.get("/api/rooms" + query)).json()
            return data["map_id"], data["active"], [r["id"] for r in data["rooms"]], len(data["floors"])

        self.assertEqual(await rooms(), (1, True, [9], 2))
        self.assertEqual(await rooms("?map=3"), (3, False, [5], 2))
        self.assertEqual((await client.get("/api/map.png?map=3")).status, 200)
        self.assertEqual((await client.get("/api/map.png?map=77")).status, 404)
        resp = await client.post("/api/rooms/action", json={"action": "clean", "ids": [5], "map_id": 3})
        self.assertFalse((await resp.json())["ok"])
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
