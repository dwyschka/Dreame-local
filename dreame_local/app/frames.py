"""Kartenframes so weiterreichen, dass die Integration sie uebernimmt.

Die Tasshack-Integration uebernimmt einen P-Frame nur, wenn Map-ID und
Frame-ID genau an den zuletzt uebernommenen Frame anschliessen
(``frame_id + 1``). Sie bekommt Frames aber aus mehreren Quellen: P-Frames
ueber MQTT, I-Frames ueber die API (gespeicherte Karte, Live-Upload oder
Antwort des Roboters). Bei der Ersatzkarte (Map-ID umgeschrieben) passen
diese oft nicht zusammen. Die Integration verwirft dann alle P-Frames, bis
sie nach ~15 s eine neue Karte holt; die Roboterposition in HA springt nur
noch, waehrend sie im WebUI fluessig laeuft (Issue #12).

``FrameTracker`` merkt sich den letzten an die Integration gelieferten Frame.
Schliesst ein P-Frame des Roboters nicht daran an, geht er als reines
Positions-Update weiter: Map-ID und Frame-ID passend, ohne Pixel-Delta (das
gehoert zu einem anderen Basisbild), Roboterposition, Pfad (``tr``) und
Zeitstempel bleiben erhalten.
"""
from __future__ import annotations

import json
from typing import Any

from maps import HEADER, decode_frame

FRAME_I = ord("I")
FRAME_P = ord("P")


def _u16(raw: bytes, off: int) -> int:
    return int.from_bytes(raw[off : off + 2], "little")


def position_only(raw: bytes, map_id: int, frame_id: int) -> bytes:
    """P-Frame ohne Pixel-Delta mit neuer Map-/Frame-ID."""
    image_end = HEADER + _u16(raw, 19) * _u16(raw, 21)
    tail = bytes(raw[image_end:])
    try:
        info = json.loads(tail.decode("utf8"))
        if isinstance(info, dict) and "diff" in info:
            # Version-3-Geraete: Pixelaenderungen im JSON, ebenfalls Delta.
            del info["diff"]
            tail = json.dumps(info, separators=(",", ":")).encode("utf8")
    except (UnicodeDecodeError, ValueError):
        pass
    head = bytearray(raw[:HEADER])
    head[0:2] = map_id.to_bytes(2, "little")
    head[2:4] = frame_id.to_bytes(2, "little")
    head[19:23] = b"\x00\x00\x00\x00"  # Breite/Hoehe 0: keine Pixel
    return bytes(head) + tail


class FrameTracker:
    """Letzter Kartenframe (Map-ID, Frame-ID), den die Integration bekam."""

    def __init__(self) -> None:
        self.map_id: int | None = None
        self.frame_id: int | None = None

    def note(self, raw: bytes) -> None:
        if len(raw) < HEADER or raw[4] not in (FRAME_I, FRAME_P):
            return
        self.map_id = _u16(raw, 0)
        self.frame_id = _u16(raw, 2)

    def note_text(self, text: Any) -> None:
        """Kodierten Frame merken; unlesbare (z. B. verschluesselte) ignorieren."""
        if not isinstance(text, str) or not text:
            return
        try:
            self.note(decode_frame(text))
        except ValueError:
            pass

    def note_result(self, result: Any) -> None:
        """Frames aus der Antwort auf REQUEST_MAP (out-Array) merken."""
        out = result.get("out") if isinstance(result, dict) else None
        for item in out if isinstance(out, list) else []:
            if not isinstance(item, dict) or not isinstance(item.get("value"), str):
                continue
            value = item["value"]
            if item.get("piid") == 1:
                self.note_text(value)
            elif item.get("piid") == 13 and value.startswith("0,"):
                self.note_text(value[2:])

    def forward(self, raw: bytes, saved_map_id: int = 0) -> bytes:
        """Frame des Roboters fuer die Integration anpassen und merken.

        ``saved_map_id`` != 0: Ersatzkarte aktiv. Die Map-ID wird auf die
        gespeicherte Karte umgeschrieben; P-Frames, die nicht an den letzten
        gelieferten Frame anschliessen, werden zu Positions-Updates.
        """
        if not saved_map_id or len(raw) < HEADER:
            self.note(raw)
            return raw
        frame = bytearray(raw)
        frame[0:2] = saved_map_id.to_bytes(2, "little")
        if (
            frame[4] == FRAME_P
            and self.map_id is not None
            and self.frame_id is not None
            and (_u16(frame, 0) != self.map_id or _u16(frame, 2) != self.frame_id + 1)
        ):
            frame = bytearray(position_only(frame, self.map_id, self.frame_id % 0xFFFF + 1))
        self.note(frame)
        return bytes(frame)
