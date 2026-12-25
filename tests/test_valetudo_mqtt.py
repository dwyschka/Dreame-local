"""Unit tests for Valetudo-compatible MQTT bridge (Mode C)."""
import asyncio
import base64
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from device import Device
from valetudo import (
    ValetudoBridge,
    valetudo_battery_status,
    valetudo_dock_status,
    valetudo_error_text,
    valetudo_status,
    valetudo_status_flag,
)


class FakeMqttClient:
    def __init__(self) -> None:
        self.published: list[tuple[str, bytes | str, bool]] = []
        self.subscribed: list[str] = []

    def publish(self, topic: str, payload, retain: bool = False):
        self.published.append((topic, payload, retain))

    def subscribe(self, topic: str):
        self.subscribed.append(topic)

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def last(self, topic: str):
        for t, p, _r in reversed(self.published):
            if t == topic:
                return p
        return None


def make_saved_map(data_dir: Path, uid: str = "u1", did: str = "12345") -> None:
    raw = bytearray(27)
    raw[0:2] = (24).to_bytes(2, "little")
    raw[17:19] = (50).to_bytes(2, "little")
    raw[19:21] = (4).to_bytes(2, "little")
    raw[21:23] = (4).to_bytes(2, "little")
    raw[23:25] = (-1000).to_bytes(2, "little", signed=True)
    raw[25:27] = (-500).to_bytes(2, "little", signed=True)
    # 4x4: room 1 and room 2
    pixels = bytes([1, 1, 2, 2] * 4)
    info = {"seg_inf": {"1": {"name": base64.b64encode(b"Flur").decode()}}}
    blob = base64.b64encode(zlib.compress(bytes(raw) + pixels + json.dumps(info).encode())).decode()
    path = data_dir / "uploads" / "ali_dreame" / uid / did / "9"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"curr_id": 24, "mapstr": [{"map": blob}]}))


def png_map(png: bytes) -> dict:
    """The ValetudoMap JSON inside the PNG's zTXt chunk."""
    pos = 8
    while pos < len(png):
        n = struct.unpack("!I", png[pos : pos + 4])[0]
        if png[pos + 4 : pos + 8] == b"zTXt":
            _, rest = png[pos + 8 : pos + 8 + n].split(b"\x00", 1)
            return json.loads(zlib.decompress(rest[1:]).decode())
        pos += 12 + n
    raise AssertionError("no zTXt chunk")


def pframe(tr: str, x: int, y: int) -> str:
    raw = bytearray(27)
    raw[4:5] = b"P"
    raw[5:7] = x.to_bytes(2, "little", signed=True)
    raw[7:9] = y.to_bytes(2, "little", signed=True)
    return base64.b64encode(zlib.compress(bytes(raw) + json.dumps({"tr": tr}).encode())).decode()


class ValetudoHelperTests(unittest.TestCase):
    def test_state_and_dock_mappings(self):
        self.assertEqual(valetudo_status("SWEEPING"), "cleaning")
        self.assertEqual(valetudo_status("DRYING"), "docked")
        self.assertEqual(valetudo_status("WASHING"), "docked")
        self.assertEqual(valetudo_status("RETURNING_TO_WASH"), "returning")
        self.assertEqual(valetudo_status_flag("WASHING", 1, 0), "resumable")
        self.assertEqual(valetudo_status_flag("CHARGING", 1, 0), "resumable")
        self.assertEqual(valetudo_status_flag("CLEAN_ADD_WATER", 1, 0), "resumable")
        self.assertEqual(valetudo_status_flag("WASHING", 0, 0), "none")
        self.assertEqual(valetudo_status_flag("CHARGING", 0, 0), "none")
        self.assertEqual(valetudo_status_flag("BUILDING", 0, 0), "mapping")
        self.assertEqual(valetudo_error_text("REMOVE_MOP", state_name="DRYING"), "No error")
        self.assertEqual(valetudo_error_text("REMOVE_MOP", state_name="CHARGING", has_wash_base=True), "No error")
        self.assertEqual(valetudo_error_text("REMOVE_MOP", state_name="CHARGING", has_wash_base=False), "remove_mop")
        self.assertEqual(valetudo_error_text("BATTERY_LOW", charging=True), "No error")
        self.assertEqual(valetudo_error_text("BRUSH", state_name="ERROR"), "brush")
        self.assertEqual(valetudo_dock_status("DRYING", 0, None), "drying")
        self.assertEqual(valetudo_dock_status("WASHING", 0, None), "cleaning")
        self.assertEqual(valetudo_dock_status("AUTO_EMPTYING", 0, None), "emptying")
        self.assertEqual(valetudo_dock_status("CHARGING", 2, None), "drying")
        self.assertEqual(valetudo_dock_status("CHARGING", 0, "DOCK_ERROR"), "error")
        self.assertEqual(valetudo_battery_status("CHARGING", 1, 80), "charging")
        self.assertEqual(valetudo_battery_status("CHARGING_COMPLETED", 4, 100), "charged")
        self.assertEqual(valetudo_battery_status("SWEEPING", 2, 70), "discharging")


class ValetudoBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.sent: list[tuple[str, dict]] = []

        async def fake_publish(topic: str, payload: str) -> int:
            return 1

        self.dev = Device("12345", "u1", "dreame.vacuum.r2469a", "eu", fake_publish, data_dir=self.data_dir)
        self.dev.online = True
        self.dev.ver = "4.3.9_1642"

        async def fake_send(method: str, params, timeout: float = 8.0):
            self.sent.append((method, params))
            return {"code": 0}

        self.dev.send = fake_send  # type: ignore[method-assign]
        self.client = FakeMqttClient()
        self.bridge = ValetudoBridge(
            self.dev,
            {
                "mqtt_host": "localhost",
                "device_name": "Staubsauger OG",
                "valetudo_topic_prefix": "valetudo",
                "valetudo_identifier": "DreameOG",
                "discovery_prefix": "homeassistant",
            },
            loop=asyncio.get_running_loop(),
            map_min_interval=0.0,
        )
        self.bridge.client = self.client  # type: ignore[assignment]
        self.bridge._on_connect(self.client, None, None, 0)

    async def asyncTearDown(self) -> None:
        self.bridge.stop()
        self.tmp.cleanup()

    async def test_discovery_publishes_valetudo_entities(self):
        topics = [t for t, _, _ in self.client.published]
        self.assertIn("homeassistant/vacuum/valetudo_dreameog/valetudo_dreameog/config", topics)
        self.assertIn("homeassistant/camera/valetudo_dreameog/valetudo_dreameog_map_data/config", topics)
        self.assertIn("homeassistant/sensor/valetudo_dreameog/valetudo_dreameog_map_segments/config", topics)
        self.assertIn("homeassistant/sensor/valetudo_dreameog/valetudo_dreameog_dock_status/config", topics)
        self.assertIn("homeassistant/button/valetudo_dreameog/valetudo_dreameog_reset_main_brush_consumable/config", topics)

        cam_cfg = json.loads(
            self.client.last("homeassistant/camera/valetudo_dreameog/valetudo_dreameog_map_data/config")
        )
        self.assertEqual(cam_cfg["topic"], "valetudo/DreameOG/MapData/map-data-hass")
        self.assertEqual(cam_cfg["availability_topic"], "valetudo/DreameOG/$state")
        self.assertEqual(cam_cfg["payload_available"], "ready")
        # Home Assistant no longer reads object_id; default_entity_id names the entity
        self.assertEqual(cam_cfg["default_entity_id"], "camera.valetudo_dreameog_map_data")
        self.assertNotIn("object_id", cam_cfg)

        vac_cfg = json.loads(
            self.client.last("homeassistant/vacuum/valetudo_dreameog/valetudo_dreameog/config")
        )
        self.assertEqual(vac_cfg["schema"], "state")
        self.assertEqual(vac_cfg["command_topic"], "valetudo/DreameOG/BasicControlCapability/operation/set")

    async def test_state_and_map_publishing(self):
        make_saved_map(self.data_dir)
        # Populate properties (STATE=8 DRYING, BATTERY=95, CLEANED_AREA=25 m2, CLEANING_TIME=40 min,
        # SUCTION=0 QUIET->low, WATER=3 HIGH->high, MODE=2->vacuum_and_mop, MAIN_BRUSH_TIME_LEFT=100 h -> 6000 min,
        # FILTER_LEFT=50% -> 4500 min fallback)
        self.dev.props.update({
            "2.1": 8,     # DRYING
            "2.2": 0,     # NO_ERROR
            "3.1": 95,    # BATTERY_LEVEL
            "3.2": 1,     # CHARGING_STATUS
            "4.2": 40,    # CLEANING_TIME (min)
            "4.3": 25,    # CLEANED_AREA (m2)
            "4.4": 0,     # SUCTION_LEVEL QUIET
            "4.5": 3,     # WATER_VOLUME HIGH
            "4.12": True, # CARPET_BOOST
            "4.23": 2,    # CLEANING_MODE SWEEPING_AND_MOPPING
            "4.27": False,# CHILD_LOCK
            "9.1": 100,   # MAIN_BRUSH_TIME_LEFT (hours)
            "11.1": 50,   # FILTER_LEFT (%)
        })
        self.bridge.publish_state()

        self.assertEqual(self.client.last("valetudo/DreameOG/$state"), "ready")
        self.assertEqual(self.client.last("valetudo/DreameOG/StatusStateAttribute/status"), "docked")
        self.assertEqual(self.client.last("valetudo/DreameOG/DockStatusStateAttribute/status"), "drying")
        self.assertEqual(self.client.last("valetudo/DreameOG/StatusStateAttribute/error"), "No error")
        self.assertEqual(self.client.last("valetudo/DreameOG/BatteryStateAttribute/level"), "95")
        self.assertEqual(self.client.last("valetudo/DreameOG/FanSpeedControlCapability/preset"), "low")
        self.assertEqual(self.client.last("valetudo/DreameOG/WaterUsageControlCapability/preset"), "high")
        self.assertEqual(self.client.last("valetudo/DreameOG/OperationModeControlCapability/preset"), "vacuum_and_mop")
        self.assertEqual(self.client.last("valetudo/DreameOG/CarpetModeControlCapability/enabled"), "ON")
        self.assertEqual(self.client.last("valetudo/DreameOG/KeyLockConfigurationCapability/enabled"), "OFF")
        self.assertEqual(self.client.last("valetudo/DreameOG/CurrentStatisticsCapability/area"), "250000")
        self.assertEqual(self.client.last("valetudo/DreameOG/CurrentStatisticsCapability/time"), "2400")
        self.assertEqual(self.client.last("valetudo/DreameOG/ConsumableMonitoringCapability/brush-main"), "6000")
        self.assertEqual(self.client.last("valetudo/DreameOG/ConsumableMonitoringCapability/filter-main"), "4500")

        vac_json = json.loads(self.client.last("valetudo/DreameOG/hass/valetudo_dreameog_vacuum/state"))
        self.assertEqual(vac_json, {"state": "docked", "fan_speed": "low"})

        png = self.client.last("valetudo/DreameOG/MapData/map-data-hass")
        self.assertIsInstance(png, bytes)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        segs = json.loads(self.client.last("valetudo/DreameOG/MapData/segments"))
        self.assertEqual(segs, {"1": "Flur", "2": "2"})

        # Second call with unchanged map does not republish PNG
        count_before = len(self.client.published)
        self.assertFalse(self.bridge.publish_map(force=False))
        self.assertEqual(len(self.client.published), count_before)

    async def test_basic_select_switch_and_consumable_commands(self):
        self.assertTrue(self.bridge.handle_command("valetudo/DreameOG/BasicControlCapability/operation/set", "HOME"))
        self.assertTrue(self.bridge.handle_command("valetudo/DreameOG/FanSpeedControlCapability/preset/set", "max"))
        self.assertTrue(self.bridge.handle_command("valetudo/DreameOG/WaterUsageControlCapability/preset/set", "low"))
        self.assertTrue(self.bridge.handle_command("valetudo/DreameOG/OperationModeControlCapability/preset/set", "vacuum"))
        self.assertTrue(self.bridge.handle_command("valetudo/DreameOG/CarpetModeControlCapability/enabled/set", "OFF"))
        self.assertTrue(self.bridge.handle_command("valetudo/DreameOG/KeyLockConfigurationCapability/enabled/set", "ON"))
        self.assertTrue(self.bridge.handle_command("valetudo/DreameOG/AutoEmptyDockManualTriggerCapability/trigger/set", "PERFORM"))
        self.assertTrue(self.bridge.handle_command("valetudo/DreameOG/ConsumableMonitoringCapability/filter-main/reset/set", "PERFORM"))
        await asyncio.sleep(0.05)

        self.assertEqual(self.sent[0], ("action", {"did": "12345", "siid": 3, "aiid": 1, "in": []}))
        self.assertEqual(self.sent[1], ("set_properties", [{"did": "12345", "siid": 4, "piid": 4, "value": 3}]))
        self.assertEqual(self.sent[2], ("set_properties", [{"did": "12345", "siid": 4, "piid": 5, "value": 1}]))
        self.assertEqual(self.sent[3], ("set_properties", [{"did": "12345", "siid": 4, "piid": 23, "value": 0}]))
        self.assertEqual(self.sent[4], ("set_properties", [{"did": "12345", "siid": 4, "piid": 12, "value": False}]))
        self.assertEqual(self.sent[5], ("set_properties", [{"did": "12345", "siid": 4, "piid": 27, "value": True}]))
        self.assertEqual(self.sent[6], ("action", {"did": "12345", "siid": 15, "aiid": 1, "in": []}))
        self.assertEqual(self.sent[7], ("action", {"did": "12345", "siid": 11, "aiid": 1, "in": []}))

    async def test_segment_and_zone_cleaning_commands(self):
        make_saved_map(self.data_dir)
        self.bridge.publish_map(force=True)
        # Ensure quiet suction=0 is preserved (not treated as falsy)
        self.dev.props["4.4"] = 0
        self.dev.props["4.5"] = 1

        async def noop_select():
            return None

        self.dev.ensure_saved_map = noop_select  # type: ignore[method-assign]

        self.bridge.handle_command(
            "valetudo/DreameOG/MapSegmentationCapability/clean/set",
            json.dumps({"action": "start_segment_action", "segment_ids": ["2", "1"], "iterations": 2, "customOrder": True}),
        )
        await asyncio.sleep(0.05)

        method, params = self.sent[-1]
        self.assertEqual(method, "action")
        self.assertEqual(params["siid"], 4)
        self.assertEqual(params["aiid"], 1)
        self.assertEqual(params["in"][0], {"piid": 1, "value": 18})
        self.assertEqual(
            json.loads(params["in"][1]["value"]),
            {"selects": [[2, 2, 0, 1, 1], [1, 2, 0, 1, 2]]},
        )

        # Zone cleaning: 4x4 map, grid=50 -> height=200mm -> origin_top_y=-300mm, origin_x=-1000mm
        # cm [0..10, 0..10] -> x=[-1000..-900], y=[-400..-300]
        self.bridge.handle_command(
            "valetudo/DreameOG/ZoneCleaningCapability/start/set",
            json.dumps({
                "zones": [{
                    "points": {
                        "pA": {"x": 0, "y": 0},
                        "pB": {"x": 10, "y": 0},
                        "pC": {"x": 10, "y": 10},
                        "pD": {"x": 0, "y": 10},
                    }
                }],
                "iterations": 2,
            }),
        )
        await asyncio.sleep(0.05)

        method, params = self.sent[-1]
        self.assertEqual(method, "action")
        self.assertEqual(params["in"][0], {"piid": 1, "value": 19})
        self.assertEqual(
            json.loads(params["in"][1]["value"]),
            {"areas": [[-1000, -400, -900, -300], [-1000, -400, -900, -300]]},
        )

    async def test_map_throttle_defers_final_update(self):
        make_saved_map(self.data_dir)
        self.bridge._map_min_interval = 0.08
        self.assertTrue(self.bridge.publish_map(force=False))

        # Rapid change within throttle window -> deferred, then delivered automatically
        self.bridge._live_path = "M-1000,-500L50,50"
        self.assertFalse(self.bridge.publish_map(force=False))
        self.assertIsNotNone(self.bridge._map_timer)

        count_before = len(self.client.published)
        await asyncio.sleep(0.15)
        self.assertIsNone(self.bridge._map_timer)
        self.assertGreater(len(self.client.published), count_before)

    async def test_live_pframe_path_accumulates_without_device_map_path(self):
        make_saved_map(self.data_dir)
        self.dev.props["2.1"] = 1  # SWEEPING
        self.dev.props["4.3"] = 5  # CLEANED_AREA

        # First P-frame
        self.dev.props["6.1"] = pframe("M-1000,-500L50,0", -950, -500)
        self.bridge.publish_state()
        # Second P-frame with incremental delta; device.map_path remains empty
        self.dev.props["6.1"] = pframe("L50,0L0,50", -900, -450)
        self.bridge.publish_state()

        png = self.client.last("valetudo/DreameOG/MapData/map-data-hass")
        vmap = png_map(png)
        paths = [e for e in vmap["entities"] if e["type"] == "path"]
        self.assertEqual(sum(len(p["points"]) // 2 for p in paths), 4)

    async def test_mode_on_a_wash_base_is_packed_and_swapped(self):
        mode_topic = "valetudo/DreameOG/OperationModeControlCapability/preset"
        self.dev.props["4.25"] = 0  # SELF_WASH_BASE_STATUS: a base that washes the mop
        for raw, name in ((0, "vacuum_and_mop"), (1, "mop"), (2, "vacuum"), (3, "vacuum_then_mop")):
            # wash interval 10 m2 and mop pad humidity 2 in the upper bytes
            self.dev.props["4.23"] = raw | 10 << 8 | 2 << 16
            self.bridge.publish_state()
            self.assertEqual(self.client.last(mode_topic), name)

        self.dev.props["4.23"] = 0 | 10 << 8 | 2 << 16
        self.bridge.handle_command(mode_topic + "/set", "vacuum")
        await asyncio.sleep(0.05)
        # only the mode changes, interval and humidity stay
        self.assertEqual(self.sent[-1][1][0]["value"], 2 | 10 << 8 | 2 << 16)

        self.dev.props["4.23"] = 0
        self.bridge.handle_command(mode_topic + "/set", "vacuum")
        await asyncio.sleep(0.05)
        self.assertEqual(self.sent[-1][1][0]["value"], 2)

    async def test_choosing_a_mode_turns_cleangenius_off(self):
        # CleanGenius overrides the mode when a run starts (seen on an L10s Ultra Gen 2)
        topic = "valetudo/DreameOG/OperationModeControlCapability/preset/set"
        self.dev.props.update({"4.25": 0, "4.23": 0, "4.50": '[{"k":"AutoDry","v":1},{"k":"SmartHost","v":2}]'})
        self.bridge.publish_state()
        self.assertEqual(self.client.last("valetudo/DreameOG/CleanGenius/preset"), "deep_cleaning")

        self.bridge.handle_command(topic, "vacuum")
        await asyncio.sleep(0.05)
        self.assertEqual(
            [(p[0]["piid"], p[0].get("value")) for _m, p in self.sent],
            [(50, '{"k":"SmartHost","v":0}'), (50, None), (23, 2)],
        )

        # already off, or a robot without it: only the mode
        for settings in ('{"k":"SmartHost","v":0}', '[{"k":"AutoDry","v":1}]', None, "kaputt"):
            self.sent.clear()
            self.dev.props["4.50"] = settings
            self.bridge.handle_command(topic, "vacuum")
            await asyncio.sleep(0.02)
            self.assertEqual([p[0]["piid"] for _m, p in self.sent], [23])

        self.sent.clear()
        self.bridge.handle_command("valetudo/DreameOG/CleanGenius/preset/set", "deep_cleaning")
        await asyncio.sleep(0.02)
        self.assertEqual(self.sent[0][1][0]["value"], '{"k":"SmartHost","v":2}')

    async def test_a_single_changed_switch_setting_keeps_the_others(self):
        # A push with only the changed entry must not hide that CleanGenius is on
        async def push(value):
            params = [{"siid": 4, "piid": 50, "value": value}]
            await self.dev.on_message(
                "/status/x/", json.dumps({"data": {"method": "properties_changed", "params": params}}).encode()
            )

        await push('[{"k":"AutoDry","v":1},{"k":"SmartHost","v":2}]')
        await push('{"k":"AutoDry","v":0}')
        self.assertEqual(self.dev.cleangenius(), 2)
        self.assertEqual(json.loads(self.dev.props["4.50"]), [{"k": "AutoDry", "v": 0}, {"k": "SmartHost", "v": 2}])

        await push('[{"k":"SmartHost","v":0},{"k":"New","v":1}]')
        self.assertEqual(self.dev.cleangenius(), 0)
        self.assertEqual({e["k"]: e["v"] for e in json.loads(self.dev.props["4.50"])}, {"AutoDry": 0, "SmartHost": 0, "New": 1})

        await push("kaputt")
        self.assertIsNone(self.dev.cleangenius())

    def config(self, component, suffix):
        raw = self.client.last(f"homeassistant/{component}/valetudo_dreameog/valetudo_dreameog_{suffix}/config")
        return json.loads(raw) if raw else None

    async def command(self, topic, payload):
        self.sent.clear()
        known = self.bridge.handle_command(f"valetudo/DreameOG/{topic}/set", payload)
        await asyncio.sleep(0.02)
        writes = [(p[0]["siid"], p[0]["piid"], p[0]["value"]) for m, p in self.sent if m == "set_properties"]
        return known, writes

    async def test_dock_components_and_settings_as_reported_by_an_l10s_ultra_gen_2(self):
        optional = ("sensor/freshwater_dock_component", "sensor/wastewater_dock_component",
                    "sensor/dustbag_dock_component", "sensor/detergent_dock_component",
                    "number/speaker_volume", "switch/obstacle_avoidance", "switch/do_not_disturb",
                    "text/do_not_disturb_start", "text/do_not_disturb_end",
                    "switch/mop_auto_drying", "select/mop_drying_time")
        # nothing reported yet: no entities without a value
        self.bridge.publish_state()
        for name in optional:
            self.assertIsNone(self.config(*name.split("/")), name)

        self.dev.props.update({
            "4.25": 2, "4.21": 1, "4.40": 3, "4.50": '[{"k":"AutoDry","v":1},{"k":"SmartHost","v":2}]',
            "5.1": True, "5.2": "22:00", "5.3": "08:00",
            "5.4": '[{"id":0,"en":true,"st":"22:00","et":"08:00","wk":127,"ss":0}]',
            "7.1": 75, "27.1": 0, "27.2": 0, "27.3": 0, "27.4": 0,
        })
        self.bridge.publish_state()
        for name in optional:
            cfg = self.config(*name.split("/"))
            self.assertIsNotNone(cfg, name)
            self.assertIsNotNone(self.client.last(cfg["state_topic"]), name)
            self.assertEqual("command_topic" in cfg, not name.startswith("sensor/"), name)
            if "command_topic" in cfg:
                self.assertIn(cfg["command_topic"], self.client.subscribed)
        base = "valetudo/DreameOG/"
        for topic, value in (
            ("DockComponentStateAttribute/water_tank_clean", "ok"),
            ("SpeakerVolumeControlCapability/value", "75"),
            ("ObstacleAvoidanceControlCapability/enabled", "ON"),
            ("DoNotDisturbCapability/enabled", "ON"),
            ("DoNotDisturbCapability/start", "22:00"),
            ("DoNotDisturbCapability/end", "08:00"),
            ("MopDockMopAutoDryingControlCapability/enabled", "ON"),
            ("MopDockMopDryingTimeControlCapability/duration", "3h"),
        ):
            self.assertEqual(self.client.last(base + topic), value, topic)

        self.dev.props.update({"27.1": 2, "27.2": 1, "27.3": 1, "27.4": 9, "4.21": 0})
        self.bridge.publish_state()
        for topic, value in (("water_tank_clean", "empty"), ("water_tank_dirty", "full"),
                             ("dustbag", "missing"), ("detergent", "unknown")):
            self.assertEqual(self.client.last(f"{base}DockComponentStateAttribute/{topic}"), value)
        self.assertEqual(self.client.last(base + "ObstacleAvoidanceControlCapability/enabled"), "OFF")

        # announced once, and again after a reconnect
        topic = "homeassistant/number/valetudo_dreameog/valetudo_dreameog_speaker_volume/config"
        self.assertEqual(sum(t == topic for t, *_ in self.client.published), 1)
        self.bridge._on_connect(self.client, None, None, 0)
        self.assertEqual(sum(t == topic for t, *_ in self.client.published), 2)

    async def test_setting_commands(self):
        for topic, payload, write in (
            ("SpeakerVolumeControlCapability/value", "0", (7, 1, 0)),
            ("SpeakerVolumeControlCapability/value", "100", (7, 1, 100)),
            ("ObstacleAvoidanceControlCapability/enabled", "OFF", (4, 21, 0)),
            ("MopDockMopAutoDryingControlCapability/enabled", "OFF", (4, 50, '{"k":"AutoDry","v":0}')),
            ("MopDockMopDryingTimeControlCapability/duration", "2h", (4, 40, 2)),
        ):
            self.assertEqual(await self.command(topic, payload), (True, [write]), topic)
            # the new value is read back
            self.assertEqual(self.sent[-1][0], "get_properties")
            self.assertEqual((self.sent[-1][1][0]["siid"], self.sent[-1][1][0]["piid"]), write[:2])
        for topic, payload in (
            ("SpeakerVolumeControlCapability/value", "101"),
            ("SpeakerVolumeControlCapability/value", "-1"),
            ("SpeakerVolumeControlCapability/value", "laut"),
            ("ObstacleAvoidanceControlCapability/enabled", "vielleicht"),
            ("DoNotDisturbCapability/enabled", ""),
            ("MopDockMopDryingTimeControlCapability/duration", "9h"),
        ):
            self.assertEqual(await self.command(topic, payload), (False, []), (topic, payload))

    async def test_do_not_disturb_writes_the_task_list(self):
        def tasks():
            return json.loads(self.dev.props["5.4"])

        async def robot(method, params, timeout=8.0):
            self.sent.append((method, params))
            await asyncio.sleep(0.005)
            if method == "set_properties":
                self.dev.props[f"{params[0]['siid']}.{params[0]['piid']}"] = params[0]["value"]
            return [{"code": 0}]

        self.dev.send = robot
        self.dev.props.update({"5.1": True, "5.2": "22:00", "5.3": "08:00"})
        self.dev.props["5.4"] = (
            '[{"id":0,"en":true,"st":"22:00","et":"08:00","wk":31,"ss":0},'
            '{"id":3,"en":true,"st":"13:00","et":"14:00","wk":96,"ss":0}]'
        )
        # two changes at once must not undo each other
        self.bridge.handle_command("valetudo/DreameOG/DoNotDisturbCapability/start/set", "21:30")
        self.bridge.handle_command("valetudo/DreameOG/DoNotDisturbCapability/end/set", "07:15")
        await asyncio.sleep(0.1)
        self.assertEqual(tasks()[0], {"id": 0, "en": True, "st": "21:30", "et": "07:15", "wk": 31, "ss": 0})
        self.assertEqual(tasks()[1]["id"], 3)

        self.bridge.handle_command("valetudo/DreameOG/DoNotDisturbCapability/enabled/set", "OFF")
        await asyncio.sleep(0.05)
        self.assertEqual((tasks()[0]["en"], tasks()[0]["st"]), (False, "21:30"))
        self.assertTrue(all(p[0]["piid"] == 4 for m, p in self.sent if m == "set_properties"))

        before = self.dev.props["5.4"]
        for key, bad in (("start", "24:00"), ("start", "9:00"), ("end", "21:30"), ("end", "")):
            with self.assertLogs("valetudo", "WARNING"):
                self.bridge.handle_command(f"valetudo/DreameOG/DoNotDisturbCapability/{key}/set", bad)
                await asyncio.sleep(0.02)
            self.assertEqual(self.dev.props["5.4"], before)

        # empty list: the first entry is created
        self.dev.props["5.4"] = "[]"
        self.dev.props["5.1"] = False
        await self.dev.set_dnd(enabled=True)
        self.assertEqual(tasks(), [{"id": 1, "wk": 127, "ss": 0, "en": True, "st": "22:00", "et": "08:00"}])

        # older robots without a list: only the changed property
        del self.dev.props["5.4"]
        self.sent.clear()
        await self.dev.set_dnd(end="06:00")
        self.assertEqual([p[0]["piid"] for m, p in self.sent if m == "set_properties"], [3])

    async def test_a_rejected_setting_is_logged(self):
        async def reject(method, params, timeout=8.0):
            return [{"siid": 7, "piid": 1, "code": -4005}]

        self.dev.send = reject
        with self.assertLogs("valetudo", "WARNING") as logs:
            self.bridge.handle_command("valetudo/DreameOG/SpeakerVolumeControlCapability/value/set", "50")
            await asyncio.sleep(0.02)
        self.assertIn("-4005", logs.output[0])

    async def test_start_after_a_pause_keeps_the_path(self):
        start = "valetudo/DreameOG/BasicControlCapability/operation/set"
        for paused in ({"2.1": 3}, {"2.1": 13, "4.17": 1}):  # PAUSED; docked with an unfinished run
            self.dev.props.update({"2.1": 13, "4.17": 0, **paused})
            self.dev.map_path = self.bridge._live_path = "S100,100L50,0"
            self.bridge.handle_command(start, "START")
            await asyncio.sleep(0.02)
            self.assertEqual(self.sent[-1][0], "action")
            self.assertEqual((self.dev.map_path, self.bridge._live_path), ("S100,100L50,0",) * 2)

        # a new run starts with an empty map
        self.dev.props.update({"2.1": 13, "4.17": 0})
        self.bridge.handle_command(start, "START")
        await asyncio.sleep(0.02)
        self.assertEqual((self.dev.map_path, self.bridge._live_path), ("", ""))

    async def test_path_goes_on_when_the_device_path_stands_still(self):
        # main.py stops feeding device.map_path as soon as the robot uploads a live map
        make_saved_map(self.data_dir)
        self.dev.props.update({"2.1": 1, "4.3": 5})
        self.dev.map_path = "S-1000,-500L50,0"
        self.dev.props["6.1"] = pframe("S-1000,-500L50,0", -950, -500)
        self.bridge.publish_state()
        for tr, x, y in (("L50,0L0,50", -900, -450), ("L50,0", -850, -450)):
            self.dev.props["6.1"] = pframe(tr, x, y)
            self.bridge.publish_state()
        vmap = png_map(self.client.last("valetudo/DreameOG/MapData/map-data-hass"))
        paths = [e["points"] for e in vmap["entities"] if e["type"] == "path"]
        self.assertEqual(sum(len(p) // 2 for p in paths), 5)

    async def test_mqtt_callbacks_hand_over_to_the_event_loop(self):
        seen: list[tuple[str, int]] = []
        self.bridge.publish_state = lambda: seen.append(("state", threading.get_ident()))  # type: ignore[method-assign]
        self.bridge.handle_command = lambda *_: seen.append(("cmd", threading.get_ident())) or True  # type: ignore[method-assign]

        class Msg:
            topic = "valetudo/DreameOG/BasicControlCapability/operation/set"
            payload = b"HOME"

        def paho_thread() -> None:
            self.bridge._on_connect(self.client, None, None, 0)
            self.bridge._on_message(self.client, None, Msg)

        thread = threading.Thread(target=paho_thread)
        thread.start()
        thread.join()
        self.assertEqual(seen, [])
        await asyncio.sleep(0.02)
        self.assertEqual(seen, [("state", threading.get_ident()), ("cmd", threading.get_ident())])

    async def test_a_failed_command_is_logged(self):
        async def offline(*_args, **_kw):
            raise RuntimeError("Roboter nicht verbunden")

        self.dev.send = offline  # type: ignore[method-assign]
        with self.assertLogs("valetudo", "WARNING") as logs:
            self.bridge.handle_command("valetudo/DreameOG/LocateCapability/locate/set", "PERFORM")
            await asyncio.sleep(0.05)
        self.assertIn("Roboter nicht verbunden", logs.output[0])


if __name__ == "__main__":
    unittest.main()
