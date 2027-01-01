"""Zugriffsfilter: welche Rechner mit Broker, API und Upload sprechen duerfen.

Der Roboter und die Tasshack-Integration melden sich mit Zugangsdaten, die der
lokale Server nicht pruefen kann. Ohne Filter kann deshalb jeder Rechner im LAN
Kommandos senden. ``allowed_clients`` begrenzt das auf einzelne Adressen/Netze.
"""
from __future__ import annotations

import ipaddress
import logging
import re
import time

import events

log = logging.getLogger("access")

# Abgewiesene Clients versuchen es oft sofort wieder: nicht jedes Mal melden
REPORT_INTERVAL = 600.0


class ClientFilter:
    """Leeres ``allowed_clients`` = kein Filter (bisheriges Verhalten).

    Ist etwas eingetragen, gilt nur das, plus ``device_ip`` und der eigene
    Container. Unlesbare Eintraege oeffnen den Zugang nicht.
    """

    def __init__(self, allowed_clients: str = "", device_ip: str = "") -> None:
        entries = [e for e in re.split(r"[\s,;]+", str(allowed_clients or "")) if e]
        self.active = bool(entries)
        self.networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        self._reported: dict[str, float] = {}
        if not self.active:
            return
        if str(device_ip or "").strip():
            entries.append(str(device_ip).strip())
        for entry in entries:
            try:
                self.networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                log.error("allowed_clients: %r ist keine IP-Adresse und kein Netz, ignoriert", entry)

    def allows(self, host: str | None) -> bool:
        if not self.active:
            return True
        try:
            ip = ipaddress.ip_address(str(host or "").split("%", 1)[0])
        except ValueError:
            return False
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return ip.is_loopback or any(ip in net for net in self.networks)

    def check(self, host: str | None, target: str) -> bool:
        """Wie ``allows``, meldet Abweisungen aber im Log und in der Diagnose."""
        if self.allows(host):
            return True
        key, now = f"{target} {host}", time.monotonic()
        if now - self._reported.get(key, -REPORT_INTERVAL) >= REPORT_INTERVAL:
            self._reported[key] = now
            log.warning("%s: %s abgewiesen (nicht in allowed_clients)", target, host)
            events.add("access_reject", target=target, peer=str(host))
        return False
