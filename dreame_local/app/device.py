"""Dreame-Geraeteprotokoll (Cloud-Ersatz): Zustand, Queries, Kommandos."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import events
from cleaning_history import CleaningHistory
from frames import FrameTracker

EVENT_LOG_FILE = "event_log.json"
EVENT_LOG_MAX = 500

log = logging.getLogger("device")

MAP = json.loads((Path(__file__).parent / "mapping.json").read_text())
PROPS: dict[str, dict[str, int]] = MAP["properties"]
ACTIONS: dict[str, dict[str, int]] = MAP["actions"]
STATES: dict[str, int] = MAP["state"]
ERRORS: dict[str, int] = MAP["error"]
SUCTION: dict[str, int] = MAP["suction"]
WATER: dict[str, int] = MAP["water"]
MODE: dict[str, int] = MAP["mode"]

# Rueckwaerts-Maps: Wert -> Name
def _rev(d: dict[str, int]) -> dict[int, str]:
    return {v: k for k, v in d.items()}


STATE_NAMES = _rev(STATES)
ERROR_NAMES = _rev(ERRORS)
SUCTION_NAMES = _rev(SUCTION)
WATER_NAMES = _rev(WATER)
MODE_NAMES = _rev(MODE)


def upload_root(data_dir: Path, uid: str, did: str) -> Path:
    """Upload-Verzeichnis eines Geraets (ali_dreame/<uid>/<did>).

    Nach einem Neustart ist die UID bis zum naechsten dev_start ggf. leer.
    Dann nur ein eindeutiges Verzeichnis genau dieser DID verwenden; nie
    anhand der Aktualitaet ein anderes Konto/Geraet waehlen.
    """
    base = data_dir / "uploads" / "ali_dreame"
    root = base / str(uid) / str(did)
    if not uid:
        candidates = [p for p in base.glob("*/*") if p.name == str(did) and p.is_dir()]
        if len(candidates) == 1:
            root = candidates[0]
    return root


HA_STATE = {
    "SWEEPING": "cleaning",
    "MOPPING": "cleaning",
    "SWEEPING_AND_MOPPING": "cleaning",
    "SECOND_CLEANING": "cleaning",
    "SPOT_CLEANING": "cleaning",
    "INITIAL_DEEP_CLEANING": "cleaning",
    "EXTRA_CLEANING": "cleaning",
    "FLOOR_MAINTAINING": "cleaning",
    "SANITIZING": "cleaning",
    "IDLE": "idle",
    "WAITING_FOR_TASK": "idle",
    "BUILDING": "idle",
    "PAUSED": "paused",
    "WASHING_PAUSED": "paused",
    "MONITORING_PAUSED": "paused",
    "ERROR": "error",
    "RETURNING": "returning",
    "RETURNING_TO_WASH": "returning",
    "RETURNING_INSTALL_MOP": "returning",
    "RETURNING_REMOVE_MOP": "returning",
    "RETURNING_AUTO_EMPTY": "returning",
    "RETURNING_TO_DRAIN": "returning",
    "CHARGING": "docked",
    "CHARGING_COMPLETED": "docked",
    "SMART_CHARGING": "docked",
    "ENTERING_DOCK": "returning",
    "LEAVING_DOCK": "cleaning",
    "UPGRADING": "idle",
}


# CLEANING_MODE (siid 4, piid 23) auf Stationen mit Moppwaesche: ein Wert aus
# drei Bytes (Reinigungsart | Waschintervall << 8 | Moppfeuchte << 16), und
# Saugen/Saugen+Wischen sind gegenueber einfachen Modellen vertauscht. So lesen
# ihn auch Valetudo (MOP_DOCK_SETTINGS) und die Tasshack-Integration.
_WASH_BASE_MODES = {0: 2, 1: 1, 2: 0, 3: 3}

# Zustaende, in denen START die laufende Reinigung fortsetzt
_PAUSED_STATES = frozenset({"PAUSED", "WASHING_PAUSED", "MONITORING_PAUSED"})


POLL_PROPS = [
    "STATE", "ERROR", "BATTERY_LEVEL", "CHARGING_STATUS", "STATUS", "TASK_STATUS",
    # SELF_WASH_BASE_STATUS im selben Block: ohne ihn ist CLEANING_MODE nicht deutbar
    "CLEANING_TIME", "CLEANED_AREA", "SELF_WASH_BASE_STATUS", "CLEANING_MODE", "CLEANING_PAUSED",
    "SUCTION_LEVEL", "WATER_VOLUME", "WATER_TANK", "CLEANING_PROGRESS", "DRYING_PROGRESS",
    "MAIN_BRUSH_LEFT", "MAIN_BRUSH_TIME_LEFT", "SIDE_BRUSH_LEFT", "SIDE_BRUSH_TIME_LEFT",
    "FILTER_LEFT", "FILTER_TIME_LEFT", "SENSOR_DIRTY_LEFT", "SENSOR_DIRTY_TIME_LEFT",
    "TOTAL_CLEANED_AREA", "TOTAL_CLEANING_TIME", "CLEANING_COUNT",
    "SELF_CLEAN", "CHILD_LOCK", "CARPET_BOOST", "DND", "MAP_INDEX", "MAP_NAME",
    "MOP_IN_STATION", "WATER_CHECK", "LOW_WATER_WARNING", "DRYING_TIME",
    "AUTO_SWITCH_SETTINGS",
    "CLEAN_WATER_TANK_STATUS", "DIRTY_WATER_TANK_STATUS", "DUST_BAG_STATUS", "DETERGENT_STATUS",
    "VOLUME", "OBSTACLE_AVOIDANCE", "DND_START", "DND_END", "DND_TASK",
]


_CLOCK = re.compile(r"([01]\d|2[0-3]):[0-5]\d")

_SWITCH_SETTINGS_KEY = "{siid}.{piid}".format(**PROPS["AUTO_SWITCH_SETTINGS"])


def _switch_settings(raw: Any) -> dict[str, Any] | None:
    """AUTO_SWITCH_SETTINGS (Liste oder einzelner Eintrag) als {Name: Wert}."""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    items = data if isinstance(data, list) else [data]
    found = {i["k"]: i.get("v") for i in items if isinstance(i, dict) and isinstance(i.get("k"), str)}
    return found or None


def _merge_switch_settings(old: Any, new: Any) -> Any:
    """Der Roboter meldet die ganze Liste oder nur den geaenderten Eintrag.

    Ein einzelner Eintrag darf die uebrigen nicht verdraengen, sonst gilt zum
    Beispiel CleanGenius bis zur naechsten Abfrage als unbekannt.
    """
    before, changed = _switch_settings(old), _switch_settings(new)
    if not before or not changed:
        return new
    merged = [{"k": k, "v": v} for k, v in {**before, **changed}.items()]
    return json.dumps(merged, separators=(",", ":"))


class CommandRejected(RuntimeError):
    """Der Roboter hat geantwortet, den Befehl aber abgelehnt."""


def rejected_code(result: Any) -> Any:
    """Erster Fehlercode einer Roboter-Antwort; None = angenommen."""
    for item in result if isinstance(result, list) else [result]:
        if isinstance(item, dict) and item.get("code") not in (0, None):
            return item["code"]
    return None


class Device:
    def __init__(
        self,
        did: str,
        uid: str,
        model: str,
        region: str,
        publish: Callable[[str, str], Awaitable[int]],
        upload_base: str = "",
        data_dir: Path | None = None,
    ) -> None:
        self.did = str(did)
        self.uid = uid
        self.model = model
        self.region = region
        self._publish = publish
        self.upload_base = upload_base.rstrip("/")
        self.data_dir = data_dir or Path("/data")
        self.props: dict[str, Any] = {}          # "siid.piid" -> value
        self.extra: dict[str, Any] = {}          # props wie ota_state
        self.info: dict[str, Any] = {}
        self.map_info: str | None = None
        self.map_path = ""                       # gesammelte tr-Pfadsegmente
        self.frames = FrameTracker()             # letzter Kartenframe der Integration
        try:
            path_file = self.data_dir / "map_path.txt"
            if path_file.is_file():
                self.map_path = path_file.read_text().strip()
        except OSError:
            pass
        self.online = False
        self.ver: str | None = None
        # Der Roboter meldet seine Firmware nur beim Booten (dev_start). Nach
        # einem Neustart des Servers bliebe sie sonst unbekannt, und die
        # Integration schaltet Funktionen anhand der Version frei.
        try:
            ver_file = self.data_dir / "firmware.txt"
            if ver_file.is_file():
                self.ver = ver_file.read_text().strip() or None
        except (OSError, ValueError):
            pass
        self._mid = int(time.time()) % 100000
        self._id = 1000
        self._pending: dict[int, asyncio.Future] = {}
        self._dnd_lock = asyncio.Lock()
        self.last_seen = 0.0
        self.listeners: list[Callable[[], Awaitable[None]]] = []
        self.firmware_log: dict[str, Any] = {}
        self.photo_keys: dict[str, str] = {}
        self.photo_waiters: list[asyncio.Future[tuple[str, bytes]]] = []
        # Robot events (event_occured), served as cloud history
        # (/iotstatus/history). The HACS integration builds its cleaning
        # history from the STATUS event (siid 4, eiid 1).
        self.event_log: list[dict[str, Any]] = []
        try:
            log_file = self.data_dir / EVENT_LOG_FILE
            if log_file.is_file():
                loaded = json.loads(log_file.read_text())
                if isinstance(loaded, list):
                    self.event_log = loaded[-EVENT_LOG_MAX:]
        except (OSError, ValueError):
            pass
        self.history = CleaningHistory(self.data_dir, self.event_log)

    # ------------------------------------------------------------------ topics
    @property
    def status_topic(self) -> str:
        return f"/status/{self.did}/{self.uid}/{self.model}/{self.region}/"

    @property
    def query_topic(self) -> str:
        return f"/query/{self.did}/{self.uid}/{self.model}/{self.region}/"

    @property
    def recv_topic(self) -> str:
        return f"/recv/{self.did}/{self.uid}/{self.model}/{self.region}/"

    @property
    def ctrl_topic(self) -> str:
        return f"/ctrl/{self.did}/"

    @property
    def result_topic(self) -> str:
        return f"/result/{self.did}/"

    # ---------------------------------------------------------------- lifecycle
    async def set_online(self, online: bool) -> None:
        self.online = online
        if online:
            self.last_seen = time.time()
        await self._notify()
        if online:
            async def _delayed_poll() -> None:
                await asyncio.sleep(4)
                if self.online:
                    await self.poll_all()
            asyncio.create_task(_delayed_poll())

    async def on_message(self, topic: str, payload: bytes) -> None:
        if topic.startswith("/query/"):
            await self._handle_query(payload)
        elif topic.startswith("/status/"):
            await self._handle_status(payload)
        elif topic.startswith("/pair/"):
            await self._handle_pair(payload)
        elif topic.startswith("/recv/"):
            await self._handle_recv(payload)
        elif topic.startswith("/w/"):
            self.last_seen = time.time()

    async def _handle_pair(self, payload: bytes) -> None:
        try:
            data = json.loads(payload).get("data", {})
        except Exception:
            return
        if data.get("method") == "dev_start":
            p = data.get("params", {})
            if p.get("ver"):
                self.ver = str(p["ver"])
                try:
                    (self.data_dir / "firmware.txt").write_text(self.ver)
                except OSError as exc:
                    log.warning("Firmware-Version nicht gespeichert: %s", exc)
            if p.get("uid"):
                self.uid = str(p["uid"])
            if p.get("model"):
                self.model = str(p["model"])
            if p.get("did"):
                self.did = str(p["did"])
            log.info("dev_start: ver=%s uid=%s model=%s domain=%s", p.get("ver"), p.get("uid"), p.get("model"), p.get("domain"))
            # Die Cloud antwortet mit einem leeren Ergebnis.
            try:
                mid = json.loads(payload).get("id", 0)
            except Exception:
                mid = 0
            await self._publish(self.result_topic, json.dumps({"id": mid}))
            await self.poll_all()

    async def _handle_status(self, payload: bytes) -> None:
        self.last_seen = time.time()
        try:
            data = json.loads(payload).get("data", {})
        except Exception:
            return
        method = data.get("method")
        params = data.get("params")
        changed = False
        if method == "properties_changed" and isinstance(params, list):
            for p in params:
                try:
                    key = f"{p['siid']}.{p['piid']}"
                except Exception:
                    continue
                if self._store(key, p.get("value")):
                    changed = True
        elif method == "props" and isinstance(params, dict):
            self.extra.update(params)
            changed = True
        elif method == "_otc.info" and isinstance(params, dict):
            self.info = params
            self.ver = (params.get("params") or {}).get("fw_ver") or self.ver
            changed = True
        elif method == "_sync.update_vacuum_mapinfo" and isinstance(params, dict):
            self.map_info = params.get("map_info")
            changed = True
        elif method is not None and isinstance(params, dict):
            if method == "event_occured":
                self.record_event(params)
            self.extra[method] = params
            changed = True
        if changed:
            await self._notify()

    def _store(self, key: str, value: Any) -> bool:
        """Gemeldeten Wert uebernehmen; True, wenn er sich geaendert hat."""
        if key == _SWITCH_SETTINGS_KEY:
            value = _merge_switch_settings(self.props.get(key), value)
        if self.props.get(key) == value:
            return False
        self.props[key] = value
        return True

    def record_event(self, params: dict[str, Any]) -> None:
        """Store a robot event like the cloud does, for /iotstatus/history."""
        try:
            entry = {
                "siid": int(params["siid"]),
                "eiid": int(params["eiid"]),
                "time": int(time.time()),
                "arguments": params.get("arguments") or [],
            }
        except (KeyError, TypeError, ValueError):
            return
        self.event_log.append(entry)
        self.history.record(entry)
        del self.event_log[:-EVENT_LOG_MAX]
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            (self.data_dir / EVENT_LOG_FILE).write_text(json.dumps(self.event_log))
        except OSError as exc:
            log.warning("Event-Log nicht gespeichert: %s", exc)

    def event_history(self, siid: int, eiid: int, limit: int = 50) -> list[dict[str, Any]]:
        """Events newest first, in the cloud's history list format."""
        out = []
        for entry in reversed(self.event_log):
            # Eintraege aus einer beschaedigten event_log.json ueberspringen.
            if not isinstance(entry, dict) or "time" not in entry:
                continue
            if entry.get("siid") != siid or entry.get("eiid") != eiid:
                continue
            out.append({
                "siid": siid,
                "eiid": eiid,
                "time": entry["time"],
                "value": json.dumps(entry.get("arguments") or [], separators=(",", ":")),
            })
            if len(out) >= limit:
                break
        return out

    async def _handle_recv(self, payload: bytes) -> None:
        try:
            msg = json.loads(payload)
        except Exception:
            return
        rid = msg.get("id")
        if rid in self._pending:
            fut = self._pending.pop(rid)
            if not fut.done():
                fut.set_result(msg.get("data", {}).get("result"))
            res = msg.get("data", {}).get("result")
            if isinstance(res, dict):
                # Action-Antworten (code/out) mitschreiben, damit Fehler
                # des Roboters im Eventlog sichtbar sind.
                events.add("command_result", id=rid, result=json.dumps(res)[:500])
            else:
                events.add("command_result", id=rid)
        data = msg.get("data", {})
        result = data.get("result")
        # get_properties liefert [{siid,piid,value,code}] -> direkt in den Zustand
        changed = False
        properties = []
        if isinstance(result, list):
            for item in result:
                if (isinstance(item, dict) and item.get("code") == 0
                        and "siid" in item and "piid" in item and "value" in item):
                    key = f"{item['siid']}.{item['piid']}"
                    if self._store(key, item["value"]):
                        changed = True
                    # A get reply updates our cache but is not a robot status
                    # push. HACS subscribes only to /status/, not /recv/.
                    # Send genuine successful values even when our own cache
                    # already matches, so a stale subscriber can catch up.
                    # Maps require the broker's frame transform; leave that
                    # path alone rather than injecting a raw reply as a push.
                    if item["siid"] != 6:
                        properties.append(item)
        if changed:
            await self._notify()
        if properties:
            await self._publish(self.status_topic, json.dumps({
                "data": {"method": "properties_changed", "params": properties}
            }))
        if isinstance(result, dict) and "code" in result:
            log.debug("Ergebnis %s: %s", rid, result)

    async def _handle_query(self, payload: bytes) -> None:
        try:
            msg = json.loads(payload)
        except Exception:
            return
        data = msg.get("data") or {}
        method = data.get("method")
        mid = msg.get("id", data.get("id", 0))
        params = data.get("params") or {}

        if method == "local.query_time":
            await self._publish(
                self.result_topic, json.dumps({"id": mid, "method": "local.time", "params": int(time.time())})
            )
            return

        if method and str(method).startswith("_sync."):
            log.info("Sync-Anfrage: %s %s", method, params)
            events.add("sync_request", method=method, params=params)
        if method == "_sync.gen_presigned_url" and isinstance(params, dict):
            suffix = params.get("suffix") or "upload.bin"
            entry = self._upload_entry(
                self._pack_name(suffix), prefix="device-log/pack/000000"
            )
            log.info("Upload-URL (Log): %s", entry.get("url"))
            await self._publish(self.result_topic, json.dumps({"id": mid, "result": {suffix: entry}}))
            return

        if method == "_sync.gen_tmp_presigned_url" and isinstance(params, dict):
            idx = params.get("indexes") or []
            urls = []
            for i in idx:
                name = f"ali_dreame/{self.uid}/{self.did}/{i}"
                urls.append(self._upload_entry(name, index=i))
            if not self.upload_base:
                log.warning(
                    "Presigned-URL angefragt, aber lan_ip/upload_port fehlen – "
                    "der Roboter kann die Karte nicht hochladen"
                )
            elif urls:
                log.info("Upload-URLs erzeugt: %d, z.B. %s", len(urls), urls[0].get("url"))
            events.add("presigned_urls", indexes=idx, base=self.upload_base)
            await self._publish(self.result_topic, json.dumps({"id": mid, "result": {"urls": urls}}))
            return

        if method == "oss_upload_url" and isinstance(params, dict):
            # Kamera- und Hindernis-Fotos: der Roboter fordert eine PUT-URL
            # fuer /data/record/*.jpg an und erwartet zwingend den Wrapper
            # {"result": {"urlMsg": {...}}} (flache Antworten werden ignoriert).
            raw = str(params.get("filename") or params.get("key") or "photo.jpg")
            base = raw.split("/")[-1].split(",")[0] or "photo.jpg"
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", base)
            entry = self._upload_entry(f"obstacles/{safe}", prefix="upload")
            if not self.upload_base:
                log.warning(
                    "oss_upload_url angefragt, aber lan_ip/upload_port fehlen – "
                    "der Roboter kann keine Fotos hochladen"
                )
            url = entry.get("url", "")
            exp = entry.get("expires_time", int(time.time()) + 3600)
            req_key = str(params.get("key") or "")
            url_msg = {
                "url": url,
                "method": "PUT",
                "ok": bool(entry.get("ok")),
                "ossId": int(time.time() * 1_000_000),
                "obj_name": str(params.get("filename") or entry.get("obj_name") or safe),
                "expires_time": exp,
                "pwd": req_key or entry.get("pwd", ""),
            }
            if req_key:
                self.photo_keys[safe] = req_key
                while len(self.photo_keys) > 100:
                    self.photo_keys.pop(next(iter(self.photo_keys)))
            log.info("oss_upload_url -> %s (filename=%s)", url, params.get("filename"))
            events.add("oss_upload_url", filename=params.get("filename"), url=url)
            await self._publish(self.result_topic, json.dumps({"id": mid, "result": {"urlMsg": url_msg}}))
            return

        log.debug("Query unbeantwortet: %s %s", method, params)

    def _upload_entry(
        self, name: str, index: int | None = None, prefix: str = "iot/tmp/000000"
    ) -> dict[str, Any]:
        """Antwortobjekt wie in der echten Cloud.

        Wichtig: Der Roboter ordnet die Upload-URLs ueber das Feld ``index``
        den Kartendateien zu. Fehlt es, werden die URLs verworfen und es
        kommt nie ein Upload zustande.
        """
        if not self.upload_base:
            return {"ok": False, "obj_name": name}
        expires = int(time.time()) + 3600
        # Query-Parameter wie bei einer echten OSS-Presigned-URL. Der Roboter
        # bzw. das OSS-SDK wertet sie ggf. aus; unser Upload-Server ignoriert
        # sie einfach.
        query = (
            f"Expires={expires}"
            f"&OSSAccessKeyId=local"
            f"&Signature=local"
        )
        entry: dict[str, Any] = {
            # Gleiche Pfadform wie die echte OSS-URL:
            # https://dreame-eu.iot.dreame.tech/<prefix>/ali_dreame/...
            "url": f"{self.upload_base}/{prefix}/{name}?{query}",
            "method": "PUT",
            "ok": True,
            "obj_name": name,
            "expires_time": expires,
            "pwd": secrets.token_urlsafe(16),
        }
        if index is not None:
            entry["index"] = int(index)
        return entry

    def _pack_name(self, suffix: str) -> str:
        now = time.localtime()
        return (
            f"ali_dreame/{now.tm_year}/{now.tm_mon:02d}/{now.tm_mday:02d}/{self.uid}/"
            f"{self.did}_{now.tm_hour:02d}{now.tm_min:02d}{now.tm_sec:02d}.{suffix}"
        )

    # ----------------------------------------------------------------- commands
    async def send(self, method: str, params: Any, timeout: float = 8.0) -> Any:
        self._mid += 1
        rid = self._id = self._id + 1
        body = {
            "mid": self._mid,
            "did": self.did,
            "id": rid,
            "method": method,
            "from": "userIot",
            "params": params,
        }
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        log.info("-> %s", method)
        if method == "action" and isinstance(params, dict):
            events.add("command", method=method, id=rid, params=json.dumps(params)[:500])
        else:
            events.add("command", method=method, id=rid)
        if not await self._publish(self.ctrl_topic, json.dumps(body)):
            self._pending.pop(rid, None)
            raise RuntimeError("Roboter nicht verbunden")
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            raise TimeoutError(f"Keine Antwort auf {method}")

    def clear_map_path(self) -> None:
        """Neue Reinigung: alte gefahrene Spur verwerfen."""
        self.map_path = ""
        try:
            (self.data_dir / "map_path.txt").unlink()
        except OSError:
            pass

    async def action(self, name: str, value: Any = None, piid: int | None = None) -> Any:
        a = ACTIONS.get(str(name).upper())
        if not a:
            raise ValueError(f"Unbekannte Action {name}")
        if str(name).upper() == "START" and not self.is_paused():
            self.clear_map_path()
        params: dict[str, Any] = {"did": self.did, "siid": a["siid"], "aiid": a["aiid"]}
        params["in"] = [] if piid is None else [{"piid": piid, "value": value}]
        return await self.send("action", params)

    async def set_property(self, prop: str, value: Any) -> Any:
        p = PROPS.get(prop)
        if not p:
            raise ValueError(f"Unbekannte Property {prop}")
        return await self.send(
            "set_properties", [{"did": self.did, "siid": p["siid"], "piid": p["piid"], "value": value}]
        )

    async def change(self, prop: str, value: Any, read: list[str] | None = None) -> None:
        """Einstellung schreiben, auf Ablehnung pruefen und den neuen Stand lesen."""
        code = rejected_code(await self.set_property(prop, value))
        if code is not None:
            raise CommandRejected(f"Roboter lehnt {prop} ab (Code {code})")
        await self.get_properties(read or [prop])

    def _dnd_tasks(self) -> list[dict[str, Any]] | None:
        """Ruhezeiten neuerer Modelle; None, wenn der Roboter keine Liste fuehrt."""
        raw = self.get("DND_TASK")
        if not isinstance(raw, str):
            return None
        try:
            data = json.loads(raw or "[]")
        except ValueError:
            return None
        return [t for t in data if isinstance(t, dict)] if isinstance(data, list) else None

    def dnd(self) -> dict[str, Any] | None:
        """Ruhezeit ``{enabled, start, end}``; None = nicht gemeldet."""
        tasks = self._dnd_tasks()
        if tasks:
            enabled, start, end = (tasks[0].get(k) for k in ("en", "st", "et"))
        else:
            enabled, start, end = (self.get(p) for p in ("DND", "DND_START", "DND_END"))
        if enabled is None and tasks is None:
            return None
        return {"enabled": bool(enabled), "start": start or "22:00", "end": end or "08:00"}

    async def set_dnd(self, **changes: Any) -> None:
        """``enabled``, ``start`` und/oder ``end`` aendern.

        Fuehrt der Roboter eine Aufgabenliste, gilt nur sie. Geaendert wird der
        erste Eintrag, Wochentage und weitere Eintraege bleiben. Nacheinander,
        weil jede Aenderung die ganze Liste schreibt.
        """
        async with self._dnd_lock:
            current = self.dnd()
            if current is None:
                raise RuntimeError("Roboter meldet keine Ruhezeit")
            new = {**current, **changes}
            if not (_CLOCK.fullmatch(str(new["start"])) and _CLOCK.fullmatch(str(new["end"]))):
                raise ValueError(f"Ungueltige Ruhezeit {new['start']}-{new['end']}")
            if new["start"] == new["end"]:
                raise ValueError("Beginn und Ende der Ruhezeit sind gleich")
            tasks = self._dnd_tasks()
            read = ["DND", "DND_START", "DND_END", "DND_TASK"]
            if tasks is not None:
                first = tasks[0] if tasks else {"id": 1, "wk": 127, "ss": 0}
                first = {**first, "en": bool(new["enabled"]), "st": new["start"], "et": new["end"]}
                await self.change("DND_TASK", json.dumps([first, *tasks[1:]], separators=(",", ":")), read)
                return
            for key, prop in (("enabled", "DND"), ("start", "DND_START"), ("end", "DND_END")):
                if key in changes:
                    await self.change(prop, new[key], read)

    def has_wash_base(self) -> bool:
        """Station mit Moppwaesche (nur solche Geraete melden ihren Status)."""
        return self.get("SELF_WASH_BASE_STATUS") is not None

    def is_paused(self) -> bool:
        """START setzt eine unterbrochene Reinigung fort, statt neu zu beginnen."""
        return (
            STATE_NAMES.get(self.get("STATE")) in _PAUSED_STATES
            or self.get("CLEANING_PAUSED") in (1, True)
        )

    def cleaning_mode(self) -> int | None:
        """Reinigungsart wie in ``mapping.json`` (0 Saugen, 2 Saugen+Wischen ...)."""
        value = self.get("CLEANING_MODE")
        if not isinstance(value, int) or value < 0:
            return None
        if self.has_wash_base():
            return _WASH_BASE_MODES.get(value & 0xFF)
        return value if value in MODE_NAMES else None

    def switch_setting(self, name: str) -> int | None:
        """Ein Eintrag aus AUTO_SWITCH_SETTINGS; None = unbekannt."""
        value = (_switch_settings(self.get("AUTO_SWITCH_SETTINGS")) or {}).get(name)
        return value if isinstance(value, int) else None

    async def set_switch_setting(self, name: str, value: int) -> None:
        await self.change("AUTO_SWITCH_SETTINGS", json.dumps({"k": name, "v": value}, separators=(",", ":")))

    def cleangenius(self) -> int | None:
        """CleanGenius (``SmartHost``): 0 aus, 1 Routine, 2 gruendlich; None = unbekannt."""
        return self.switch_setting("SmartHost")

    async def set_cleangenius(self, level: int) -> None:
        await self.set_switch_setting("SmartHost", level)

    async def set_cleaning_mode(self, mode: int) -> Any:
        """Reinigungsart setzen; Waschintervall und Moppfeuchte bleiben erhalten.

        CleanGenius ueberschreibt sie beim naechsten Start. Wer ausdruecklich
        eine Art waehlt, bekommt sie deshalb nur mit abgeschaltetem CleanGenius.
        """
        if self.cleangenius():
            await self.set_cleangenius(0)
        if not self.has_wash_base():
            return await self.set_property("CLEANING_MODE", mode)
        raw = {v: k for k, v in _WASH_BASE_MODES.items()}[mode]
        current = self.get("CLEANING_MODE")
        if isinstance(current, int) and current > 0:
            raw |= current & ~0xFF
        return await self.set_property("CLEANING_MODE", raw)

    def upload_root(self) -> Path:
        return upload_root(self.data_dir, self.uid, self.did)

    def saved_map_id(self) -> int | None:
        """ID der gespeicherten Karte aus der hochgeladenen Map-Liste (curr_id)."""
        root = self.upload_root()
        try:
            data = json.loads((root / "9").read_text())
            if isinstance(data, dict) and data.get("curr_id"):
                return int(data["curr_id"])
        except Exception:
            pass
        try:
            data = json.loads((root / "8").read_text())
            if isinstance(data, list) and data and data[0].get("id"):
                return int(data[0]["id"])
        except Exception:
            pass
        return None

    async def ensure_saved_map(self) -> None:
        """Vor Raum-/Zonenreinigung die gespeicherte Karte aktiv setzen.

        Der Roboter verliert gelegentlich die Kartenauswahl und startet dann
        jede Reinigung auf einer neuen, leeren Karte (Live-Frame: curid != 24,
        cleanset nur mit Raum 1/2). Raum- und Zonenreinigung enden dann nach
        ~15 s mit Fehler "route". Die Auswahl (siid 6/aiid 2, {"sm":{},
        "mapid":id}) ist idempotent und wird deshalb immer vorher gesendet.
        """
        map_id = self.saved_map_id()
        if not map_id:
            return
        value = json.dumps({"sm": {}, "mapid": map_id}, separators=(",", ":"))
        try:
            result = await self.raw_action(6, 2, [{"piid": 4, "value": value}])
            log.info("Karte %s vor Reinigung ausgewaehlt: %s", map_id, result)
            events.add("map_select", map_id=map_id, result=json.dumps(result)[:200])
            await asyncio.sleep(1.5)
        except Exception as exc:
            log.warning("Kartenauswahl %s fehlgeschlagen: %s", map_id, exc)

    async def raw_action(self, siid: int, aiid: int, in_params: list[dict] | None = None) -> Any:
        params = {"did": self.did, "siid": siid, "aiid": aiid, "in": in_params or []}
        return await self.send("action", params)

    async def get_properties(self, names: list[str]) -> Any:
        items = []
        for n in names:
            p = PROPS.get(n)
            if p:
                items.append({"did": self.did, "siid": p["siid"], "piid": p["piid"]})
        return await self.send("get_properties", items)

    async def poll_all(self) -> None:
        """Relevante Properties in kleinen Bloecken abfragen."""
        for i in range(0, len(POLL_PROPS), 12):
            try:
                await self.get_properties(POLL_PROPS[i : i + 12])
            except Exception as exc:  # pragma: no cover
                log.debug("Abfrageblock %d fehlgeschlagen: %s", i, exc)
                break

    # -------------------------------------------------------------- state view
    def get(self, prop: str, default: Any = None) -> Any:
        p = PROPS.get(prop)
        if not p:
            return default
        return self.props.get(f"{p['siid']}.{p['piid']}", default)

    def snapshot(self) -> dict[str, Any]:
        named = {name: self.get(name) for name in PROPS}
        state_code = self.get("STATE")
        error_code = self.get("ERROR")
        state_name = STATE_NAMES.get(state_code, "UNKNOWN") if state_code is not None else "UNKNOWN"
        return {
            "did": self.did,
            "uid": self.uid,
            "model": self.model,
            "region": self.region,
            "online": self.online,
            "ver": self.ver,
            "state_code": state_code,
            "state": state_name,
            "ha_state": HA_STATE.get(state_name, "idle"),
            "error_code": error_code,
            "error": ERROR_NAMES.get(error_code) if error_code else None,
            "battery": self.get("BATTERY_LEVEL"),
            "charging": self.get("CHARGING_STATUS"),
            "cleaned_area": self.get("CLEANED_AREA"),
            "cleaning_time": self.get("CLEANING_TIME"),
            "suction": (SUCTION_NAMES.get(self.get("SUCTION_LEVEL")) or "").lower() or None,
            "water": (WATER_NAMES.get(self.get("WATER_VOLUME")) or "").lower() or None,
            "mode": (MODE_NAMES.get(self.get("CLEANING_MODE")) or "").lower() or None,
            "main_brush": self.get("MAIN_BRUSH_LEFT"),
            "side_brush": self.get("SIDE_BRUSH_LEFT"),
            "filter": self.get("FILTER_LEFT"),
            "sensor": self.get("SENSOR_DIRTY_LEFT"),
            "total_area": self.get("TOTAL_CLEANED_AREA"),
            "total_time": self.get("TOTAL_CLEANING_TIME"),
            "total_count": self.get("CLEANING_COUNT"),
            "ota_state": self.extra.get("ota_state"),
            "props": named,
            "info": self.info,
        }

    async def _notify(self) -> None:
        for cb in self.listeners:
            try:
                await cb()
            except Exception:  # pragma: no cover
                log.exception("Listener-Fehler")
