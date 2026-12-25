"""Konvertierung von Dreame-Kartenframes in das ValetudoMap-v2-Format (PNG + zTXt).

Dreame kodiert Karten als 27-Byte-Header + Raster (Zeile 0 = unten, Koordinaten
in mm, Winkel 0° = rechts gegen den Uhrzeigersinn) + JSON-Anhang. Valetudo
erwartet ein PNG mit einem ``zTXt``-Chunk namens ``ValetudoMap`` (zlib-komprimiertes
JSON): Raster mit y = 0 oben, ``compressedPixels`` als horizontale Runs
``[x, y, count, ...]``, Entitaeten (Pfad, Roboter, Station, Sperrzonen) in cm
ab der linken oberen Kartenecke und Winkel 0° = oben im Uhrzeigersinn.
"""
from __future__ import annotations

import base64
import binascii
import json
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from maps import HEADER, PATH_TOKEN, active_map, decode_frame, live_map

INVALID_COORD = 32767
MIN_INVALID_COORD = -32768

_PALETTE: tuple[tuple[int, int, int], ...] = (
    (76, 120, 168),
    (245, 133, 24),
    (84, 162, 75),
    (178, 121, 162),
    (114, 183, 178),
    (228, 87, 86),
    (157, 117, 93),
    (186, 176, 172),
)
_COLOR_BG = (26, 30, 36)
_COLOR_FLOOR = (110, 126, 148)
_COLOR_WALL = (225, 232, 240)

# Standard-Raumtypen aus Dreames seg_inf (type != 0 hat keinen eigenen name-String)
SEGMENT_TYPE_NAMES: dict[str, dict[int, str]] = {
    "de": {
        1: "Wohnzimmer",
        2: "Schlafzimmer",
        3: "Arbeitszimmer",
        4: "Küche",
        5: "Esszimmer",
        6: "Bad",
        7: "Balkon",
        8: "Flur",
        9: "Hauswirtschaftsraum",
        10: "Ankleide",
        11: "Konferenzraum",
        12: "Büro",
        13: "Fitnessraum",
        14: "Freizeitbereich",
        15: "Gästezimmer",
    },
    "en": {
        1: "Living Room",
        2: "Bedroom",
        3: "Study",
        4: "Kitchen",
        5: "Dining Hall",
        6: "Bathroom",
        7: "Balcony",
        8: "Corridor",
        9: "Utility Room",
        10: "Closet",
        11: "Meeting Room",
        12: "Office",
        13: "Fitness Area",
        14: "Recreation Area",
        15: "Secondary Bedroom",
    },
}


