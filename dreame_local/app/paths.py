"""Dateinamen aus Requests sicher auf ein Verzeichnis begrenzen."""
from __future__ import annotations

from pathlib import Path


def safe_path(root: Path, name: str) -> Path | None:
    """Pfad unterhalb von ``root`` oder None.

    Der Name stammt ungeprueft aus dem Netz. ``..``, absolute Pfade und
    Symlinks duerfen nicht aus ``root`` herausfuehren, sonst waeren z. B.
    /data/certs/ca.key lesbar oder beliebige Dateien ueberschreibbar.
    """
    try:
        base = root.resolve()
        target = (base / name).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if target == base or not target.is_relative_to(base):
        return None
    return target
