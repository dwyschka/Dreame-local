"""Gespeicherte Karten (Upload-Datei 9) lesen und die aktive Etage bestimmen."""
from __future__ import annotations

import base64
import json
import re
import zlib
from pathlib import Path
from typing import Any

HEADER = 27


def decode_frame(text: str) -> bytes:
    """Base64/zlib-Kartenframe entpacken; ValueError bei ungueltigen Daten."""
    text = text.strip().split(",", 1)[0].replace("_", "/").replace("-", "+")
    try:
        raw = zlib.decompress(base64.b64decode(text + "=" * (-len(text) % 4)))
    except Exception as exc:
        raise ValueError("ungueltiger Kartenframe") from exc
    if len(raw) < HEADER:
        raise ValueError("Kartenframe zu kurz")
    return raw


PATH_TOKEN = re.compile(r"([MWSLl])(-?\d+),(-?\d+)")


def trim_path(path: str, max_chars: int) -> str:
    """Spur auf die neuesten Punkte kuerzen, ohne sie zu verschieben.

    ``L`` ist relativ zum vorherigen Punkt. Wer nur vorne abschneidet, verliert
    den absoluten Startpunkt, und der Rest der Spur rutscht an den Ursprung.
    Deshalb beginnt die gekuerzte Spur mit der absoluten Position (und der
    Reinigungsart) an der Schnittstelle.
    """
    if len(path) <= max_chars:
        return path
    cut = len(path) - max_chars + 16  # Platz fuer den neuen Startpunkt
    x = y = 0
    operator = "S"
    for match in PATH_TOKEN.finditer(path):
        if match.start() >= cut:
            return f"{operator}{x},{y}{path[match.start():]}"
        if match.group(1) == "L":
            x += int(match.group(2))
            y += int(match.group(3))
        else:
            x, y = int(match.group(2)), int(match.group(3))
            if match.group(1) in "MWS":
                operator = match.group(1)
    return f"{operator}{x},{y}"


def frame_map_id(raw: bytes) -> int:
    return int.from_bytes(raw[0:2], "little")


def parse_map_list(data: Any) -> list[dict[str, Any]]:
    """Karten der Liste als ``{map_id, name, blob, active}``.

    ``curr_id`` meint die Karten-ID im Frame-Header, nicht das Feld ``id``
    der Listeneintraege (dort steht eine eigene Nummerierung). Fehlt eine
    passende Karte, gilt wie frueher die erste als aktiv.
    """
    if not isinstance(data, dict) or not isinstance(data.get("mapstr"), list):
        return []
    maps = []
    for entry in data["mapstr"]:
        blob = entry.get("map") if isinstance(entry, dict) else None
        if not isinstance(blob, str):
            continue
        try:
            map_id = frame_map_id(decode_frame(blob))
        except ValueError:
            continue
        maps.append({"map_id": map_id, "name": str(entry.get("name") or "").strip(),
                     "blob": blob, "active": False})
    current = str(data.get("curr_id"))
    active = next((m for m in maps if str(m["map_id"]) == current), maps[0] if maps else None)
    if active:
        active["active"] = True
    return maps


_cache: dict[str, tuple[tuple[int, int], list[dict[str, Any]]]] = {}


def load_map_list(path: Path) -> list[dict[str, Any]]:
    """Kartenliste lesen; erneut geparst wird nur nach einem neuen Upload."""
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        cached = _cache.get(str(path))
        if cached and cached[0] == stamp:
            return cached[1]
        maps = parse_map_list(json.loads(path.read_text()))
    except (OSError, ValueError):
        return []
    _cache[str(path)] = (stamp, maps)
    return maps


def active_map(path: Path) -> dict[str, Any] | None:
    return next((m for m in load_map_list(path) if m["active"]), None)


_live_cache: dict[Path, tuple[tuple[int, int], int | None, str]] = {}


def _read_live(path: Path) -> tuple[int | None, str]:
    """``(curid, Dateiinhalt)`` einer Live-Karte; curid None = unbrauchbar."""
    stat = path.stat()
    key = (stat.st_mtime_ns, stat.st_size)
    cached = _live_cache.get(path)
    if cached and cached[0] == key:
        return cached[1], cached[2]
    curid: int | None = None
    text = path.read_text().strip()
    try:
        raw = decode_frame(text)
        size = int.from_bytes(raw[19:21], "little") * int.from_bytes(raw[21:23], "little")
        if raw[4:5] == b"I" and size > 1:
            curid = int(json.loads(raw[27 + size:])["curid"])
    except (ValueError, KeyError, TypeError, IndexError):
        pass
    _live_cache[path] = (key, curid, text)
    return curid, text


def live_map(root: Path) -> str:
    """Neueste echte Live-Karte (Objekt 0/1) der aktiven Etage, sonst "".

    Der Roboter laedt seine I-Frames abwechselnd als 0 und 1 hoch. Ihre
    Header-ID ist eine Sitzungs-ID, dieselbe wie in seinen P-Frames; die
    gespeicherte Karte steht in ``curid``. Beides muss unveraendert zur
    Integration, sonst passen P- und I-Frames nicht zusammen.
    """
    current = active_map(root / "9")
    if not current:
        return ""
    found = []
    for name in ("0", "1"):
        try:
            curid, text = _read_live(root / name)
            if curid == current["map_id"]:
                found.append(((root / name).stat().st_mtime_ns, text))
        except (OSError, UnicodeDecodeError):
            continue
    return max(found)[1] if found else ""
