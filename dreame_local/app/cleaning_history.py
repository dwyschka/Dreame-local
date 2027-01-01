"""Reinigungsverlauf aus den Abschlussmeldungen des Roboters (Ereignis 4.1).

Der Roboter meldet jeden Lauf selbst mit Startzeit, Dauer und Flaeche. Moppwaesche
und Nachladen gehoeren damit zum selben Lauf, ohne dass wir Zustaende deuten.
Der Ereignispuffer (``event_log.json``) enthaelt auch andere Meldungen und laeuft
ueber; die Laeufe liegen deshalb in einer eigenen Datei.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger("history")

FILE_NAME = "cleaning_history.json"
MAX_RUNS = 200

KINDS = {18: "rooms", 19: "zone", 20: "spot"}


def _number(value: Any) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def parse_run(event: Any) -> dict[str, Any] | None:
    """Ein Ereignis 4.1 als Lauf; None, wenn es keinen Lauf mit Startzeit beschreibt."""
    if not isinstance(event, dict) or event.get("siid") != 4 or event.get("eiid") != 1:
        return None
    arguments = event.get("arguments")
    if not isinstance(arguments, list):
        return None
    values = {a["piid"]: a.get("value") for a in arguments if isinstance(a, dict) and "piid" in a}
    start = values.get(8)
    if not isinstance(start, int) or isinstance(start, bool) or start <= 0:
        return None
    status = values.get(13)
    return {
        "start": start,
        "minutes": _number(values.get(2)),
        "area": _number(values.get(3)),
        "kind": KINDS.get(values.get(1), "clean"),
        # Nur was der Roboter meldet; ohne Angabe bleibt es offen
        "completed": None if status is None else status == 1,
    }


class CleaningHistory:
    def __init__(self, data_dir: Path, event_log: list[dict[str, Any]] | None = None) -> None:
        self.path = data_dir / FILE_NAME
        self._runs: dict[int, dict[str, Any]] = {}
        try:
            loaded = json.loads(self.path.read_text())
            for run in loaded if isinstance(loaded, list) else []:
                if isinstance(run, dict) and isinstance(run.get("start"), int):
                    self._runs[run["start"]] = run
        except (OSError, ValueError):
            pass
        # Was vor dem Update schon im Ereignispuffer stand
        for event in event_log or []:
            run = parse_run(event)
            if run:
                self._runs.setdefault(run["start"], run)

    def record(self, event: dict[str, Any]) -> bool:
        """Lauf uebernehmen. Meldet der Roboter ihn erneut, gilt die letzte Meldung."""
        run = parse_run(event)
        if run is None:
            return False
        self._runs[run["start"]] = run
        for start in sorted(self._runs)[:-MAX_RUNS]:
            del self._runs[start]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.runs()))
            tmp.replace(self.path)
        except OSError as exc:
            log.warning("Reinigungsverlauf nicht gespeichert: %s", exc)
        return True

    def runs(self) -> list[dict[str, Any]]:
        """Neueste zuerst."""
        return [self._runs[start] for start in sorted(self._runs, reverse=True)]
