"""HTTPDNS-Sperre fuer die Tasshack-Integration (>= 2.0.5).

Ab 2.0.5 loest die Integration den MQTT-Host ``app.mt.<region>.iot.dreame.tech``
nicht mehr ueber das System-DNS auf, sondern per HTTPDNS
(``https://223.6.6.6/resolve``). Der lokale DNS-Rewrite greift dann nicht, die
Integration verbindet sich mit der echten Cloud und scheitert mit
``Device client connection failed: 4``.

Die Bridge ersetzt im Protokollmodul der Integration nur den Namen
``requests`` durch einen Stellvertreter, der Anfragen an die HTTPDNS-Server
ablehnt. Die Integration faellt dann wie vorgesehen auf das System-DNS
zurueck. Alle anderen Aufrufe gehen unveraendert an ``requests``. Die
Dateien der Integration bleiben unangetastet, ein Update braucht keinen
neuen Patch.
"""
from __future__ import annotations

import importlib
import sys
from typing import Any, Callable
from urllib.parse import urlsplit

HTTPDNS_HOSTS = frozenset({"223.5.5.5", "223.6.6.6"})

PROTOCOL_MODULES = (
    "custom_components.dreame_vacuum.dreame.protocol",
    "dreame_vacuum.dreame.protocol",
)


def is_httpdns(url: Any) -> bool:
    try:
        return urlsplit(str(url)).hostname in HTTPDNS_HOSTS
    except ValueError:
        return False


class RequestsGuard:
    """Stellvertreter fuer das Modul ``requests`` im Protokollmodul."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def _reject(self, url: Any) -> None:
        if is_httpdns(url):
            raise self._real.exceptions.ConnectionError(
                f"HTTPDNS {urlsplit(str(url)).hostname} von Dreame Local CA gesperrt"
            )

    def get(self, url: Any, *args: Any, **kwargs: Any) -> Any:
        self._reject(url)
        return self._real.get(url, *args, **kwargs)

    def post(self, url: Any, *args: Any, **kwargs: Any) -> Any:
        self._reject(url)
        return self._real.post(url, *args, **kwargs)

    def request(self, method: str, url: Any, *args: Any, **kwargs: Any) -> Any:
        self._reject(url)
        return self._real.request(method, url, *args, **kwargs)


def guard_module(module: Any) -> bool:
    """Setzt den Stellvertreter ein. True, wenn er neu eingesetzt wurde."""
    real = getattr(module, "requests", None)
    if real is None or isinstance(real, RequestsGuard):
        return False
    module.requests = RequestsGuard(real)
    return True


def install_httpdns_guard(importer: Callable[[str], Any] = importlib.import_module) -> bool:
    """Schuetzt das Protokollmodul der Integration vor HTTPDNS.

    True heisst: Das Modul war schon geladen und hatte noch keine Sperre.
    Die Integration kann sich dann bereits mit der Cloud verbunden haben
    und muss neu geladen werden. Ist das Modul noch nicht geladen, importiert
    die Bridge es selbst; die Integration nutzt spaeter dasselbe Modul.
    """
    for name in PROTOCOL_MODULES:
        module = sys.modules.get(name)
        if module is not None:
            return guard_module(module)
    try:
        module = importer(PROTOCOL_MODULES[0])
    except Exception:
        # Integration fehlt oder ihre Abhaengigkeiten sind noch nicht
        # installiert; nach dem HA-Start erneut versuchen.
        return False
    guard_module(module)
    return False
