"""Unit tests for Dreame -> ValetudoMap v2 (PNG + zTXt) conversion."""
import base64
import binascii
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from maps import trim_path
from valetudo_map import (
    MapGeometry,
    _parse_path_segments,
    build_valetudo_map,
    decode_map_frame,
    dreame_angle_to_valetudo,
    extract_room_names,
    load_active_map,
)


def make_frame(
    pixels: list[int],
    width: int,
    height: int,
    *,
    map_id: int = 24,
    frame_id: int = 1,
    frame_type: bytes = b"I",
    robot: tuple[int, int, int] = (500, 200, 90),
    charger: tuple[int, int, int] = (0, 0, 0),
    grid: int = 50,
    left: int = -1000,
    top: int = -500,
    info: dict | None = None,
) -> tuple[bytes, str]:
    raw = bytearray(27)
    raw[0:2] = map_id.to_bytes(2, "little")
    raw[2:4] = frame_id.to_bytes(2, "little")
    raw[4:5] = frame_type
    raw[5:7] = robot[0].to_bytes(2, "little", signed=True)
    raw[7:9] = robot[1].to_bytes(2, "little", signed=True)
    raw[9:11] = robot[2].to_bytes(2, "little", signed=True)
    raw[11:13] = charger[0].to_bytes(2, "little", signed=True)
    raw[13:15] = charger[1].to_bytes(2, "little", signed=True)
    raw[15:17] = charger[2].to_bytes(2, "little", signed=True)
    raw[17:19] = grid.to_bytes(2, "little")
    raw[19:21] = width.to_bytes(2, "little")
    raw[21:23] = height.to_bytes(2, "little")
    raw[23:25] = left.to_bytes(2, "little", signed=True)
    raw[25:27] = top.to_bytes(2, "little", signed=True)
    payload = bytes(raw) + bytes(pixels) + json.dumps(info or {}).encode("utf-8")
    blob = base64.b64encode(zlib.compress(payload)).decode("ascii")
    return payload, blob


def parse_png_chunks(png: bytes) -> list[tuple[bytes, bytes]]:
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    pos = 8
    chunks = []
    while pos < len(png):
        length = struct.unpack("!I", png[pos : pos + 4])[0]
        tag = png[pos + 4 : pos + 8]
        data = png[pos + 8 : pos + 8 + length]
        crc = struct.unpack("!I", png[pos + 8 + length : pos + 12 + length])[0]
        assert crc == (binascii.crc32(tag + data) & 0xFFFFFFFF), f"CRC mismatch on {tag}"
        chunks.append((tag, data))
        pos += 12 + length
    return chunks


