"""Die lokale CA darf nur fuer iot.dreame.tech gelten; Logins nicht ins Log."""
import datetime
from pathlib import Path
import sys
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dreame_local" / "app"))
from api import DreameApi
from certutil import ensure_api_cert
from device import Device


class CaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)

    def test_ca_is_limited_to_dreame(self):
        ensure_api_cert(self.data, "eu")
        certs = self.data / "certs"
        ca = x509.load_pem_x509_certificate((certs / "ca.pem").read_bytes())
        leaf = x509.load_pem_x509_certificate((certs / "api.pem").read_bytes())
        builder = PolicyBuilder().store(Store([ca]))

        def verify(host, cert):
            builder.build_server_verifier(x509.DNSName(host)).verify(cert, [])

        verify("eu.iot.dreame.tech", leaf)
        verify("10000.mt.eu.iot.dreame.tech", leaf)
        # Gleiches Zertifikat, aber fuer einen fremden Host ausgestellt.
        key = serialization.load_pem_private_key((certs / "ca.key").read_bytes(), None)
        now = datetime.datetime.now(datetime.timezone.utc)
        fake = (x509.CertificateBuilder().subject_name(leaf.subject).issuer_name(ca.subject)
                .public_key(ec.generate_private_key(ec.SECP256R1()).public_key())
                .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=1)))
        for ext in leaf.extensions:
            value = ext.value
            if isinstance(value, x509.SubjectAlternativeName):
                value = x509.SubjectAlternativeName([x509.DNSName("www.example.com")])
            fake = fake.add_extension(value, ext.critical)
        with self.assertRaises(VerificationError) as ctx:
            verify("www.example.com", fake.sign(key, hashes.SHA256()))
        self.assertIn("constraint", str(ctx.exception))

    async def test_login_body_is_not_logged(self):
        async def publish(_t, _p):
            return 0

        dev = Device("1", "u", "m", "eu", publish, "", self.data)
        client = TestClient(TestServer(DreameApi(dev, 0, "", "", self.data).app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        resp = await client.post("/dreame-auth/oauth/token", data="username=a&password=GEHEIM")
        self.assertEqual(resp.status, 200)
        log = (self.data / "api.log").read_text()
        self.assertIn("/dreame-auth/oauth/token", log)
        self.assertNotIn("GEHEIM", log)


if __name__ == "__main__":
    unittest.main()
