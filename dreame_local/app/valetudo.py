"""Valetudo-kompatible MQTT- und Home-Assistant-Bruecke (Modus C).

Spricht das offene Valetudo-MQTT-Protokoll (Homie-Topics, HA-Autodiscovery,
``MapData/map-data-hass`` als PNG mit ``zTXt``-Chunk ``ValetudoMap``,
``MapSegmentationCapability``, ``ZoneCleaningCapability``,
``ConsumableMonitoringCapability`` usw.) ohne HACS, ohne Tasshack-Integration
und ohne eigenes API-Zertifikat in Home Assistant.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt

import events
from device import CommandRejected, Device, HA_STATE, STATE_NAMES, rejected_code
from maps import HEADER, decode_frame, trim_path
from valetudo_map import MapGeometry, build_valetudo_map, load_active_map_with_saved

log = logging.getLogger("valetudo")

# Laengste gesammelte Live-Spur (Zeichen); reicht fuer mehrere Stunden Reinigung
MAX_LIVE_PATH = 120_000

# Dreame-Werte <-> Valetudo-Presets (Reinigungsart: Device.cleaning_mode)
DREAME_TO_VALETUDO_FAN: dict[int, str] = {0: "low", 1: "medium", 2: "high", 3: "max"}
VALETUDO_TO_DREAME_FAN: dict[str, int] = {v: k for k, v in DREAME_TO_VALETUDO_FAN.items()}

DREAME_TO_VALETUDO_WATER: dict[int, str] = {1: "low", 2: "medium", 3: "high"}
VALETUDO_TO_DREAME_WATER: dict[str, int] = {v: k for k, v in DREAME_TO_VALETUDO_WATER.items()}

DREAME_TO_VALETUDO_MODE: dict[int, str] = {
    0: "vacuum",
    1: "mop",
    2: "vacuum_and_mop",
    3: "vacuum_then_mop",
}
VALETUDO_TO_DREAME_MODE: dict[str, int] = {v: k for k, v in DREAME_TO_VALETUDO_MODE.items()}

# Kennt Valetudo nicht (es schaltet CleanGenius immer ab); Namen wie in Tasshack
CLEANGENIUS_NAMES: dict[int, str] = {0: "off", 1: "routine_cleaning", 2: "deep_cleaning"}
CLEANGENIUS_VALUES: dict[str, int] = {v: k for k, v in CLEANGENIUS_NAMES.items()}

# Teile der Station: (Thema, Entity-Suffix, Name, Icon, Property, Werte) wie in Valetudo
DOCK_COMPONENTS: tuple[tuple[str, str, str, str, str, dict[int, str]], ...] = (
    ("water_tank_clean", "freshwater", "Freshwater", "mdi:water", "CLEAN_WATER_TANK_STATUS",
     {0: "ok", 1: "missing", 2: "empty", 3: "ok"}),  # 3 = fester Wasseranschluss
    ("water_tank_dirty", "wastewater", "Wastewater", "mdi:water-off", "DIRTY_WATER_TANK_STATUS",
     {0: "ok", 1: "full"}),
    ("dustbag", "dustbag", "Dustbag", "mdi:delete", "DUST_BAG_STATUS",
     {0: "ok", 1: "missing", 2: "full"}),
    ("detergent", "detergent", "Detergent", "mdi:bottle-tonic", "DETERGENT_STATUS",
     {0: "ok", 1: "missing", 2: "empty"}),
)

DRYING_TIMES: dict[int, str] = {2: "2h", 3: "3h", 4: "4h"}
DRYING_TIME_VALUES: dict[str, int] = {v: k for k, v in DRYING_TIMES.items()}

# Zusaetzliche Stations-Zustaende, die in Valetudo als "docked" gelten
_DOCKED_STATES = frozenset({
    "CHARGING",
    "CHARGING_COMPLETED",
    "SMART_CHARGING",
    "DRYING",
    "WASHING",
    "AUTO_EMPTYING",
    "EMPTYING",
    "STATION_CLEANING",
    "DUST_BAG_DRYING",
    "DRAINING",
    "AUTO_WATER_DRAINING",
    "CLEAN_ADD_WATER",
    "INSTALLING_MOP",
    "UNINSTALLING_MOP",
    "INTELLIGENT_RECHARGING",
})

_RESUMABLE_STATES = frozenset({
    "RETURNING_TO_WASH",
    "WASHING",
    "WASHING_PAUSED",
    "RETURNING_AUTO_EMPTY",
    "AUTO_EMPTYING",
    "RETURNING_INSTALL_MOP",
    "RETURNING_REMOVE_MOP",
    "RETURNING_TO_DRAIN",
    "SMART_CHARGING",
    "INTELLIGENT_RECHARGING",
})

_DOCK_ERROR_NAMES = frozenset({
    "DOCK_ERROR",
    "WASH_FAILED",
    "STATION_DISCONNECTED",
    "DRAINAGE_FAILED",
    "DUST_BAG_FULL",
    "CLEAN_TANK_LEVEL",
    "DIRTY_TANK_LEVEL",
    "WASHBOARD_NOT_WORKING",
})

# (valetudo_topic_sub, ha_key, label, time_prop_hours, pct_prop, full_minutes, reset_action)
CONSUMABLES: tuple[tuple[str, str, str, str, str, int, str], ...] = (
    ("brush-main", "main_brush", "Main Brush", "MAIN_BRUSH_TIME_LEFT", "MAIN_BRUSH_LEFT", 18000, "RESET_MAIN_BRUSH"),
    ("brush-side_right", "right_brush", "Side Brush", "SIDE_BRUSH_TIME_LEFT", "SIDE_BRUSH_LEFT", 12000, "RESET_SIDE_BRUSH"),
    ("filter-main", "main_filter", "Main Filter", "FILTER_TIME_LEFT", "FILTER_LEFT", 9000, "RESET_FILTER"),
    ("cleaning-sensor", "sensor_cleaning", "Sensor Cleaning", "SENSOR_DIRTY_TIME_LEFT", "SENSOR_DIRTY_LEFT", 1800, "RESET_SENSOR"),
)


def sanitize_identifier(raw: str, fallback: str = "Dreame") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "", raw.strip())
    return cleaned or fallback


def valetudo_status(state_name: str) -> str:
    if state_name in _DOCKED_STATES:
        return "docked"
    return HA_STATE.get(state_name, "idle")


def valetudo_status_flag(state_name: str, task_status: Any, cleaning_paused: Any) -> str:
    if state_name == "BUILDING":
        return "mapping"
    if cleaning_paused in (1, True):
        return "resumable"
    if (
        (state_name in _RESUMABLE_STATES or valetudo_status(state_name) == "docked")
        and task_status not in (None, 0, False)
    ):
        return "resumable"
    return "none"


def valetudo_error_text(
    error_name: str | None,
    *,
    state_name: str = "UNKNOWN",
    has_wash_base: bool = False,
    charging: bool = False,
) -> str:
    if not error_name or error_name == "NO_ERROR":
        return "No error"
    # Auf Stationen mit Moppwaschfunktion meldet die Firmware beim Trocknen
    # gelegentlich noch den alten Hinweis REMOVE_MOP (68) – kein echter Fehler.
    if error_name == "REMOVE_MOP" and (
        has_wash_base or state_name in ("DRYING", "WASHING", "CLEAN_ADD_WATER")
    ):
        return "No error"
    if error_name == "BATTERY_LOW" and charging:
        return "No error"
    return error_name.lower()


def valetudo_dock_status(state_name: str, wash_base_status: Any, error_name: str | None) -> str:
    if error_name and error_name in _DOCK_ERROR_NAMES:
        return "error"
    if state_name in ("WASHING", "STATION_CLEANING", "CLEAN_ADD_WATER", "DRAINING", "AUTO_WATER_DRAINING"):
        return "cleaning"
    if state_name in ("DRYING", "DUST_BAG_DRYING"):
        return "drying"
    if state_name in ("AUTO_EMPTYING", "EMPTYING"):
        return "emptying"
    if state_name in ("WASHING_PAUSED", "DUST_BAG_DRYING_PAUSED"):
        return "pause"
    # SELF_WASH_BASE_STATUS (siid 4, piid 25) als Fallback im Docked-Zustand
    base_map = {1: "cleaning", 2: "drying", 4: "pause", 5: "cleaning", 6: "emptying"}
    if isinstance(wash_base_status, int) and wash_base_status in base_map:
        return base_map[wash_base_status]
    return "idle"


def valetudo_battery_status(state_name: str, charging_status: Any, battery: Any) -> str:
    if charging_status == 4 or state_name == "CHARGING_COMPLETED":
        return "charged"
    if charging_status == 1 or state_name in ("CHARGING", "SMART_CHARGING", "INTELLIGENT_RECHARGING"):
        return "charged" if battery == 100 else "charging"
    if valetudo_status(state_name) == "docked":
        return "charged" if battery == 100 else "charging"
    return "discharging"


class ValetudoBridge:
    """Valetudo-kompatible MQTT-Bruecke (Modus C) fuer Home Assistant & Karten-Clients."""

    def __init__(
        self,
        device: Device,
        cfg: dict[str, Any],
        loop: asyncio.AbstractEventLoop | None = None,
        *,
        map_min_interval: float = 1.0,
    ) -> None:
        self.dev = device
        self.loop = loop
        self.host = cfg.get("mqtt_host", "core-mosquitto")
        self.port = int(cfg.get("mqtt_port", 1883))
        self.user = cfg.get("mqtt_username") or None
        self.password = cfg.get("mqtt_password") or None
        self.name = str(cfg.get("device_name") or "Dreame").strip() or "Dreame"
        self.discovery = str(cfg.get("discovery_prefix") or "homeassistant").strip("/") or "homeassistant"
        self.topic_prefix = str(cfg.get("valetudo_topic_prefix") or "valetudo").strip("/") or "valetudo"
        self.language = str(cfg.get("valetudo_language") or "de").strip().lower() or "de"
        raw_id = str(cfg.get("valetudo_identifier") or "").strip() or self.name
        self.identifier = sanitize_identifier(raw_id)
        self.slug = f"valetudo_{self.identifier.lower()}"
        self.base = f"{self.topic_prefix}/{self.identifier}"
        self.client: mqtt.Client | None = None
        self.connected = False
        self._map_min_interval = map_min_interval
        self._last_map_sig: Any = None
        self._last_map_pub = 0.0
        self._map_timer: asyncio.TimerHandle | None = None
        self._last_segments: dict[str, str] | None = None
        self._geometry: MapGeometry | None = None
        # Spur der letzten Reinigung ueber einen Neustart hinweg weiterfuehren
        self._live_path: str = device.map_path
        self._last_live_blob: str = ""
        self._last_base_tr: str = ""
        self._last_status: str = ""
        self._announced: set[str] = set()
        self._command: tuple[str, str] = ("", "")

    # ------------------------------------------------------------------ setup
    def start(self) -> None:
        cid = f"dreame_local_valetudo_{self.identifier}"
        try:
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid)
        except (AttributeError, TypeError):  # paho < 2
            self.client = mqtt.Client(client_id=cid)
        if self.user:
            self.client.username_pw_set(self.user, self.password)
        self.client.will_set(f"{self.base}/$state", "lost", retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(2, 30)
        self.client.connect_async(self.host, self.port, keepalive=45)
        self.client.loop_start()
        log.info(
            "Valetudo-MQTT (Modus C) verbindet zu %s:%s (Topic: %s)",
            self.host,
            self.port,
            self.base,
        )

    def stop(self) -> None:
        if self._map_timer is not None:
            self._map_timer.cancel()
            self._map_timer = None
        if self.client:
            try:
                self.client.publish(f"{self.base}/$state", "lost", retain=True)
            except Exception:
                pass
            self.client.loop_stop()
            try:
                self.client.disconnect()
            except Exception:
                pass

    # --------------------------------------------------------------- callbacks
    def _command_topics(self) -> list[str]:
        topics = [
            f"{self.base}/BasicControlCapability/operation/set",
            f"{self.base}/FanSpeedControlCapability/preset/set",
            f"{self.base}/WaterUsageControlCapability/preset/set",
            f"{self.base}/OperationModeControlCapability/preset/set",
            f"{self.base}/CleanGenius/preset/set",
            f"{self.base}/CarpetModeControlCapability/enabled/set",
            f"{self.base}/KeyLockConfigurationCapability/enabled/set",
            f"{self.base}/ObstacleAvoidanceControlCapability/enabled/set",
            f"{self.base}/SpeakerVolumeControlCapability/value/set",
            f"{self.base}/DoNotDisturbCapability/enabled/set",
            f"{self.base}/DoNotDisturbCapability/start/set",
            f"{self.base}/DoNotDisturbCapability/end/set",
            f"{self.base}/MopDockMopAutoDryingControlCapability/enabled/set",
            f"{self.base}/MopDockMopDryingTimeControlCapability/duration/set",
            f"{self.base}/LocateCapability/locate/set",
            f"{self.base}/AutoEmptyDockManualTriggerCapability/trigger/set",
            f"{self.base}/MopDockCleanManualTriggerCapability/trigger/set",
            f"{self.base}/MapSegmentationCapability/clean/set",
            f"{self.base}/ZoneCleaningCapability/start/set",
        ]
        for sub, *_ in CONSUMABLES:
            topics.append(f"{self.base}/ConsumableMonitoringCapability/{sub}/reset/set")
        return topics

    def _on_connect(self, client, userdata, flags, rc, props=None) -> None:
        if getattr(rc, "value", rc) not in (0, "Success"):
            log.warning("Valetudo-MQTT-Verbindung abgelehnt: %s", rc)
            return
        log.info("Valetudo-MQTT verbunden (%s)", self.base)
        for topic in self._command_topics():
            client.subscribe(topic)
        self._run_in_loop(self._announce)

    def _announce(self) -> None:
        self.connected = True
        self._discovery()
        self.publish_state()
        self.publish_map(force=True)

    def _on_message(self, client, userdata, msg) -> None:
        payload = msg.payload.decode(errors="replace").strip()
        log.info("Valetudo-Kommando %s = %s", msg.topic, payload[:200])
        self._run_in_loop(self._dispatch, msg.topic, payload)

    def _dispatch(self, topic: str, payload: str) -> None:
        try:
            # _schedule() ordnet das Ergebnis diesem Kommando zu
            self._command = (topic.removeprefix(self.base + "/").removesuffix("/set"), payload[:200])
            if not self.handle_command(topic, payload):
                log.warning("Valetudo-Kommando nicht erkannt: %s = %s", topic, payload[:200])
                self._report_command(self._command, "rejected", "Unbekanntes Kommando oder ungueltiger Wert")
        except Exception as exc:
            log.exception("Valetudo-Kommando fehlgeschlagen")
            self._report_command(self._command, "failed", str(exc))

    def _run_in_loop(self, fn, *args) -> None:
        """paho ruft aus seinem eigenen Thread: Zustand und Timer gehoeren dem Eventloop."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if self.loop is None or running is self.loop:
            fn(*args)
        else:
            self.loop.call_soon_threadsafe(fn, *args)

    def _schedule(self, coro) -> None:
        if self.loop is not None:
            asyncio.run_coroutine_threadsafe(self._guarded(coro, self._command), self.loop)
        else:  # pragma: no cover - nur ohne Eventloop
            asyncio.run(self._guarded(coro, self._command))

    async def _guarded(self, coro, command: tuple[str, str]) -> None:
        """Ergebnis melden: angenommen, abgelehnt oder nicht ausgefuehrt."""
        try:
            code = rejected_code(await coro)
            if code is not None:
                raise CommandRejected(f"Roboter lehnt den Befehl ab (Code {code})")
        except Exception as exc:
            log.warning("Valetudo-Kommando nicht ausgefuehrt: %s: %s", command[0], exc)
            rejected = isinstance(exc, (CommandRejected, ValueError))
            self._report_command(command, "rejected" if rejected else "failed", str(exc))
        else:
            self._report_command(command, "ok", None)

    def _report_command(self, command: tuple[str, str], result: str, error: str | None) -> None:
        if not (self.client and self.connected):
            return
        self.client.publish(f"{self.base}/LastCommand", json.dumps({
            "result": result,
            "command": command[0],
            "value": command[1],
            "error": error,
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }, ensure_ascii=False), retain=True)

    # ---------------------------------------------------------------- commands
    def handle_command(self, topic: str, payload: str) -> bool:
        """Eingehendes Valetudo-MQTT-Kommando verarbeiten; True wenn erkannt."""
        prefix = self.base + "/"
        if not topic.startswith(prefix):
            return False
        rest = topic[len(prefix):]

        if rest == "BasicControlCapability/operation/set":
            op = payload.upper()
            action_map = {
                "START": "START",
                "STOP": "STOP",
                "PAUSE": "PAUSE",
                "HOME": "CHARGE",
                "LOCATE": "LOCATE",
            }
            if op in action_map:
                if op == "START" and not self.dev.is_paused():
                    self._live_path = ""
                self._schedule(self.dev.action(action_map[op]))
                return True
            return False

        if rest == "LocateCapability/locate/set":
            if payload.upper() in ("PERFORM", "ON", "1", ""):
                self._schedule(self.dev.action("LOCATE"))
                return True
            return False

        if rest == "AutoEmptyDockManualTriggerCapability/trigger/set":
            if payload.upper() in ("PERFORM", "ON", "1", ""):
                self._schedule(self.dev.action("START_AUTO_EMPTY"))
                return True
            return False

        if rest == "MopDockCleanManualTriggerCapability/trigger/set":
            if payload.upper() in ("PERFORM", "ON", "1", ""):
                self._schedule(self.dev.action("START_WASHING"))
                return True
            return False

        if rest == "FanSpeedControlCapability/preset/set":
            val = VALETUDO_TO_DREAME_FAN.get(payload.lower())
            if val is not None:
                self._schedule(self.dev.set_property("SUCTION_LEVEL", val))
                return True
            return False

        if rest == "WaterUsageControlCapability/preset/set":
            val = VALETUDO_TO_DREAME_WATER.get(payload.lower())
            if val is not None:
                self._schedule(self.dev.set_property("WATER_VOLUME", val))
                return True
            return False

        if rest == "OperationModeControlCapability/preset/set":
            val = VALETUDO_TO_DREAME_MODE.get(payload.lower())
            if val is not None:
                self._schedule(self.dev.set_cleaning_mode(val))
                return True
            return False

        if rest == "CleanGenius/preset/set":
            val = CLEANGENIUS_VALUES.get(payload.lower())
            if val is not None:
                self._schedule(self.dev.set_cleangenius(val))
                return True
            return False

        if rest == "CarpetModeControlCapability/enabled/set":
            val = _parse_bool_payload(payload)
            if val is not None:
                self._schedule(self.dev.set_property("CARPET_BOOST", val))
                return True
            return False

        if rest == "KeyLockConfigurationCapability/enabled/set":
            val = _parse_bool_payload(payload)
            if val is not None:
                self._schedule(self.dev.set_property("CHILD_LOCK", val))
                return True
            return False

        if rest == "ObstacleAvoidanceControlCapability/enabled/set":
            val = _parse_bool_payload(payload)
            if val is not None:
                self._schedule(self.dev.change("OBSTACLE_AVOIDANCE", int(val)))
                return True
            return False

        if rest == "SpeakerVolumeControlCapability/value/set":
            if payload.isdecimal() and int(payload) <= 100:
                self._schedule(self.dev.change("VOLUME", int(payload)))
                return True
            return False

        if rest == "DoNotDisturbCapability/enabled/set":
            val = _parse_bool_payload(payload)
            if val is not None:
                self._schedule(self.dev.set_dnd(enabled=val))
                return True
            return False

        if rest in ("DoNotDisturbCapability/start/set", "DoNotDisturbCapability/end/set"):
            self._schedule(self.dev.set_dnd(**{rest.split("/")[1]: payload}))
            return True

        if rest == "MopDockMopAutoDryingControlCapability/enabled/set":
            val = _parse_bool_payload(payload)
            if val is not None:
                self._schedule(self.dev.set_switch_setting("AutoDry", int(val)))
                return True
            return False

        if rest == "MopDockMopDryingTimeControlCapability/duration/set":
            val = DRYING_TIME_VALUES.get(payload.lower())
            if val is not None:
                self._schedule(self.dev.change("DRYING_TIME", val))
                return True
            return False

        if rest == "MapSegmentationCapability/clean/set":
            self._schedule(self._clean_segments(payload))
            return True

        if rest == "ZoneCleaningCapability/start/set":
            self._schedule(self._clean_zones(payload))
            return True

        if rest.startswith("ConsumableMonitoringCapability/") and rest.endswith("/reset/set"):
            sub = rest[len("ConsumableMonitoringCapability/") : -len("/reset/set")]
            if payload.upper() in ("PERFORM", "ON", "1", ""):
                for c_sub, _key, _label, _tprop, _pprop, _full, action in CONSUMABLES:
                    if c_sub == sub:
                        self._schedule(self.dev.action(action))
                        return True
            return False

        return False

    async def _clean_segments(self, raw_payload: str) -> Any:
        try:
            body = json.loads(raw_payload)
        except ValueError:
            raise ValueError("Ungueltiges Segment-JSON") from None
        if not isinstance(body, dict):
            raise ValueError("Segmentreinigung erwartet ein JSON-Objekt")
        raw_ids = body.get("segment_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ValueError("Segmentreinigung ohne segment_ids")
        ids: list[int] = []
        for item in raw_ids:
            try:
                rid = int(item)
            except (TypeError, ValueError):
                continue
            if rid > 0 and rid not in ids:
                ids.append(rid)
        if not ids:
            raise ValueError("Segmentreinigung ohne gueltige segment_ids")
        iterations = _clamp_iterations(body.get("iterations"))
        custom_order = bool(body.get("customOrder"))
        fan_value = self.dev.get("SUCTION_LEVEL")
        fan = int(fan_value if fan_value is not None else 2)
        water = int(self.dev.get("WATER_VOLUME") or 2)
        selects = [
            [rid, iterations, fan, water, (idx + 1 if custom_order else 1)]
            for idx, rid in enumerate(ids)
        ]
        params = {
            "did": self.dev.did,
            "siid": 4,
            "aiid": 1,
            "in": [
                {"piid": 1, "value": 18},  # SEGMENT_CLEANING
                {"piid": 10, "value": json.dumps({"selects": selects}, separators=(",", ":"))},
            ],
        }
        self._live_path = ""
        self.dev.clear_map_path()
        await self.dev.ensure_saved_map()
        res = await self.dev.send("action", params, timeout=20)
        events.add("valetudo_segment_clean", ids=ids, iterations=iterations, result=res)
        return res

    async def _clean_zones(self, raw_payload: str) -> Any:
        try:
            body = json.loads(raw_payload)
        except ValueError:
            raise ValueError("Ungueltiges Zonen-JSON") from None
        if not isinstance(body, dict):
            raise ValueError("Zonenreinigung erwartet ein JSON-Objekt")
        zones = body.get("zones")
        if not isinstance(zones, list) or not zones:
            raise ValueError("Zonenreinigung ohne zones")
        geom = self._ensure_geometry()
        if geom is None:
            raise RuntimeError("Zonenreinigung nicht moeglich: noch keine Karte geladen")
        iterations = _clamp_iterations(body.get("iterations"))
        areas: list[list[int]] = []
        for zone in zones:
            if not isinstance(zone, dict):
                continue
            points = zone.get("points")
            if not isinstance(points, dict):
                continue
            box = geom.zone_cm_to_dreame_mm(points)
            if box is None:
                continue
            for _ in range(iterations):
                areas.append(list(box))
        if not areas:
            raise ValueError("Zonenreinigung ohne gueltige Zone")
        params = {
            "did": self.dev.did,
            "siid": 4,
            "aiid": 1,
            "in": [
                {"piid": 1, "value": 19},  # ZONE_CLEANING
                {"piid": 10, "value": json.dumps({"areas": areas}, separators=(",", ":"))},
            ],
        }
        self._live_path = ""
        self.dev.clear_map_path()
        await self.dev.ensure_saved_map()
        res = await self.dev.send("action", params, timeout=20)
        events.add("valetudo_zone_clean", areas=areas, iterations=iterations, result=res)
        return res

    # --------------------------------------------------------------- discovery
    def _device_block(self) -> dict[str, Any]:
        return {
            "identifiers": [self.slug],
            "name": self.name,
            "manufacturer": "Dreame",
            "model": self.dev.model,
            "sw_version": self.dev.ver or "Dreame-local",
        }

    def _announce_entity(self, component: str, suffix: str, payload: dict[str, Any]) -> None:
        uid = self.slug
        obj_id = f"{uid}_{suffix}" if suffix else uid
        payload.setdefault("unique_id", obj_id)
        payload.setdefault("default_entity_id", f"{component}.{obj_id}")
        payload.setdefault("device", self._device_block())
        payload.setdefault("availability_topic", f"{self.base}/$state")
        if payload["availability_topic"] is None:
            del payload["availability_topic"]
        else:
            payload.setdefault("payload_available", "ready")
            payload.setdefault("payload_not_available", "lost")
        self.client.publish(
            f"{self.discovery}/{component}/{uid}/{obj_id}/config",
            json.dumps(payload, ensure_ascii=False),
            retain=True,
        )

    def _optional_entities(self) -> list[tuple[str, str, str, str | None, dict[str, Any]]]:
        """(Art, Suffix, Thema, Wert, Discovery) fuer alles, was nicht jedes Modell hat."""
        on_off = {None: None, False: "OFF", True: "ON"}
        config = {"entity_category": "config"}
        out: list[tuple[str, str, str, str | None, dict[str, Any]]] = []

        def add(component: str, suffix: str, topic: str, value: Any, **extra: Any) -> None:
            out.append((component, suffix, f"{self.base}/{topic}", value, extra))

        for topic, suffix, name, icon, prop, names in DOCK_COMPONENTS:
            raw = self.dev.get(prop)
            add("sensor", f"{suffix}_dock_component", f"DockComponentStateAttribute/{topic}",
                None if raw is None else names.get(raw, "unknown"),
                name=f"{name} Dock Component", icon=icon, entity_category="diagnostic")

        volume = self.dev.get("VOLUME")
        add("number", "speaker_volume", "SpeakerVolumeControlCapability/value",
            None if volume is None else str(volume),
            name="Speaker volume", icon="mdi:volume-source", min=0, max=100, unit_of_measurement="%", **config)

        avoid = self.dev.get("OBSTACLE_AVOIDANCE")
        add("switch", "obstacle_avoidance", "ObstacleAvoidanceControlCapability/enabled",
            on_off[None if avoid is None else avoid == 1],
            name="Obstacle Avoidance", icon="mdi:cable-data", **config)

        dnd = self.dev.dnd() or {}
        add("switch", "do_not_disturb", "DoNotDisturbCapability/enabled", on_off[dnd.get("enabled")],
            name="Do not disturb", icon="mdi:minus-circle-off", **config)
        for key in ("start", "end"):
            add("text", f"do_not_disturb_{key}", f"DoNotDisturbCapability/{key}", dnd.get(key),
                name=f"Do not disturb {key}", icon="mdi:clock-outline", min=5, max=5,
                pattern=r"^([01]\d|2[0-3]):[0-5]\d$", **config)

        dry = self.dev.switch_setting("AutoDry") if self.dev.has_wash_base() else None
        add("switch", "mop_auto_drying", "MopDockMopAutoDryingControlCapability/enabled",
            on_off[None if dry is None else dry == 1],
            name="Mop auto drying", icon="mdi:hair-dryer", **config)
        add("select", "mop_drying_time", "MopDockMopDryingTimeControlCapability/duration",
            DRYING_TIMES.get(self.dev.get("DRYING_TIME")) if self.dev.has_wash_base() else None,
            name="Mop drying time", icon="mdi:timer-sand", options=list(DRYING_TIME_VALUES), **config)
        return out

    def _publish_optional(self) -> None:
        """Werte melden; angekuendigt wird erst, was dieser Roboter wirklich meldet."""
        for component, suffix, topic, value, extra in self._optional_entities():
            if value is None:
                continue
            if suffix not in self._announced:
                self._announced.add(suffix)
                payload = {"state_topic": topic, **extra}
                if component != "sensor":
                    payload["command_topic"] = f"{topic}/set"
                self._announce_entity(component, suffix, payload)
            self.client.publish(topic, value, retain=True)

    def _publish_last_cleaning(self) -> None:
        """Letzter abgeschlossener Lauf; ohne Meldung des Roboters kein Sensor."""
        run = next(iter(self.dev.history.runs()), None)
        if run is None:
            return
        topic = f"{self.base}/LastCleaning"
        if "last_cleaning" not in self._announced:
            self._announced.add("last_cleaning")
            self._announce_entity("sensor", "last_cleaning", {
                "name": "Last cleaning",
                "state_topic": topic,
                "value_template": "{{ value_json.start }}",
                "json_attributes_topic": topic,
                "device_class": "timestamp",
                "icon": "mdi:history",
            })
        start = datetime.fromtimestamp(run["start"], timezone.utc).isoformat()
        self.client.publish(topic, json.dumps({**run, "start": start}), retain=True)

    def _discovery(self) -> None:
        assert self.client
        self._announced.clear()
        uid = self.slug
        cfg = self._announce_entity

        # Vacuum (schema: state)
        cfg(
            "vacuum",
            "",
            {
                "name": None,
                "schema": "state",
                "state_topic": f"{self.base}/hass/{uid}_vacuum/state",
                "command_topic": f"{self.base}/BasicControlCapability/operation/set",
                "set_fan_speed_topic": f"{self.base}/FanSpeedControlCapability/preset/set",
                "fan_speed_list": ["low", "medium", "high", "max"],
                "supported_features": ["start", "stop", "pause", "return_home", "fan_speed", "locate"],
                "payload_start": "START",
                "payload_stop": "STOP",
                "payload_pause": "PAUSE",
                "payload_return_to_base": "HOME",
                "payload_locate": "LOCATE",
            },
        )

        # Map Camera (PNG + zTXt ValetudoMap)
        cfg(
            "camera",
            "map_data",
            {
                "name": "Map data",
                "topic": f"{self.base}/MapData/map-data-hass",
            },
        )

        # Map Segments Sensor (state = count, attributes = {id: name})
        cfg(
            "sensor",
            "map_segments",
            {
                "name": "Map segments",
                "state_topic": f"{self.base}/MapData/segments",
                "value_template": "{{ value_json | length }}",
                "json_attributes_topic": f"{self.base}/MapData/segments",
                "icon": "mdi:vector-selection",
            },
        )

        # Gibt es in Valetudo nicht: Ergebnis des letzten MQTT-Kommandos
        cfg(
            "sensor",
            "last_command",
            {
                "name": "Last command",
                "state_topic": f"{self.base}/LastCommand",
                "value_template": "{{ value_json.result }}",
                "json_attributes_topic": f"{self.base}/LastCommand",
                "device_class": "enum",
                "options": ["ok", "rejected", "failed"],
                "entity_category": "diagnostic",
                "icon": "mdi:message-alert-outline",
                # Auch lesbar, wenn das Kommando scheiterte, weil der Roboter weg ist
                "availability_topic": None,
            },
        )

        # Core state & telemetry sensors
        sensor_specs: list[tuple[str, str, str, dict[str, Any]]] = [
            (
                "battery_level",
                "Battery level",
                f"{self.base}/BatteryStateAttribute/level",
                {"device_class": "battery", "unit_of_measurement": "%", "state_class": "measurement"},
            ),
            ("error", "Error", f"{self.base}/StatusStateAttribute/error", {"icon": "mdi:alert"}),
            ("status_flag", "Status flag", f"{self.base}/StatusStateAttribute/flag", {"icon": "mdi:flag"}),
            ("dock_status", "Dock status", f"{self.base}/DockStatusStateAttribute/status", {"icon": "mdi:home-circle"}),
            (
                "current_statistics_area",
                "Current statistics area",
                f"{self.base}/CurrentStatisticsCapability/area",
                {"unit_of_measurement": "cm²", "state_class": "measurement", "icon": "mdi:texture-box"},
            ),
            (
                "current_statistics_time",
                "Current statistics time",
                f"{self.base}/CurrentStatisticsCapability/time",
                {"device_class": "duration", "unit_of_measurement": "s", "state_class": "measurement"},
            ),
            (
                "total_statistics_area",
                "Total statistics area",
                f"{self.base}/TotalStatisticsCapability/area",
                {"unit_of_measurement": "cm²", "state_class": "total_increasing", "icon": "mdi:texture-box"},
            ),
            (
                "total_statistics_time",
                "Total statistics time",
                f"{self.base}/TotalStatisticsCapability/time",
                {"device_class": "duration", "unit_of_measurement": "s", "state_class": "total_increasing"},
            ),
            (
                "total_statistics_count",
                "Total statistics count",
                f"{self.base}/TotalStatisticsCapability/count",
                {"state_class": "total_increasing", "icon": "mdi:counter"},
            ),
        ]
        for suffix, name, topic, extra in sensor_specs:
            cfg("sensor", suffix, {"name": name, "state_topic": topic, **extra})

        # Consumables + Reset buttons
        for sub, ha_key, label, *_ in CONSUMABLES:
            cfg(
                "sensor",
                ha_key,
                {
                    "name": label,
                    "state_topic": f"{self.base}/ConsumableMonitoringCapability/{sub}",
                    "unit_of_measurement": "min",
                    "entity_category": "diagnostic",
                    "icon": "mdi:progress-wrench",
                },
            )
            cfg(
                "button",
                f"reset_{ha_key}_consumable",
                {
                    "name": f"Reset {label}",
                    "command_topic": f"{self.base}/ConsumableMonitoringCapability/{sub}/reset/set",
                    "payload_press": "PERFORM",
                    "entity_category": "config",
                    "icon": "mdi:restart",
                },
            )

        # Selects: fan, water, mode
        select_specs = (
            ("fan", "Fan", f"{self.base}/FanSpeedControlCapability/preset", ["low", "medium", "high", "max"]),
            ("water", "Water", f"{self.base}/WaterUsageControlCapability/preset", ["low", "medium", "high"]),
            (
                "mode",
                "Operation mode",
                f"{self.base}/OperationModeControlCapability/preset",
                ["vacuum", "mop", "vacuum_and_mop", "vacuum_then_mop"],
            ),
            ("cleangenius", "CleanGenius", f"{self.base}/CleanGenius/preset", list(CLEANGENIUS_VALUES)),
        )
        for suffix, name, topic, options in select_specs:
            cfg(
                "select",
                suffix,
                {
                    "name": name,
                    "options": options,
                    "state_topic": topic,
                    "command_topic": f"{topic}/set",
                },
            )

        # Switches: carpet mode, key lock
        for suffix, name, topic in (
            ("carpet_mode", "Carpet mode", f"{self.base}/CarpetModeControlCapability/enabled"),
            ("lock_keys", "Lock keys", f"{self.base}/KeyLockConfigurationCapability/enabled"),
        ):
            cfg(
                "switch",
                suffix,
                {
                    "name": name,
                    "state_topic": topic,
                    "command_topic": f"{topic}/set",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "entity_category": "config",
                },
            )

        # Action buttons
        for suffix, name, topic in (
            ("locate", "Locate", f"{self.base}/LocateCapability/locate/set"),
            ("auto_empty", "Auto empty", f"{self.base}/AutoEmptyDockManualTriggerCapability/trigger/set"),
            ("mop_dock_clean", "Mop dock clean", f"{self.base}/MopDockCleanManualTriggerCapability/trigger/set"),
        ):
            cfg(
                "button",
                suffix,
                {
                    "name": name,
                    "command_topic": topic,
                    "payload_press": "PERFORM",
                },
            )

    # ------------------------------------------------------------------- state
    def publish_state(self) -> None:
        if not (self.client and self.connected):
            return
        c = self.client
        state_code = self.dev.get("STATE")
        state_name = STATE_NAMES.get(state_code, "UNKNOWN") if state_code is not None else "UNKNOWN"
        snap = self.dev.snapshot()
        error_name = snap.get("error")

        status = valetudo_status(state_name)
        flag = valetudo_status_flag(state_name, self.dev.get("TASK_STATUS"), self.dev.get("CLEANING_PAUSED"))
        dock_status = valetudo_dock_status(state_name, self.dev.get("SELF_WASH_BASE_STATUS"), error_name)
        battery = self.dev.get("BATTERY_LEVEL")
        battery_status = valetudo_battery_status(state_name, self.dev.get("CHARGING_STATUS"), battery)
        has_wash_base = (
            self.dev.get("SELF_WASH_BASE_STATUS") is not None
            or self.dev.get("DRYING_TIME") is not None
            or self.dev.get("MOP_IN_STATION") is not None
        )
        error_text = valetudo_error_text(
            error_name,
            state_name=state_name,
            has_wash_base=has_wash_base,
            charging=battery_status in ("charging", "charged"),
        )
        # Neuer Lauf (von docked/idle nach cleaning mit frischer Flaeche): Live-Spur leeren.
        cleaned_area = self.dev.get("CLEANED_AREA")
        cleaning_time = self.dev.get("CLEANING_TIME")
        if (
            status == "cleaning"
            and self._last_status in ("docked", "idle", "")
            and (cleaned_area in (None, 0) or cleaning_time in (None, 0, 1))
        ):
            self._live_path = ""
        self._last_status = status

        self._absorb_live_path()

        fan = DREAME_TO_VALETUDO_FAN.get(self.dev.get("SUCTION_LEVEL"))
        water = DREAME_TO_VALETUDO_WATER.get(self.dev.get("WATER_VOLUME"))
        mode = DREAME_TO_VALETUDO_MODE.get(self.dev.cleaning_mode())

        c.publish(f"{self.base}/$state", "ready" if self.dev.online else "lost", retain=True)
        c.publish(f"{self.base}/StatusStateAttribute/status", status, retain=True)
        c.publish(f"{self.base}/StatusStateAttribute/flag", flag, retain=True)
        c.publish(f"{self.base}/StatusStateAttribute/error", error_text, retain=True)
        c.publish(f"{self.base}/DockStatusStateAttribute/status", dock_status, retain=True)
        c.publish(f"{self.base}/BatteryStateAttribute/status", battery_status, retain=True)
        if battery is not None:
            c.publish(f"{self.base}/BatteryStateAttribute/level", str(battery), retain=True)

        vac_state: dict[str, Any] = {"state": status}
        if fan:
            vac_state["fan_speed"] = fan
        c.publish(f"{self.base}/hass/{self.slug}_vacuum/state", json.dumps(vac_state), retain=True)

        if fan:
            c.publish(f"{self.base}/FanSpeedControlCapability/preset", fan, retain=True)
        if water:
            c.publish(f"{self.base}/WaterUsageControlCapability/preset", water, retain=True)
        if mode:
            c.publish(f"{self.base}/OperationModeControlCapability/preset", mode, retain=True)

        genius = CLEANGENIUS_NAMES.get(self.dev.cleangenius())
        if genius:
            c.publish(f"{self.base}/CleanGenius/preset", genius, retain=True)

        carpet = self.dev.get("CARPET_BOOST")
        if carpet is not None:
            c.publish(f"{self.base}/CarpetModeControlCapability/enabled", "ON" if carpet else "OFF", retain=True)
        lock = self.dev.get("CHILD_LOCK")
        if lock is not None:
            c.publish(f"{self.base}/KeyLockConfigurationCapability/enabled", "ON" if lock else "OFF", retain=True)

        self._publish_optional()
        self._publish_last_cleaning()

        if cleaned_area is not None:
            c.publish(f"{self.base}/CurrentStatisticsCapability/area", str(int(round(float(cleaned_area) * 10000))), retain=True)
        if cleaning_time is not None:
            c.publish(f"{self.base}/CurrentStatisticsCapability/time", str(int(round(float(cleaning_time) * 60))), retain=True)
        total_area = self.dev.get("TOTAL_CLEANED_AREA")
        if total_area is not None:
            c.publish(f"{self.base}/TotalStatisticsCapability/area", str(int(round(float(total_area) * 10000))), retain=True)
        total_time = self.dev.get("TOTAL_CLEANING_TIME")
        if total_time is not None:
            c.publish(f"{self.base}/TotalStatisticsCapability/time", str(int(round(float(total_time) * 60))), retain=True)
        total_count = self.dev.get("CLEANING_COUNT")
        if total_count is not None:
            c.publish(f"{self.base}/TotalStatisticsCapability/count", str(int(total_count)), retain=True)

        for sub, _key, _label, time_prop, pct_prop, full_min, _action in CONSUMABLES:
            minutes = _consumable_minutes(self.dev.get(time_prop), self.dev.get(pct_prop), full_min)
            if minutes is not None:
                c.publish(f"{self.base}/ConsumableMonitoringCapability/{sub}", str(minutes), retain=True)

        self.publish_map(force=False)

    # --------------------------------------------------------------------- map
    def _room_name_overrides(self) -> tuple[tuple[int, int] | None, dict[str, str]]:
        path = self.dev.data_dir / "room_names.json"
        try:
            st = path.stat()
            data = json.loads(path.read_text())
            if isinstance(data, dict):
                return (st.st_mtime_ns, st.st_size), {str(k): str(v) for k, v in data.items()}
        except (OSError, ValueError):
            pass
        return None, {}

    def _absorb_live_path(self) -> None:
        """Inkrementelle Pfadsegmente (tr) aus Live-P-Frames (6.1) sammeln.

        Bei aktiver Live-Karte (Upload 0/1) fuellt ``main.py`` ``device.map_path``
        nicht, sodass ohne eigene Sammlung jeder P-Frame die Spur des vorherigen
        ersetzen wuerde.
        """
        live_prop = self.dev.props.get("6.1")
        if not isinstance(live_prop, str) or not live_prop or live_prop == self._last_live_blob:
            return
        self._last_live_blob = live_prop
        try:
            lraw = decode_frame(live_prop)
            lw = int.from_bytes(lraw[19:21], "little")
            lh = int.from_bytes(lraw[21:23], "little")
            if len(lraw) <= HEADER + lw * lh:
                return
            linfo = json.loads(lraw[HEADER + lw * lh :].decode("utf-8"))
            tr = linfo.get("tr") if isinstance(linfo, dict) else None
            if isinstance(tr, str) and tr and not self._live_path.endswith(tr):
                self._live_path = trim_path(self._live_path + tr, MAX_LIVE_PATH)
        except (ValueError, UnicodeDecodeError):
            pass

    def _map_signature(self, root: Path, names_stamp: tuple[int, int] | None) -> tuple[Any, ...]:
        file_stamps = []
        for name in ("0", "1", "9", "9.frame"):
            p = root / name
            try:
                st = p.stat()
                file_stamps.append((name, st.st_mtime_ns, st.st_size))
            except OSError:
                file_stamps.append((name, 0, 0))
        live_prop = self.dev.props.get("6.1")
        return (
            tuple(file_stamps),
            live_prop if isinstance(live_prop, str) else "",
            self._live_path,
            names_stamp,
        )

    def _ensure_geometry(self) -> MapGeometry | None:
        if self._geometry is not None:
            return self._geometry
        decoded, _saved = load_active_map_with_saved(self.dev.upload_root(), self.dev.props.get("6.1"))
        if not decoded:
            return None
        raw, width, height, info = decoded
        _, _, _, geom = build_valetudo_map(raw, width, height, info)
        self._geometry = geom
        return geom

    def publish_map(self, *, force: bool = False) -> bool:
        """Karte als ValetudoMap-PNG + Segmentliste publizieren; True wenn gesendet."""
        if not (self.client and self.connected):
            return False
        root = self.dev.upload_root()
        names_stamp, overrides = self._room_name_overrides()
        sig = self._map_signature(root, names_stamp)
        if not force and sig == self._last_map_sig:
            return False
        now = time.monotonic()
        if not force and self._last_map_pub and (now - self._last_map_pub) < self._map_min_interval:
            if self.loop is not None and self._map_timer is None:
                delay = max(0.05, self._map_min_interval - (now - self._last_map_pub))

                def _deferred() -> None:
                    self._map_timer = None
                    self.publish_map(force=False)

                self._map_timer = self.loop.call_later(delay, _deferred)
            return False
        if self._map_timer is not None:
            self._map_timer.cancel()
            self._map_timer = None
        live_prop = self.dev.props.get("6.1")
        decoded, saved = load_active_map_with_saved(root, live_prop if isinstance(live_prop, str) else None)
        if not decoded:
            return False
        raw, width, height, info = decoded
        base_tr = info.get("tr") if isinstance(info.get("tr"), str) else ""
        if base_tr and base_tr != self._last_base_tr:
            # Vollstaendiger I-Frame (z. B. neuer 0/1-Upload) uebernimmt seine Spur.
            self._last_base_tr = base_tr
            if len(base_tr) >= len(self._live_path):
                self._live_path = trim_path(base_tr, MAX_LIVE_PATH)
        try:
            _vmap, png_bytes, segments, geom = build_valetudo_map(
                raw,
                width,
                height,
                info,
                live_blob=live_prop if isinstance(live_prop, str) else None,
                # nicht device.map_path: das waechst nicht mehr, sobald der Roboter
                # eine Live-Karte hochlaedt, und die Spur bliebe stehen
                map_path=self._live_path,
                room_name_overrides=overrides,
                saved_raw=saved[0] if saved else None,
                saved_info=saved[3] if saved else None,
                language=self.language,
            )
        except Exception:
            log.exception("Valetudo-Karte konnte nicht erzeugt werden")
            return False

        self._geometry = geom
        self._last_map_sig = sig
        self._last_map_pub = now
        self.client.publish(f"{self.base}/MapData/map-data-hass", png_bytes, retain=True)
        if force or segments != self._last_segments:
            self._last_segments = segments
            self.client.publish(
                f"{self.base}/MapData/segments",
                json.dumps(segments, ensure_ascii=False),
                retain=True,
            )
        return True


def _parse_bool_payload(payload: str) -> bool | None:
    low = payload.strip().lower()
    if low in ("on", "true", "1", "yes"):
        return True
    if low in ("off", "false", "0", "no"):
        return False
    return None


def _clamp_iterations(value: Any) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 1
    return max(1, min(3, n))


def _consumable_minutes(hours_left: Any, pct_left: Any, full_minutes: int) -> int | None:
    if hours_left is not None:
        try:
            return max(0, int(round(float(hours_left) * 60)))
        except (TypeError, ValueError):
            pass
    if pct_left is not None:
        try:
            return max(0, int(round(float(pct_left) * full_minutes / 100.0)))
        except (TypeError, ValueError):
            pass
    return None
