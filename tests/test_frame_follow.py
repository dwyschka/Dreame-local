"""P-Frames schliessen an den zuletzt an die Integration gelieferten Frame an (Issue #12)."""
import base64
import json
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
from frames import FrameTracker, position_only
from maps import decode_frame

SAVED = 24
SESSION = 5


def raw_frame(map_id, frame_id, kind=b"P", w=2, h=2, info=None, pos=(100, 200, -30)):
    head = bytearray(27)
    head[0:2] = map_id.to_bytes(2, "little")
    head[2:4] = frame_id.to_bytes(2, "little")
    head[4:5] = kind
    head[5:7] = pos[0].to_bytes(2, "little", signed=True)
    head[7:9] = pos[1].to_bytes(2, "little", signed=True)
    head[9:11] = pos[2].to_bytes(2, "little", signed=True)
    head[17:19] = (50).to_bytes(2, "little")
    head[19:21] = w.to_bytes(2, "little")
    head[21:23] = h.to_bytes(2, "little")
    tail = json.dumps(info if info is not None else {"tr": "M1,2L3,4", "timestamp_ms": 1700000000000}).encode()
    return bytes(head) + bytes([7] * (w * h)) + tail


def encode(raw):
    return base64.b64encode(zlib.compress(raw)).decode()


def u16(raw, off):
    return int.from_bytes(raw[off:off + 2], "little")


class PositionOnlyTests(unittest.TestCase):
    def test_keeps_position_path_and_drops_pixels(self):
        raw = raw_frame(SESSION, 9, info={"tr": "L5,6", "timestamp_ms": 1, "diff": [1, 2]})
        out = position_only(raw, SAVED, 42)
        self.assertEqual((u16(out, 0), u16(out, 2), out[4]), (SAVED, 42, ord("P")))
        self.assertEqual(out[5:11], raw[5:11])
        self.assertEqual((u16(out, 19), u16(out, 21)), (0, 0))
        self.assertEqual(json.loads(out[27:]), {"tr": "L5,6", "timestamp_ms": 1})


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.t = FrameTracker()

    def test_live_map_is_untouched(self):
        raw = raw_frame(SESSION, 3)
        self.assertIs(self.t.forward(raw, 0), raw)
        self.assertEqual((self.t.map_id, self.t.frame_id), (SESSION, 3))

    def test_unknown_state_only_rewrites_map_id(self):
        out = self.t.forward(raw_frame(SESSION, 3), SAVED)
        self.assertEqual((u16(out, 0), u16(out, 2), u16(out, 19)), (SAVED, 3, 2))

    def test_matching_successor_keeps_pixels(self):
        self.t.note(raw_frame(SAVED, 10, kind=b"I"))
        out = self.t.forward(raw_frame(SESSION, 11), SAVED)
        self.assertEqual((u16(out, 0), u16(out, 2), u16(out, 19)), (SAVED, 11, 2))

    def test_gap_becomes_consecutive_position_updates(self):
        # Integration hat die gespeicherte Karte mit Frame 10, der Roboter
        # ist bei Frame 57: ohne Anpassung verwirft sie jeden P-Frame.
        self.t.note(raw_frame(SAVED, 10, kind=b"I"))
        ids = []
        for robot_id in (57, 58, 60):
            out = self.t.forward(raw_frame(SESSION, robot_id, pos=(robot_id, 1, 0)), SAVED)
            ids.append(u16(out, 2))
            self.assertEqual(u16(out, 0), SAVED)
            self.assertEqual(u16(out, 5), robot_id)
        self.assertEqual(ids, [11, 12, 13])

    def test_follows_robot_iframe_with_session_id(self):
        # Antwortet der Roboter selbst mit seiner Live-Karte (Sitzungs-ID),
        # muessen die P-Frames diese Map-ID tragen, nicht die gespeicherte.
        self.t.note(raw_frame(SESSION, 4, kind=b"I"))
        out = self.t.forward(raw_frame(SESSION, 5), SAVED)
        self.assertEqual((u16(out, 0), u16(out, 2), u16(out, 19)), (SESSION, 5, 0))

    def test_frame_id_wraps(self):
        self.t.note(raw_frame(SAVED, 0xFFFF, kind=b"I"))
        self.assertEqual(u16(self.t.forward(raw_frame(SESSION, 3), SAVED), 2), 1)

    def test_note_result_and_undecodable(self):
        self.t.note_result({"out": [{"piid": 13, "value": "0," + encode(raw_frame(SAVED, 8, kind=b"I"))}]})
        self.assertEqual(self.t.frame_id, 8)
        self.t.note_result({"out": [{"piid": 1, "value": encode(raw_frame(SAVED, 9, kind=b"I"))}]})
        self.assertEqual(self.t.frame_id, 9)
        self.t.note_text("garbage,key")
        self.t.note_text(json.dumps({"mapstr": []}))
        self.assertEqual((self.t.map_id, self.t.frame_id), (SAVED, 9))


class ApiNotesFramesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = Path(tmp.name)
        self.root = data / "uploads/ali_dreame/u/1"
        self.root.mkdir(parents=True)
        saved = encode(raw_frame(SAVED, 0, kind=b"I", w=4, h=3, info={}))
        (self.root / "9").write_text(json.dumps({"curr_id": SAVED, "mapstr": [{"id": 0, "name": "", "map": saved}]}))
        self.dev = Device("1", "u", "m", "eu", AsyncMock(), "", data)
        self.dev.props["6.1"] = encode(raw_frame(SESSION, 33))
        self.client = TestClient(TestServer(DreameApi(self.dev, 0, "", "", data).app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_props_iframe_then_robot_p_frames_follow(self):
        resp = await self.client.post("/dreame-user-iot/iotstatus/props", json={"keys": ["6.1"]})
        served = decode_frame((await resp.json())["data"][0]["value"])
        self.assertEqual((u16(served, 0), u16(served, 2)), (SAVED, 33))
        self.assertEqual((self.dev.frames.map_id, self.dev.frames.frame_id), (SAVED, 33))
        out = self.dev.frames.forward(raw_frame(SESSION, 40), SAVED)
        self.assertEqual((u16(out, 0), u16(out, 2)), (SAVED, 34))

    async def test_downloaded_robot_file_is_noted(self):
        (self.root / "0").write_text(encode(raw_frame(SESSION, 12, kind=b"I")))
        resp = await self.client.get("/files/ali_dreame/u/1/0?Expires=1")
        self.assertEqual(resp.status, 200)
        self.assertEqual((self.dev.frames.map_id, self.dev.frames.frame_id), (SESSION, 12))


if __name__ == "__main__":
    unittest.main()
