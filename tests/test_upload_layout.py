"""Upload layouts with and without UID, identity learning; synthetic data only."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from device import Device, load_identity, resolve_upload_alias, upload_root

DID = "synthetic-device"
UID = "synthetic-account"


class UploadLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)

    def put(self, rel, mtime, text="x"):
        path = self.data / "uploads" / "ali_dreame" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.utime(path, (mtime, mtime))
        return path

    def device(self, uid="", publish=None, upload_base=""):
        return Device(DID, uid, "synthetic-model", "eu", publish or AsyncMock(),
                      upload_base=upload_base, data_dir=self.data)

    # -- upload_root ---------------------------------------------------
    def test_newer_uidless_layout_wins_over_stale_uid_dir(self):
        self.put(f"{UID}/{DID}/9", 1000, "stale")
        newer = self.put(f"{DID}/9", 2000, "fresh")
        self.assertEqual(upload_root(self.data, UID, DID), newer.parent)

    def test_uid_dir_wins_when_newer(self):
        self.put(f"{DID}/9", 1000)
        newer = self.put(f"{UID}/{DID}/9", 2000)
        self.assertEqual(upload_root(self.data, UID, DID), newer.parent)

    def test_other_account_is_never_used_with_known_uid(self):
        self.put(f"other-account/{DID}/9", 3000)
        self.assertFalse((upload_root(self.data, UID, DID) / "9").exists())

    def test_empty_uid_prefers_newest_of_unique_account_and_uidless(self):
        self.put(f"{UID}/{DID}/9", 1000)
        newer = self.put(f"{DID}/9", 2000)
        self.assertEqual(upload_root(self.data, "", DID), newer.parent)

    def test_empty_uid_with_two_accounts_is_ambiguous(self):
        self.put(f"a/{DID}/9", 1000)
        self.put(f"b/{DID}/9", 2000)
        self.assertFalse((upload_root(self.data, "", DID) / "9").exists())

    # -- resolve_upload_alias -----------------------------------------
    def test_alias_finds_uidless_file_for_uid_request(self):
        self.put(f"{DID}/8", 1000)
        self.assertEqual(
            resolve_upload_alias(self.data, UID, DID, f"ali_dreame/{UID}/{DID}/8"),
            f"ali_dreame/{DID}/8",
        )

    def test_alias_handles_double_slash_name(self):
        self.put(f"{UID}/{DID}/9", 1000)
        self.assertEqual(
            resolve_upload_alias(self.data, UID, DID, f"ali_dreame//{DID}/9"),
            f"ali_dreame/{UID}/{DID}/9",
        )

    def test_alias_rejects_other_account_and_other_device(self):
        self.put(f"{DID}/9", 1000)
        self.assertEqual(resolve_upload_alias(self.data, UID, DID, f"ali_dreame/other/{DID}/9"), "")
        self.assertEqual(resolve_upload_alias(self.data, UID, DID, f"ali_dreame/{UID}/other-device/9"), "")

    def test_alias_missing_index_returns_empty(self):
        self.put(f"{DID}/9", 1000)
        self.assertEqual(resolve_upload_alias(self.data, UID, DID, f"ali_dreame/{UID}/{DID}/8"), "")

    # -- identity -------------------------------------------------------
    def test_uid_learned_from_topic_and_persisted(self):
        dev = self.device()
        asyncio.run(dev.on_message(f"/query/{DID}/{UID}/synthetic-model/eu/", b"{}"))
        self.assertEqual(dev.uid, UID)
        self.assertEqual(load_identity(self.data).get("uid"), UID)

    def test_known_uid_is_never_overwritten(self):
        dev = self.device(uid=UID)
        asyncio.run(dev.on_message(f"/status/{DID}/intruder/synthetic-model/eu/", b"{}"))
        self.assertEqual(dev.uid, UID)

    def test_other_device_topic_is_ignored(self):
        dev = self.device()
        asyncio.run(dev.on_message(f"/query/other-device/{UID}/synthetic-model/eu/", b"{}"))
        self.assertEqual(dev.uid, "")

    def test_unknown_did_is_not_persisted(self):
        dev = Device("unknown", "", "m", "eu", AsyncMock(), data_dir=self.data)
        dev.save_identity()
        self.assertEqual(load_identity(self.data), {})

    # -- presigned names -----------------------------------------------
    def presigned_names(self, dev):
        payload = json.dumps({"id": 1, "data": {"method": "_sync.gen_tmp_presigned_url",
                                                "params": {"indexes": [8, 9]}}}).encode()
        asyncio.run(dev._handle_query(payload))
        _topic, body = dev._publish.call_args.args
        return [u["obj_name"] for u in json.loads(body)["result"]["urls"]]

    def test_presigned_names_contain_learned_uid(self):
        dev = self.device(upload_base="http://synthetic:19980")
        asyncio.run(dev.on_message(f"/status/{DID}/{UID}/synthetic-model/eu/", b"{}"))
        self.assertEqual(self.presigned_names(dev),
                         [f"ali_dreame/{UID}/{DID}/8", f"ali_dreame/{UID}/{DID}/9"])

    def test_presigned_names_without_uid_have_no_empty_segment(self):
        dev = self.device(upload_base="http://synthetic:19980")
        self.assertEqual(self.presigned_names(dev),
                         [f"ali_dreame/{DID}/8", f"ali_dreame/{DID}/9"])


if __name__ == "__main__":
    unittest.main()
