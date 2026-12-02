"""config/demo.local: the settings of the table-top demo on this machine (written by scripts/demo.sh setup).

Shell-style `KEY=value` lines, `#` comments. Only the keys the preflight checks need are read. The
file also holds the Wi-Fi password and the stage token: those are never taken into the result, so
nothing that is built from it (a report, a log line) can carry them.

Standard library only: both services import this.
"""
from __future__ import annotations

from pathlib import Path

KEYS = ("ROLE", "SSID", "WIFI_DEV", "AP_ADDR", "PEER_ADDR", "AP_PROFILE", "CLIENT_PROFILE")
FILE = "config/demo.local"


def parse(text: str) -> dict[str, str]:
    """The known keys of a demo.local text. Later lines win; quotes around a value are dropped."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        if key not in KEYS:                                # PSK, TOKEN and whatever else: not ours to carry
            continue
        value = value.strip()
        if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
            value = value[1:value.find(value[0], 1)]        # quoted: up to the closing quote
        elif " #" in value:                                # a comment after an unquoted value
            value = value.split(" #", 1)[0].rstrip()
        out[key] = value
    return out


def load(path: Path | str) -> dict[str, str] | None:
    """The settings, or None if this machine has no demo.local (or it cannot be read)."""
    try:
        return parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None


def address(value: str | None) -> str:
    """ "192.168.77.1/24" -> "192.168.77.1" """
    return (value or "").split("/", 1)[0].strip()
