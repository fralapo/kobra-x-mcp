"""The test suite only runs when ``KOBRA_HOST`` is a loopback address.

Every test module imports this module first. Importing it with ``KOBRA_HOST`` unset, empty,
or set to anything that is not loopback (127.0.0.0/8, ::1 or ``localhost``) stops the run
before the server module is even imported. The tests never talk to a real printer; this
guard makes sure that a mistyped environment cannot point them at one either.
"""

from __future__ import annotations

import ipaddress
import os

REFUSAL = (
    "Tests refused: KOBRA_HOST must be a loopback address (127.0.0.1, ::1 or localhost). "
    "The suite only talks to the in-memory fake printer; never run it against a real printer."
)


def is_loopback_host(value: str | None) -> bool:
    """True only for ``localhost`` or a loopback IP literal (IPv4 127.0.0.0/8, IPv6 ::1)."""
    if value is None:
        return False
    host = value.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_loopback() -> None:
    if not is_loopback_host(os.environ.get("KOBRA_HOST")):
        raise SystemExit(REFUSAL)


require_loopback()
