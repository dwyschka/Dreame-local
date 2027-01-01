"""Diagnose-Logs des Roboters werden begrenzt, Karten nie. Synthetische Dateien."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from main import KEEP_ROBOT_LOGS, prune_robot_logs


class RobotLogTests(unittest.TestCase):
    def test_only_the_newest_logs_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            maps = ["ali_dreame/u/1/0", "ali_dreame/1/0", "ali_dreame/9", "obstacles/a.jpg"]
            logs = [f"ali_dreame/2026/12/{i + 1:02d}/u/1_{i}.bin" for i in range(KEEP_ROBOT_LOGS + 2)]
            for i, name in enumerate(maps + logs):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(b"x")
                os.utime(root / name, (i, i))
            prune_robot_logs(root)
            left = {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}
            self.assertEqual(left, set(maps + logs[2:]))


if __name__ == "__main__":
    unittest.main()
