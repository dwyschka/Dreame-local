"""Die Firmware-Version muss einen Neustart des Servers ueberleben."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))

from device import Device  # noqa: E402


class FirmwarePersistTest(unittest.IsolatedAsyncioTestCase):
    async def test_version_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            def make():
                return Device("1", "u", "m", "eu", AsyncMock(), data_dir=Path(tmp))

            first = make()
            self.assertIsNone(first.ver)
            first.poll_all = AsyncMock()
            payload = {"id": 1, "data": {"method": "dev_start", "params": {"ver": "4.3.9_1911"}}}
            await first._handle_pair(json.dumps(payload).encode())
            self.assertEqual(make().ver, "4.3.9_1911")

            # dev_start ohne Version loescht den bekannten Wert nicht
            payload["data"]["params"] = {}
            second = make()
            second.poll_all = AsyncMock()
            await second._handle_pair(json.dumps(payload).encode())
            self.assertEqual(make().ver, "4.3.9_1911")


if __name__ == "__main__":
    unittest.main()
