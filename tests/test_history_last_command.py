"""Reinigungsverlauf und Ergebnis des letzten Befehls. Synthetische Daten."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from cleaning_history import MAX_RUNS
from device import Device
from test_event_history import X50_CLEANING_DONE
from test_valetudo_mqtt import FakeMqttClient
from valetudo import ValetudoBridge

class TempDirCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dev = self.device()

    def device(self):
        return Device("1", "u", "dreame.vacuum.r2469a", "eu", AsyncMock(return_value=1),
                      data_dir=Path(self.tmp.name))

    async def event(self, arguments, siid=4, eiid=1):
        await self.dev.on_message(self.dev.status_topic, json.dumps({"data": {
            "method": "event_occured",
            "params": {"siid": siid, "eiid": eiid, "arguments": arguments}}}).encode())


def run_event(start, minutes=20, area=15, status=1, kind=18):
    return [{"piid": p, "value": v} for p, v in ((1, kind), (2, minutes), (3, area), (8, start), (13, status))]


class HistoryTests(TempDirCase):
    async def test_real_event_becomes_a_run(self):
        await self.event(json.loads(X50_CLEANING_DONE))
        self.assertEqual(self.dev.history.runs(), [
            {"start": 1797029899, "minutes": 0, "area": 1, "kind": "rooms", "completed": False}])

    async def test_newest_first_same_start_counts_once_and_survives_restart(self):
        await self.event(run_event(1000, area=5, status=0))
        await self.event(run_event(2000, kind=2))
        await self.event(run_event(1000, area=12))
        runs = self.device().history.runs()
        self.assertEqual([(r["start"], r["area"], r["kind"]) for r in runs],
                         [(2000, 15, "clean"), (1000, 12, "rooms")])

    async def test_runs_outlive_the_event_buffer(self):
        await self.event(run_event(1000))
        (Path(self.tmp.name) / "event_log.json").write_text("[]")
        self.assertEqual(len(self.device().history.runs()), 1)

    async def test_runs_from_before_the_update_are_taken_from_the_event_buffer(self):
        await self.event(run_event(1000))
        (Path(self.tmp.name) / "cleaning_history.json").unlink()
        self.assertEqual(len(self.device().history.runs()), 1)

    async def test_missing_data_stays_open_and_other_events_are_ignored(self):
        await self.event([{"piid": 8, "value": 1000}])
        await self.event([{"piid": 1, "value": 2}])
        await self.event(run_event(3000), eiid=7)
        self.assertEqual(self.dev.history.runs(), [
            {"start": 1000, "minutes": None, "area": None, "kind": "clean", "completed": None}])

    async def test_size_is_limited(self):
        for start in range(1, MAX_RUNS + 6):
            self.dev.history.record({"siid": 4, "eiid": 1, "arguments": run_event(start)})
        runs = self.dev.history.runs()
        self.assertEqual((len(runs), runs[-1]["start"]), (MAX_RUNS, 6))


class LastCommandTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.dev.ensure_saved_map = AsyncMock()

    async def command(self, topic, payload):
        bridge = ValetudoBridge(self.dev, {"valetudo_identifier": "Test"}, loop=asyncio.get_running_loop())
        bridge.client, bridge.connected = FakeMqttClient(), True
        bridge._dispatch(f"{bridge.base}/{topic}/set", payload)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if bridge.client.last(f"{bridge.base}/LastCommand"):
                break
        return json.loads(bridge.client.last(f"{bridge.base}/LastCommand"))

    async def test_results(self):
        fan, rooms = "FanSpeedControlCapability/preset", "MapSegmentationCapability/clean"
        for answer, topic, payload, expected in (
            ([{"code": 0}], fan, "max", "ok"),
            ([{"code": -2}], fan, "max", "rejected"),
            (RuntimeError("Roboter nicht verbunden"), fan, "max", "failed"),
            (TimeoutError("Keine Antwort"), fan, "max", "failed"),
            ([{"code": 0}], fan, "warp", "rejected"),
            ({"code": 0}, rooms, '{"segment_ids": ["3"]}', "ok"),
            ({"code": -1}, rooms, '{"segment_ids": ["3"]}', "rejected"),
            ({"code": 0}, rooms, "kein json", "rejected"),
            ({"code": 0}, rooms, '{"segment_ids": []}', "rejected"),
        ):
            with self.subTest(topic=topic, payload=payload, expected=expected):
                self.dev.send = AsyncMock(side_effect=[answer] if isinstance(answer, Exception) else None,
                                          return_value=answer)
                report = await self.command(topic, payload)
                self.assertEqual((report["result"], report["command"], report["value"]),
                                 (expected, topic, payload))
                self.assertEqual(report["error"] is None, expected == "ok")

    async def test_discovery(self):
        bridge = ValetudoBridge(self.dev, {"valetudo_identifier": "Test"})
        bridge.client, bridge.connected = FakeMqttClient(), True
        bridge._discovery()
        bridge.publish_state()
        config = "homeassistant/sensor/valetudo_test/valetudo_test_{}/config"
        command = json.loads(bridge.client.last(config.format("last_command")))
        self.assertNotIn("availability_topic", command)
        self.assertNotIn("payload_available", command)
        self.assertIsNone(bridge.client.last(config.format("last_cleaning")))

        await self.event(run_event(1797029899))
        bridge.publish_state()
        self.assertIn("availability_topic", json.loads(bridge.client.last(config.format("last_cleaning"))))
        self.assertEqual(json.loads(bridge.client.last(f"{bridge.base}/LastCleaning"))["start"],
                         "2026-12-11T22:58:19+00:00")


if __name__ == "__main__":
    unittest.main()
