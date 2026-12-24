"""CA-Bridge: HTTPDNS-Lookup der Integration (>= 2.0.5) sperren."""
import importlib.util
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / "dreame_local" / "app" / "dreame_local_ca" / "httpdns.py"
spec = importlib.util.spec_from_file_location("dreame_local_ca_httpdns", PY)
httpdns = importlib.util.module_from_spec(spec)
spec.loader.exec_module(httpdns)  # type: ignore[union-attr]

NAME = "custom_components.dreame_vacuum.dreame.protocol"


class FakeConnectionError(Exception):
    pass


def fake_requests():
    calls = []
    mod = types.SimpleNamespace(
        exceptions=types.SimpleNamespace(ConnectionError=FakeConnectionError),
        Session=object,
        calls=calls,
    )
    mod.get = lambda url, *a, **kw: calls.append(("get", url, kw)) or "resp"
    mod.post = lambda url, *a, **kw: calls.append(("post", url, kw)) or "resp"
    return mod


def protocol_module():
    module = types.ModuleType(NAME)
    module.requests = fake_requests()
    return module


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.module = protocol_module()
        self.real = self.module.requests

    def test_blocks_httpdns_lookup(self):
        httpdns.guard_module(self.module)
        # Genau so ruft Tasshack 2.0.5 den Resolver auf.
        with self.assertRaises(FakeConnectionError):
            self.module.requests.get("https://223.6.6.6/resolve", params={"name": "app.mt.eu.iot.dreame.tech"}, timeout=3)
        with self.assertRaises(FakeConnectionError):
            self.module.requests.get("https://223.5.5.5/resolve")
        self.assertEqual(self.real.calls, [])

    def test_passes_other_calls(self):
        httpdns.guard_module(self.module)
        self.assertEqual(self.module.requests.get("https://eu.iot.dreame.tech:13267/x", timeout=5), "resp")
        self.assertEqual(self.module.requests.post("https://eu.iot.dreame.tech:13267/y"), "resp")
        self.assertIs(self.module.requests.Session, object)
        self.assertIs(self.module.requests.exceptions.ConnectionError, FakeConnectionError)
        self.assertEqual([c[0] for c in self.real.calls], ["get", "post"])

    def test_guard_once(self):
        self.assertTrue(httpdns.guard_module(self.module))
        guard = self.module.requests
        self.assertFalse(httpdns.guard_module(self.module))
        self.assertIs(self.module.requests, guard)

    def test_module_without_requests(self):
        self.assertFalse(httpdns.guard_module(types.ModuleType("x")))


class InstallTests(unittest.TestCase):
    def tearDown(self):
        sys.modules.pop(NAME, None)

    def test_loaded_module_needs_reload(self):
        module = sys.modules[NAME] = protocol_module()
        self.assertTrue(httpdns.install_httpdns_guard(importer=self.fail))
        self.assertIsInstance(module.requests, httpdns.RequestsGuard)
        self.assertFalse(httpdns.install_httpdns_guard(importer=self.fail))

    def test_imports_module_before_integration(self):
        module = protocol_module()
        self.assertFalse(httpdns.install_httpdns_guard(importer=lambda name: module))
        self.assertIsInstance(module.requests, httpdns.RequestsGuard)

    def test_missing_integration_is_noop(self):
        def missing(name):
            raise ModuleNotFoundError(name)

        self.assertFalse(httpdns.install_httpdns_guard(importer=missing))


if __name__ == "__main__":
    unittest.main()
