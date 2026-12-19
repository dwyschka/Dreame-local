"""API-Pfade bei leerer UID nach einem Neustart; synthetische Dateien."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from api import DreameApi
from device import Device


async def _publish(_topic, _payload):
    return 0


class EmptyUidApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)

    def api(self, uid=""):
        return DreameApi(Device("1", uid, "m", "eu", _publish, "", self.data), 0, "", "", self.data)

    def test_recovery_list_matches_device_without_uid(self):
        api = self.api()
        self.assertTrue(api._is_recovery_list("ali_dreame/robot-uid/1/8"))
        for other in ("ali_dreame/robot-uid/2/8", "ali_dreame/robot-uid/1/7",
                      "ali_dreame/x/robot-uid/1/8", "other/robot-uid/1/8"):
            with self.subTest(name=other):
                self.assertFalse(api._is_recovery_list(other))

    def test_recovery_list_with_uid_stays_strict(self):
        api = self.api("u")
        self.assertTrue(api._is_recovery_list("ali_dreame/u/1/8"))
        self.assertFalse(api._is_recovery_list("ali_dreame/other/1/8"))

    def test_saved_map_found_without_uid(self):
        folder = self.data / "uploads" / "ali_dreame" / "robot-uid" / "1"
        folder.mkdir(parents=True)
        (folder / "9.frame").write_text("X" * 2000)
        api = self.api()
        api._as_current_map = lambda blob: "current:" + blob[:3]
        self.assertEqual(api._live_map_blob(), "current:XXX")


class CorruptEventLogTests(unittest.TestCase):
    def test_broken_entries_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "event_log.json").write_text(json.dumps([
                {"siid": 4},
                "junk",
                {"siid": 4, "eiid": 1, "time": 5},
            ]))
            dev = Device("1", "u", "m", "eu", _publish, "", data)
            self.assertEqual(dev.event_history(4, 1), [
                {"siid": 4, "eiid": 1, "time": 5, "value": "[]"}])


if __name__ == "__main__":
    unittest.main()
