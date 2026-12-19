"""Raum-IDs und Teppich muessen die frame_map-Umkodierung ueberleben."""
import base64
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from api import DreameApi


def convert(pixels):
    raw = bytearray(27)
    raw[19:21] = len(pixels).to_bytes(2, "little")
    raw[21:23] = (1).to_bytes(2, "little")
    blob = base64.b64encode(zlib.compress(bytes(raw) + bytes(pixels) + b"{}")).decode()
    api = DreameApi.__new__(DreameApi)
    api.dev = SimpleNamespace(props={}, map_path="")
    out = zlib.decompress(base64.b64decode(api._as_current_map(blob)))
    return list(out[27:27 + len(pixels)])


class MapRoomTests(unittest.TestCase):
    def test_all_rooms_keep_their_id(self):
        rooms = list(range(1, 61))
        out = convert(rooms)
        self.assertEqual([p >> 2 for p in out], rooms)
        self.assertFalse(any(p & 3 for p in out))

    def test_carpet_keeps_room_and_flag(self):
        rooms = list(range(1, 61))
        out = convert([r | 0x40 for r in rooms])
        self.assertEqual([p >> 2 for p in out], rooms)
        self.assertTrue(all(p & 3 == 3 for p in out))

    def test_special_pixels(self):
        self.assertEqual(
            convert([0, 0x40, 61, 63, 128, 249, 252, 254, 255]),
            [0, 0, 252, 252, 252, 248, 244, 248, 252],
        )


if __name__ == "__main__":
    unittest.main()