@dataclass(frozen=True)
class MapGeometry:
    """Koordinatenbezug der aktuellen Karte fuer Hin- und Rueckrechnung."""

    map_id: int
    width: int
    height: int
    grid_mm: int
    origin_x_mm: int
    origin_y_mm: int

    @property
    def pixel_size_cm(self) -> int:
        return max(1, self.grid_mm // 10)

    @property
    def origin_top_y_mm(self) -> int:
        return self.origin_y_mm + self.height * self.grid_mm

    def mm_to_cm(self, x_mm: float, y_mm: float) -> tuple[int, int]:
        """Dreame-mm (y nach oben) -> Valetudo-cm ab oben links (y nach unten)."""
        return (
            int(round((x_mm - self.origin_x_mm) / 10.0)),
            int(round((self.origin_top_y_mm - y_mm) / 10.0)),
        )

    def cm_to_mm(self, x_cm: float, y_cm: float) -> tuple[int, int]:
        """Valetudo-cm ab oben links (y nach unten) -> Dreame-mm (y nach oben)."""
        return (
            int(round(self.origin_x_mm + x_cm * 10.0)),
            int(round(self.origin_top_y_mm - y_cm * 10.0)),
        )

    def zone_cm_to_dreame_mm(self, points: dict[str, Any]) -> list[int] | None:
        """Valetudo-Zone ``{pA, pB, pC, pD}`` (cm) -> Dreame ``[x0, y0, x1, y1]`` (mm)."""
        xs: list[float] = []
        ys: list[float] = []
        for corner in ("pA", "pB", "pC", "pD"):
            pt = points.get(corner)
            if not isinstance(pt, dict):
                return None
            try:
                xs.append(float(pt["x"]))
                ys.append(float(pt["y"]))
            except (KeyError, TypeError, ValueError):
                return None
        left_cm, right_cm = min(xs), max(xs)
        top_cm, bottom_cm = min(ys), max(ys)
        # In Dreame zeigt y nach oben: bottom_cm ergibt das kleinere y0, top_cm y1.
        x0, y0 = self.cm_to_mm(left_cm, bottom_cm)
        x1, y1 = self.cm_to_mm(right_cm, top_cm)
        return [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]


def dreame_angle_to_valetudo(angle: int) -> int:
    """Dreame-Winkel (0° = rechts, gegen Uhrzeigersinn) -> Valetudo (0° = oben, im Uhrzeigersinn)."""
    return (450 - (int(angle) % 360)) % 360


def _valid_coord(x: int, y: int) -> bool:
    return x not in (INVALID_COORD, MIN_INVALID_COORD) and y not in (INVALID_COORD, MIN_INVALID_COORD)


def _decode_room_name(raw_name: Any) -> str:
    if not isinstance(raw_name, str) or not raw_name.strip():
        return ""
    text = raw_name.strip()
    if len(text) % 4 == 0:
        try:
            decoded = base64.b64decode(text, validate=True).decode("utf-8").strip()
            if decoded and all(ch.isprintable() for ch in decoded):
                return decoded
        except Exception:
            pass
    return text if all(ch.isprintable() for ch in text) else ""


def extract_room_names(
    info: dict[str, Any],
    overrides: dict[str, str] | None = None,
    *,
    language: str = "de",
) -> dict[str, str]:
    """Raumnamen aus ``seg_inf`` (base64 + Standard-Typen) plus lokalen Ueberschreibungen."""
    type_names = SEGMENT_TYPE_NAMES.get(language.lower(), SEGMENT_TYPE_NAMES["en"])
    names: dict[str, str] = {}
    seg_inf = info.get("seg_inf")
    if isinstance(seg_inf, dict):
        for sid, meta in seg_inf.items():
            if not isinstance(meta, dict):
                continue
            name = _decode_room_name(meta.get("name"))
            if not name:
                rtype = meta.get("type")
                if isinstance(rtype, int) and rtype in type_names:
                    name = type_names[rtype]
                    idx = meta.get("index")
                    if isinstance(idx, int) and idx > 0:
                        name = f"{name} {idx}"
            if name:
                names[str(sid)] = name
    if overrides:
        for sid, name in overrides.items():
            cleaned = str(name).strip()
            if cleaned:
                names[str(sid)] = cleaned
    return names


def decode_map_frame(blob: str) -> tuple[bytes, int, int, dict[str, Any]] | None:
    """Einzelnen Dreame-Kartenblob dekodieren -> ``(raw, width, height, info)``."""
    if not isinstance(blob, str) or not blob.strip():
        return None
    try:
        raw = decode_frame(blob)
    except ValueError:
        return None
    width = int.from_bytes(raw[19:21], "little")
    height = int.from_bytes(raw[21:23], "little")
    image_end = HEADER + width * height
    if width <= 0 or height <= 0 or len(raw) < image_end:
        return None
    try:
        info = json.loads(raw[image_end:].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        info = {}
    if not isinstance(info, dict):
        info = {}
    return raw, width, height, info


def load_active_map_with_saved(
    upload_dir: Path,
    live_prop: str | None = None,
) -> tuple[
    tuple[bytes, int, int, dict[str, Any]] | None,
    tuple[bytes, int, int, dict[str, Any]] | None,
]:
    """Aktive Karte und zugehoerige gespeicherte Karte (Metadaten-Fallback) laden.

    Live-Karten (Upload 0/1) enthalten oft weder ``seg_inf`` (Raumnamen) noch
    ``vw`` (Sperrzonen) oder eine gueltige Stationsposition im Header. Diese
    Felder liegen in der gespeicherten Karte (Upload 9) im selben
    Roboter-Koordinatensystem (mm) und werden beim Bauen der ValetudoMap
    ergaenzt.
    """
    saved: tuple[bytes, int, int, dict[str, Any]] | None = None
    best_saved: tuple[float, tuple[bytes, int, int, dict[str, Any]]] | None = None
    current = active_map(upload_dir / "9")
    if current:
        decoded = decode_map_frame(current["blob"])
        if decoded:
            try:
                mtime = (upload_dir / "9").stat().st_mtime
            except OSError:
                mtime = 0.0
            best_saved = (mtime, decoded)

    frame_path = upload_dir / "9.frame"
    if frame_path.is_file():
        try:
            decoded = decode_map_frame(frame_path.read_text(errors="replace"))
            mtime = frame_path.stat().st_mtime
            if decoded and (best_saved is None or mtime > best_saved[0]):
                best_saved = (mtime, decoded)
        except OSError:
            pass

    if best_saved is not None:
        saved = best_saved[1]

    live = live_map(upload_dir)
    if live:
        decoded = decode_map_frame(live)
        if decoded:
            return decoded, saved

    if saved is not None:
        return saved, None

    if live_prop:
        return decode_map_frame(live_prop), None
    return None, None


def load_active_map(
    upload_dir: Path,
    live_prop: str | None = None,
) -> tuple[bytes, int, int, dict[str, Any]] | None:
    """Aktive Dreame-Karte laden: Live-Upload (0/1) > neuere aus (9, 9.frame) > 6.1."""
    active, _saved = load_active_map_with_saved(upload_dir, live_prop)
    return active


def _classify_pixel(value: int, frame_map: bool) -> str | int | None:
    """Pixelwert -> ``'floor'``, ``'wall'``, Segment-ID (int) oder ``None``."""
    if value == 0:
        return None
    if frame_map:
        seg = value >> 2
        if seg == 61:  # UNKNOWN (244)
            return None
        if seg == 63:  # WALL (252..255)
            return "wall"
        if seg == 62:  # FLOOR (248..251)
            return "floor"
        if 1 <= seg <= 60:
            return seg
        return None
    # Gespeicherte Karte (fsm != 1)
    if value < 0x80:
        seg = value & 0x3F
        if 1 <= seg <= 60:
            return seg
        if seg >= 61:
            return "wall"
        return None
    if 100 < value < 200 or value in (128, 251, 255):
        return "wall"
    if value in (249, 250, 253, 254):
        return "floor"
    return None


def _parse_path_segments(raw_path: str, geom: MapGeometry, max_points: int = 20000) -> list[list[int]]:
    """Dreame-Pfadstring (``M/S/W/l/L``) -> Liste von Valetudo-Pfadsegmenten ``[x0, y0, ...]``."""
    if not raw_path:
        return []
    segments: list[list[int]] = []
    current_seg: list[int] = []
    pos = (0, 0)

    for match in PATH_TOKEN.finditer(raw_path):
        op = match.group(1)
        x = int(match.group(2))
        y = int(match.group(3))
        if op == "L":
            pos = (pos[0] + x, pos[1] + y)
        else:
            pos = (x, y)
            # S (Saugen), W (Saugen+Wischen) und M (Wischen) starten jeweils
            # ein neues Pfadsegment – nie per gerader Linie mit dem alten verbinden.
            if op in ("M", "S", "W") and current_seg:
                if len(current_seg) >= 4:
                    segments.append(current_seg)
                current_seg = []
        cx, cy = geom.mm_to_cm(pos[0], pos[1])
        if len(current_seg) >= 2 and current_seg[-2] == cx and current_seg[-1] == cy:
            continue
        current_seg.extend((cx, cy))

    if len(current_seg) >= 2:
        segments.append(current_seg)

    # Zu lange Spur: die aeltesten Punkte weglassen, nie die neuesten.
    excess = sum(len(seg) for seg in segments) // 2 - max_points
    while excess > 0 and segments:
        points = len(segments[0]) // 2
        if points <= excess:
            segments.pop(0)
        else:
            segments[0] = segments[0][excess * 2 :]
        excess -= points
    return segments


def _build_layer(
    kind: str,
    runs: list[int],
    pixel_size: int,
    meta_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    min_x = 1 << 30
    max_x = -1
    min_y = 1 << 30
    max_y = -1
    sum_x = 0
    sum_y = 0
    count = 0
    for i in range(0, len(runs), 3):
        rx, ry, rlen = runs[i], runs[i + 1], runs[i + 2]
        end_x = rx + rlen - 1
        if rx < min_x:
            min_x = rx
        if end_x > max_x:
            max_x = end_x
        if ry < min_y:
            min_y = ry
        if ry > max_y:
            max_y = ry
        # Arithmetische Reihe fuer sum_x ueber rx..end_x
        sum_x += rlen * (rx + end_x) // 2
        sum_y += ry * rlen
        count += rlen
    meta: dict[str, Any] = {"area": count * pixel_size * pixel_size}
    if meta_extra:
        meta.update(meta_extra)
    return {
        "__class": "MapLayer",
        "metaData": meta,
        "type": kind,
        "pixels": [],
        "dimensions": {
            "x": {
                "min": min_x,
                "max": max_x,
                "mid": (min_x + max_x) // 2,
                "avg": sum_x // count if count else 0,
            },
            "y": {
                "min": min_y,
                "max": max_y,
                "mid": (min_y + max_y) // 2,
                "avg": sum_y // count if count else 0,
            },
            "pixelCount": count,
        },
        "compressedPixels": runs,
    }


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack("!I", len(data))
        + tag
        + data
        + struct.pack("!I", binascii.crc32(tag + data) & 0xFFFFFFFF)
    )


def _render_png_with_ztxt(
    pixels: bytes,
    width: int,
    height: int,
    frame_map: bool,
    valetudo_map: dict[str, Any],
) -> bytes:
    """Kompaktes 1:1-RGB-PNG mit eingebettetem ``zTXt``-Chunk ``ValetudoMap``."""
    rows = bytearray()
    for vy in range(height):
        raw_y = height - 1 - vy
        row_start = raw_y * width
        rows.append(0)  # PNG-Filter: None
        for x in range(width):
            kind = _classify_pixel(pixels[row_start + x], frame_map)
            if kind is None:
                rows.extend(_COLOR_BG)
            elif kind == "wall":
                rows.extend(_COLOR_WALL)
            elif kind == "floor":
                rows.extend(_COLOR_FLOOR)
            else:
                rows.extend(_PALETTE[(kind - 1) % len(_PALETTE)])

    payload_json = json.dumps(valetudo_map, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ztxt = b"ValetudoMap\x00\x00" + zlib.compress(payload_json, 6)

    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + _png_chunk(b"zTXt", ztxt)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows), 6))
        + _png_chunk(b"IEND", b"")
    )


