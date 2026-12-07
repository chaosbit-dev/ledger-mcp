"""Shared fixtures: a ledger state directory written the way adjutant's `ledger` writes it, and
the Access team's signing keys served the way Cloudflare serves them.

The ids below stand in for the ones the connector must never return (HUB-CONN-005). Tests search
every answer for them, so each is distinctive.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

if TYPE_CHECKING:
    from pathlib import Path

TEAM_DOMAIN = "team.cloudflareaccess.test"
AUDIENCE = "aud-ledger"
HOST = "mcp-ledger.test"
EMAIL = "operator@example.invalid"

SID = "11111111-2222-3333-4444-555555555555"
OTHER_SID = "66666666-7777-8888-9999-000000000000"
APP = "session_01WITHHELDWITHHELDWITHHELD"
WINDOW_ID = "@4242"
WITHHELD = (SID, OTHER_SID, APP, WINDOW_ID)
NOW = time.time()
HOUR = 3600


def write_ledger(directory: Path, name: str, items: list[dict[str, Any]]) -> None:
    """One ledger file, in the ledger's own shape and formatting."""
    data = {"next": len(items) + 1, "items": items}
    (directory / f"{name}.json").write_text(json.dumps(data, indent=1) + "\n")


@dataclass
class Ledger:
    path: Path
    now: float


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    """A ledger with a fresh claim, a stale one, open and closed threads, and two sessions."""
    d = tmp_path / "ledger"
    d.mkdir()
    write_ledger(
        d,
        "claims",
        [
            {
                "session": "abc123",
                "scope": "repo:gonk-infra/k8s",
                "what": "netpol",
                "since": int(NOW - 600),
                "sid": SID,
            },
            {
                "session": "def456",
                "scope": "repo:adjutant",
                "what": "old work",
                "since": int(NOW - 13 * HOUR),
                "sid": OTHER_SID,
            },
            {
                "session": "pending:kick",
                "scope": "system:registry",
                "what": "prune",
                "since": int(NOW - 60),
            },
        ],
    )
    write_ledger(
        d,
        "threads",
        [
            {
                "id": 1,
                "session": "abc123",
                "where": "gonk-infra#900",
                "what": "frigate",
                "since": int(NOW - 2 * HOUR),
                "closed": None,
                "sid": SID,
            },
            {
                "id": 2,
                "session": "def456",
                "where": "-",
                "what": "an idea",
                "since": int(NOW - HOUR),
                "closed": None,
                "sid": OTHER_SID,
            },
            {
                "id": 3,
                "session": "abc123",
                "where": "adjutant#1",
                "what": "done thing",
                "since": int(NOW - 3 * HOUR),
                "closed": "https://example.invalid/pr/1",
            },
        ],
    )
    write_ledger(
        d,
        "sessions",
        [
            {
                "ref": "abc123",
                "since": int(NOW - 5 * HOUR),
                "session_id": SID,
                "app_session": APP,
                "window": "vigil-netpol",
                "window_id": WINDOW_ID,
                "seen": int(NOW - 60),
            },
            {
                "ref": "def456",
                "since": int(NOW - 20 * HOUR),
                "session_id": OTHER_SID,
                "retired": int(NOW - HOUR),
            },
        ],
    )
    return Ledger(path=d, now=NOW)


class AccessKeys:
    """The Access team's signing keys, served the way Cloudflare serves them."""

    def __init__(self) -> None:
        self._keys: dict[str, rsa.RSAPrivateKey] = {}
        self.current = "kid-1"
        self._keys[self.current] = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def rotate(self) -> str:
        """Start signing with a new key, keeping the old one published, as Cloudflare does."""
        self.current = f"kid-{len(self._keys) + 1}"
        self._keys[self.current] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return self.current

    def transport(self) -> httpx2.MockTransport:
        def handle(request: httpx2.Request) -> httpx2.Response:
            assert request.url.host == TEAM_DOMAIN
            assert request.url.path == "/cdn-cgi/access/certs"
            keys = []
            for kid, key in self._keys.items():
                jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
                keys.append({**jwk, "kid": kid, "alg": "RS256", "use": "sig"})
            return httpx2.Response(200, json={"keys": keys})

        return httpx2.MockTransport(handle)

    def token(
        self,
        *,
        key: rsa.RSAPrivateKey | None = None,
        headers: dict[str, Any] | None = None,
        **overrides: Any,
    ) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "aud": [AUDIENCE],
            "iss": f"https://{TEAM_DOMAIN}",
            "iat": now,
            "nbf": now,
            "exp": now + 300,
            "email": EMAIL,
        }
        claims.update(overrides)
        signing: Any = key or self._keys[self.current]
        return jwt.encode(
            claims, signing, algorithm="RS256", headers={"kid": self.current, **(headers or {})}
        )


@pytest.fixture
def access_keys() -> AccessKeys:
    return AccessKeys()
