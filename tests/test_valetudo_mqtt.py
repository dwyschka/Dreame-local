"""Unit tests for Valetudo-compatible MQTT bridge (Mode C)."""
import asyncio
import base64
import json
from pathlib import Path
import sys
import tempfile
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
        self.dev.map_path = "M-1000,-500L50,50"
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

        def pframe(tr: str, x: int, y: int) -> str:
            raw = bytearray(27)
            raw[4:5] = b"P"
            raw[5:7] = x.to_bytes(2, "little", signed=True)
            raw[7:9] = y.to_bytes(2, "little", signed=True)
            return base64.b64encode(zlib.compress(bytes(raw) + json.dumps({"tr": tr}).encode())).decode()

        # First P-frame
        self.dev.props["6.1"] = pframe("M-1000,-500L50,0", -950, -500)
        self.bridge.publish_state()
        # Second P-frame with incremental delta; device.map_path remains empty
        self.dev.props["6.1"] = pframe("L50,0L0,50", -900, -450)
        self.bridge.publish_state()

        png = self.client.last("valetudo/DreameOG/MapData/map-data-hass")
        # Extract embedded zTXt ValetudoMap and verify all 4 accumulated points are present
        import struct
        pos = 8
        vmap = None
        while pos < len(png):
            n = struct.unpack("!I", png[pos : pos + 4])[0]
            if png[pos + 4 : pos + 8] == b"zTXt":
                _, rest = png[pos + 8 : pos + 8 + n].split(b"\x00", 1)
                vmap = json.loads(zlib.decompress(rest[1:]).decode())
                break
            pos += 12 + n
        self.assertIsNotNone(vmap)
        paths = [e for e in vmap["entities"] if e["type"] == "path"]
        self.assertEqual(sum(len(p["points"]) // 2 for p in paths), 4)


if __name__ == "__main__":
    unittest.main()