class ValetudoMapTests(unittest.TestCase):
    def test_angle_conversion(self):
        self.assertEqual(dreame_angle_to_valetudo(0), 90)
        self.assertEqual(dreame_angle_to_valetudo(90), 0)
        self.assertEqual(dreame_angle_to_valetudo(180), 270)
        self.assertEqual(dreame_angle_to_valetudo(-90), 180)
        self.assertEqual(dreame_angle_to_valetudo(270), 180)

    def test_coordinate_and_zone_roundtrip(self):
        geom = MapGeometry(
            map_id=24, width=100, height=80, grid_mm=50, origin_x_mm=-1000, origin_y_mm=-500
        )
        # origin_top_y_mm = -500 + 80 * 50 = 3500
        self.assertEqual(geom.origin_top_y_mm, 3500)
        cx, cy = geom.mm_to_cm(500, 1500)
        self.assertEqual((cx, cy), (150, 200))
        self.assertEqual(geom.cm_to_mm(cx, cy), (500, 1500))

        # Zone corners in arbitrary order -> Dreame [min_x, min_y, max_x, max_y]
        points = {
            "pA": {"x": 200, "y": 50},
            "pB": {"x": 100, "y": 50},
            "pC": {"x": 100, "y": 150},
            "pD": {"x": 200, "y": 150},
        }
        self.assertEqual(geom.zone_cm_to_dreame_mm(points), [0, 2000, 1000, 3000])

    def test_saved_map_layers_rle_png_ztxt_and_entities(self):
        # 4x3 grid: raw_y=0 (bottom -> vy=2), raw_y=1 (mid -> vy=1), raw_y=2 (top -> vy=0)
        # Room 1 (with carpet flag 0x41 on one cell), Room 2, wall 255, floor 254, empty 0
        pixels = [
            1, 1, 0x41, 255,     # raw_y=0 -> vy=2: room 1 at x=0..2 (len 3), wall at x=3
            2, 2, 254, 0,        # raw_y=1 -> vy=1: room 2 at x=0..1 (len 2), floor at x=2
            255, 255, 255, 255,  # raw_y=2 -> vy=0: wall at x=0..3 (len 4)
        ]
        living = base64.b64encode("Wohnzimmer".encode("utf-8")).decode("ascii")
        info = {
            "seg_inf": {"1": {"name": living}, "2": {"name": ""}},
            "tr": "M-1000,-500L100,50L0,50S-800,-400L50,0W-600,-300L50,50",
            "vw": {
                "line": [[-1000, -500, -500, -500]],
                "rect": [[-900, -450, -800, -400]],
                "mop": [[-700, -450, -600, -400]],
            },
        }
        raw, blob = make_frame(
            pixels, 4, 3, robot=(-950, -450, 90), charger=(-1000, -500, 0), info=info
        )
        decoded = decode_map_frame(blob)
        self.assertIsNotNone(decoded)
        vmap, png, segments, _geom = build_valetudo_map(
            *decoded, room_name_overrides={"2": "Flur"}
        )

        # PNG & zTXt verification
        chunks = parse_png_chunks(png)
        tags = [t for t, _ in chunks]
        self.assertEqual(tags[0], b"IHDR")
        self.assertIn(b"zTXt", tags)
        self.assertIn(b"IDAT", tags)
        self.assertEqual(tags[-1], b"IEND")
        ztxt_data = dict(chunks)[b"zTXt"]
        key, rest = ztxt_data.split(b"\x00", 1)
        self.assertEqual(key, b"ValetudoMap")
        self.assertEqual(rest[0], 0)  # deflate method
        embedded = json.loads(zlib.decompress(rest[1:]).decode("utf-8"))
        self.assertEqual(embedded, vmap)

        # Segments & names
        self.assertEqual(segments, {"1": "Wohnzimmer", "2": "Flur"})
        by_type = {
            (l["type"], l["metaData"].get("segmentId")): l for l in vmap["layers"]
        }
        self.assertEqual(by_type[("segment", "1")]["compressedPixels"], [0, 2, 3])
        self.assertEqual(by_type[("segment", "1")]["metaData"]["name"], "Wohnzimmer")
        self.assertEqual(by_type[("segment", "2")]["compressedPixels"], [0, 1, 2])
        self.assertEqual(by_type[("floor", None)]["compressedPixels"], [2, 1, 1])
        self.assertEqual(by_type[("wall", None)]["compressedPixels"], [0, 0, 4, 3, 2, 1])

        # Entities: three separate paths (M, S, W), charger, robot, virtual_wall, no_go_area, no_mop_area
        ent_types = [e["type"] for e in vmap["entities"]]
        self.assertEqual(ent_types.count("path"), 3)
        self.assertIn("charger_location", ent_types)
        self.assertIn("robot_position", ent_types)
        self.assertIn("virtual_wall", ent_types)
        self.assertIn("no_go_area", ent_types)
        self.assertIn("no_mop_area", ent_types)

        robot_ent = next(e for e in vmap["entities"] if e["type"] == "robot_position")
        self.assertEqual(robot_ent["metaData"]["angle"], 0)  # Dreame 90 -> Valetudo 0
        charger_ent = next(e for e in vmap["entities"] if e["type"] == "charger_location")
        self.assertEqual(charger_ent["metaData"]["angle"], 90)  # Dreame 0 -> Valetudo 90

    def test_frame_map_fsm1_and_live_robot_override(self):
        # fsm=1 encoding: room 3 = 3<<2 = 12, floor = 248, wall = 252, unknown = 244
        pixels = [12, 12, 248, 252, 244, 0]
        _, base_blob = make_frame(
            pixels, 3, 2, robot=(32767, 32767, 0), charger=(32767, 32767, 0), info={"fsm": 1}
        )
        _, live_blob = make_frame([], 0, 0, frame_type=b"P", robot=(-900, -450, 180))
        decoded = decode_map_frame(base_blob)
        vmap, _png, segments, _geom = build_valetudo_map(*decoded, live_blob=live_blob)

        self.assertEqual(segments, {"3": "3"})
        # Charger invalid (32767) -> omitted; robot taken from live_blob -> present
        types = [e["type"] for e in vmap["entities"]]
        self.assertNotIn("charger_location", types)
        robot_ent = next(e for e in vmap["entities"] if e["type"] == "robot_position")
        self.assertEqual(robot_ent["metaData"]["angle"], 270)  # Dreame 180 -> Valetudo 270

    def test_extract_room_names_handles_overrides_and_bad_base64(self):
        info = {
            "seg_inf": {
                "1": {"name": base64.b64encode(b"Bad").decode()},
                "2": {"name": "Kueche"},
                "3": {"type": 6, "index": 0},
                "4": {"type": 2, "index": 1},
            }
        }
        names_de = extract_room_names(info, overrides={"1": "Badezimmer"}, language="de")
        self.assertEqual(names_de, {"1": "Badezimmer", "2": "Kueche", "3": "Bad", "4": "Schlafzimmer 1"})
        names_en = extract_room_names(info, overrides={"1": "Badezimmer"}, language="en")
        self.assertEqual(names_en, {"1": "Badezimmer", "2": "Kueche", "3": "Bathroom", "4": "Bedroom 1"})

    def test_load_active_map_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, saved_blob = make_frame([1, 1, 1, 1], 2, 2, map_id=24)
            (root / "9").write_text(json.dumps({"curr_id": 24, "mapstr": [{"map": saved_blob}]}))
            loaded = load_active_map(root)
            self.assertIsNotNone(loaded)
            self.assertEqual(int.from_bytes(loaded[0][0:2], "little"), 24)

            # Live map (0) matching curid=24 takes priority
            _, live_i = make_frame([2, 2, 2, 2], 2, 2, map_id=5, info={"curid": 24})
            (root / "0").write_text(live_i)
            loaded2 = load_active_map(root)
            self.assertIsNotNone(loaded2)
            self.assertEqual(int.from_bytes(loaded2[0][0:2], "little"), 5)

    def test_live_map_inherits_room_names_charger_vw_and_delsr_from_saved(self):
        saved_raw, saved_blob = make_frame(
            [1, 2, 4, 255],
            2,
            2,
            map_id=1,
            charger=(445, -617, 88),
            info={
                "seg_inf": {"1": {"name": base64.b64encode("Flur".encode()).decode()}},
                "delsr": [4],
                "vw": {"line": [[-500, -500, 500, -500]]},
            },
        )
        # Live map has fsm=1, no seg_inf, no vw, invalid charger 32767
        live_raw, live_blob = make_frame(
            [1 << 2, 2 << 2, 4 << 2, 252],
            2,
            2,
            map_id=1,
            robot=(300, -500, 76),
            charger=(32767, 32767, 32767),
            info={"fsm": 1, "curid": 1},
        )
        live_dec = decode_map_frame(live_blob)
        saved_dec = decode_map_frame(saved_blob)
        vmap, _png, segments, _geom = build_valetudo_map(
            *live_dec, saved_raw=saved_dec[0], saved_info=saved_dec[3]
        )
        # Room 4 hidden by delsr, room 1 keeps name from saved seg_inf
        self.assertEqual(segments, {"1": "Flur", "2": "2"})
        ent_types = [e["type"] for e in vmap["entities"]]
        self.assertIn("charger_location", ent_types)
        self.assertIn("robot_position", ent_types)
        self.assertIn("virtual_wall", ent_types)

    def test_long_path_keeps_its_place_and_its_newest_points(self):
        geom = MapGeometry(1, 300, 300, 50, -7000, -7000)

        def points(path: str, **kw) -> list[tuple[int, int]]:
            segs = _parse_path_segments(path, geom, **kw)
            return [(seg[i], seg[i + 1]) for seg in segs for i in range(0, len(seg), 2)]

        steps = "".join(f"L{50 if i // 100 % 2 == 0 else -50},{0 if i % 100 else 50}" for i in range(6000))
        path = "W5000,-6000" + steps
        full = points(path)
        self.assertEqual(len(full), 6001)

        # cut by length: starts at an absolute point, the rest lies exactly where it was
        short = trim_path(path, 30000)
        self.assertLessEqual(len(short), 30000)
        self.assertTrue(short.startswith("W"))
        kept = points(short)
        self.assertGreater(len(kept), 5000)
        self.assertEqual(kept, full[-len(kept):])
        self.assertEqual(trim_path(path, len(path)), path)

        # cut by points: the oldest go, never the newest, across segments too
        self.assertEqual(points(path, max_points=4000), full[-4000:])
        two = "S0,0L50,0L50,0M1000,1000L50,0L50,0"
        self.assertEqual(points(two, max_points=4), points(two)[-4:])
        self.assertEqual(points(two, max_points=3), points(two)[-3:])


if __name__ == "__main__":
    unittest.main()