def build_valetudo_map(
    raw: bytes,
    width: int,
    height: int,
    info: dict[str, Any],
    *,
    live_blob: str | None = None,
    map_path: str = "",
    room_name_overrides: dict[str, str] | None = None,
    saved_raw: bytes | None = None,
    saved_info: dict[str, Any] | None = None,
    language: str = "de",
) -> tuple[dict[str, Any], bytes, dict[str, str], MapGeometry]:
    """Dreame-Kartenframe -> ``(valetudo_json, png_bytes, segments_dict, geometry)``."""
    map_id = int.from_bytes(raw[0:2], "little")
    grid_mm = int.from_bytes(raw[17:19], "little") or 50
    origin_raw = info.get("origin")
    if isinstance(origin_raw, list) and len(origin_raw) >= 2:
        origin_x_mm = int(origin_raw[0])
        origin_y_mm = int(origin_raw[1])
    else:
        origin_x_mm = int.from_bytes(raw[23:25], "little", signed=True)
        origin_y_mm = int.from_bytes(raw[25:27], "little", signed=True)

    geom = MapGeometry(
        map_id=map_id,
        width=width,
        height=height,
        grid_mm=grid_mm,
        origin_x_mm=origin_x_mm,
        origin_y_mm=origin_y_mm,
    )
    pixel_size = geom.pixel_size_cm
    frame_map = bool(info.get("fsm") == 1)
    pixels = raw[HEADER : HEADER + width * height]

    # Geloeschte/versteckte Raeume (delsr) ausblenden.
    hidden_segs: set[int] = set()
    for src in (info, saved_info):
        if isinstance(src, dict) and isinstance(src.get("delsr"), list):
            for sid in src["delsr"]:
                try:
                    hidden_segs.add(int(sid))
                except (TypeError, ValueError):
                    pass

    # Horizontale RLE-Runs je Layer (y = 0 oben).
    layer_runs: dict[str | int, list[int]] = {}
    for vy in range(height):
        raw_y = height - 1 - vy
        row_start = raw_y * width
        x = 0
        while x < width:
            kind = _classify_pixel(pixels[row_start + x], frame_map)
            if isinstance(kind, int) and kind in hidden_segs:
                kind = None
            if kind is None:
                x += 1
                continue
            start_x = x
            x += 1
            while x < width:
                nxt = _classify_pixel(pixels[row_start + x], frame_map)
                if isinstance(nxt, int) and nxt in hidden_segs:
                    nxt = None
                if nxt != kind:
                    break
                x += 1
            layer_runs.setdefault(kind, []).extend((start_x, vy, x - start_x))

    # Raumnamen: gespeicherte Karte als Fallback, wenn Live-Karte kein seg_inf hat.
    merged_names = extract_room_names(saved_info or {}, language=language)
    merged_names.update(extract_room_names(info, room_name_overrides, language=language))
    names = merged_names
    layers: list[dict[str, Any]] = []
    segments: dict[str, str] = {}

    if "floor" in layer_runs:
        layers.append(_build_layer("floor", layer_runs["floor"], pixel_size))

    for seg_id in sorted(k for k in layer_runs if isinstance(k, int)):
        sid = str(seg_id)
        name = names.get(sid, "")
        meta_extra: dict[str, Any] = {"segmentId": sid, "active": False}
        if name:
            meta_extra["name"] = name
        layers.append(_build_layer("segment", layer_runs[seg_id], pixel_size, meta_extra))
        segments[sid] = name or sid

    if "wall" in layer_runs:
        layers.append(_build_layer("wall", layer_runs["wall"], pixel_size))

    # Entitaeten: Pfad, Station, Roboter, virtuelle Waende / Sperrzonen.
    entities: list[dict[str, Any]] = []

    # Roboterposition & optionales Live-Pfadsegment aus Live-Frame (6.1) lesen.
    robot_x = int.from_bytes(raw[5:7], "little", signed=True)
    robot_y = int.from_bytes(raw[7:9], "little", signed=True)
    robot_a = int.from_bytes(raw[9:11], "little", signed=True)
    live_tr = ""
    if live_blob:
        try:
            lraw = decode_frame(live_blob)
            lx = int.from_bytes(lraw[5:7], "little", signed=True)
            ly = int.from_bytes(lraw[7:9], "little", signed=True)
            la = int.from_bytes(lraw[9:11], "little", signed=True)
            if _valid_coord(lx, ly):
                robot_x, robot_y, robot_a = lx, ly, la
            lw = int.from_bytes(lraw[19:21], "little")
            lh = int.from_bytes(lraw[21:23], "little")
            if len(lraw) > HEADER + lw * lh:
                linfo = json.loads(lraw[HEADER + lw * lh :].decode("utf-8"))
                if isinstance(linfo, dict) and isinstance(linfo.get("tr"), str):
                    live_tr = linfo["tr"]
        except (ValueError, UnicodeDecodeError):
            pass

    raw_tr = map_path or (info.get("tr") if isinstance(info.get("tr"), str) else "")
    if live_tr and not raw_tr.endswith(live_tr):
        raw_tr = raw_tr + live_tr
    for pts in _parse_path_segments(raw_tr, geom):
        entities.append({
            "__class": "PathMapEntity",
            "type": "path",
            "points": pts,
            "metaData": {},
        })

    charger_x = int.from_bytes(raw[11:13], "little", signed=True)
    charger_y = int.from_bytes(raw[13:15], "little", signed=True)
    charger_a = int.from_bytes(raw[15:17], "little", signed=True)
    if not _valid_coord(charger_x, charger_y) and saved_raw is not None and len(saved_raw) >= HEADER:
        charger_x = int.from_bytes(saved_raw[11:13], "little", signed=True)
        charger_y = int.from_bytes(saved_raw[13:15], "little", signed=True)
        charger_a = int.from_bytes(saved_raw[15:17], "little", signed=True)
    if _valid_coord(charger_x, charger_y):
        cx, cy = geom.mm_to_cm(charger_x, charger_y)
        entities.append({
            "__class": "PointMapEntity",
            "type": "charger_location",
            "points": [cx, cy],
            "metaData": {"angle": dreame_angle_to_valetudo(charger_a)},
        })

    if _valid_coord(robot_x, robot_y):
        rx, ry = geom.mm_to_cm(robot_x, robot_y)
        entities.append({
            "__class": "PointMapEntity",
            "type": "robot_position",
            "points": [rx, ry],
            "metaData": {"angle": dreame_angle_to_valetudo(robot_a)},
        })

    vw = info.get("vw")
    if not isinstance(vw, dict) and isinstance(saved_info, dict):
        vw = saved_info.get("vw")
    if isinstance(vw, dict):
        for line in vw.get("line") or []:
            if isinstance(line, list) and len(line) >= 4:
                x0, y0 = geom.mm_to_cm(line[0], line[1])
                x1, y1 = geom.mm_to_cm(line[2], line[3])
                entities.append({
                    "__class": "LineMapEntity",
                    "type": "virtual_wall",
                    "points": [x0, y0, x1, y1],
                    "metaData": {},
                })
        for key, etype in (("rect", "no_go_area"), ("mop", "no_mop_area")):
            for area in vw.get(key) or []:
                if isinstance(area, list) and len(area) >= 4:
                    x0, y0 = geom.mm_to_cm(area[0], area[1])
                    x1, y1 = geom.mm_to_cm(area[2], area[3])
                    lx, rx = min(x0, x1), max(x0, x1)
                    ty, by = min(y0, y1), max(y0, y1)
                    entities.append({
                        "__class": "PolygonMapEntity",
                        "type": etype,
                        "points": [lx, ty, rx, ty, rx, by, lx, by],
                        "metaData": {},
                    })

    valetudo_map: dict[str, Any] = {
        "__class": "ValetudoMap",
        "metaData": {"version": 2},
        "size": {"x": width * pixel_size, "y": height * pixel_size},
        "pixelSize": pixel_size,
        "layers": layers,
        "entities": entities,
    }
    png_bytes = _render_png_with_ztxt(pixels, width, height, frame_map, valetudo_map)
    return valetudo_map, png_bytes, segments, geom
