"""Robot events -> cloud history (/iotstatus/history).

The HACS integration builds its cleaning history from STATUS events
(siid 4, eiid 1). All data is synthetic. No robot, credentials or keys.
"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from api import DreameApi
from device import Device


class FakeRequest:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


class EventHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dev = self.device()
        self.api = DreameApi.__new__(DreameApi)
        self.api.dev = self.dev

    def device(self):
        return Device("100000001", "test-user", "dreame.vacuum.r2401", "eu",
                      AsyncMock(return_value=1), data_dir=Path(self.tmp.name))

    async def event(self, siid, eiid, arguments):
        payload = {"data": {"method": "event_occured",
                            "params": {"did": "100000001", "siid": siid, "eiid": eiid,
                                       "arguments": arguments}}}
        await self.dev.on_message(self.dev.status_topic, json.dumps(payload).encode())

    async def history(self, body):
        resp = await self.api.history(FakeRequest(body))
        return json.loads(resp.body)["data"]["list"]

    async def test_status_events_are_served_newest_first(self):
        first = [{"piid": 1, "value": 1700000000}, {"piid": 2, "value": 12}]
        second = [{"piid": 1, "value": 1700003600}, {"piid": 2, "value": 20}]
        await self.event(4, 1, first)
        await self.event(4, 7, [{"piid": 1, "value": 99}])  # other event, filtered out
        await self.event(4, 1, second)

        items = await self.history({"siid": "4", "eiid": "1", "from": 1687019188, "limit": 50})

        self.assertEqual([json.loads(i["value"]) for i in items], [second, first])
        self.assertTrue(all(i["siid"] == 4 and i["eiid"] == 1 and i["time"] for i in items))

    async def test_limit_and_from_now(self):
        for n in range(3):
            await self.event(4, 1, [{"piid": 1, "value": n}])
        # The integration sends "from: now" when it knows no first cleaning date.
        items = await self.history({"siid": "4", "eiid": "1", "from": 9999999999, "limit": 2})
        self.assertEqual([json.loads(i["value"])[0]["value"] for i in items], [2, 1])

    async def test_events_survive_restart(self):
        await self.event(4, 1, [{"piid": 1, "value": 5}])
        self.api.dev = self.device()
        items = await self.history({"siid": "4", "eiid": "1", "limit": 5})
        self.assertEqual(len(items), 1)

    async def test_property_history_and_bad_requests_return_empty_list(self):
        await self.event(4, 1, [{"piid": 1, "value": 5}])
        self.assertEqual(await self.history({"siid": "4", "piid": "1"}), [])
        self.assertEqual(await self.history({"siid": "x", "eiid": "1"}), [])
        self.assertEqual(await self.history({}), [])

    async def test_malformed_event_is_ignored(self):
        await self.event("x", 1, [])
        self.assertEqual(self.dev.event_log, [])


if __name__ == "__main__":
    unittest.main()
