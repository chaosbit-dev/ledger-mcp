"""Settings, read from the environment by `main()`."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    ledger_dir: Path
    team_domain: str
    audience: str
    allowed_hosts: tuple[str, ...]
    # The pod's own interface; the namespace admits ingress from the tunnel only.
    host: str = "0.0.0.0"
    port: int = 8080

    @classmethod
    def from_env(cls) -> Settings:
        """LEDGER_DIR, ACCESS_TEAM_DOMAIN, ACCESS_AUDIENCE, ALLOWED_HOSTS (comma-separated)."""
        missing = [
            k
            for k in ("LEDGER_DIR", "ACCESS_TEAM_DOMAIN", "ACCESS_AUDIENCE", "ALLOWED_HOSTS")
            if not os.environ.get(k)
        ]
        if missing:
            raise ValueError(f"missing setting(s): {', '.join(missing)}")
        hosts = tuple(h.strip() for h in os.environ["ALLOWED_HOSTS"].split(",") if h.strip())
        return cls(
            ledger_dir=Path(os.environ["LEDGER_DIR"]),
            team_domain=os.environ["ACCESS_TEAM_DOMAIN"],
            audience=os.environ["ACCESS_AUDIENCE"],
            allowed_hosts=hosts,
            port=int(os.environ.get("PORT", "8080")),
        )
