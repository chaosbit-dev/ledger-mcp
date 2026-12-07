"""Cloudflare Access in front of the MCP application: host check, then the Access token.

Adapted from obsidian-git-mcp's `access.py` (same author, MIT). The Access application's policy
decides who may sign in; this re-checks the token Access attaches, so a request that reaches the
pod some other way is refused (HUB-CONN-012).
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import anyio
import httpx2
import jwt
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEALTH_PATH = "/healthz"
JWT_HEADER = "cf-access-jwt-assertion"
PATH_LOG_LIMIT = 200
# How long a fetched key set is trusted to be complete, in seconds.
KEY_REFETCH_INTERVAL = 60.0

logger = logging.getLogger("ledger_mcp.access")


class AccessDenied(Exception):
    """The Access token is missing or does not validate. The message is the reason."""


class AccessValidator:
    """Validates Cloudflare Access tokens against the team's signing keys."""

    def __init__(
        self,
        team_domain: str,
        audience: str,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._issuer = f"https://{team_domain}"
        self._certs_url = f"{self._issuer}/cdn-cgi/access/certs"
        self._audience = audience
        self._http = httpx2.AsyncClient(transport=transport, timeout=10.0)
        self._keys: dict[str, jwt.PyJWK] = {}
        self._clock = clock
        self._fetched_at: float | None = None
        self._lock = anyio.Lock()

    async def _fetch_keys(self) -> None:
        # A failed attempt counts as a fetch, so an outage at Cloudflare cannot turn every
        # request carrying an unknown key id into a fetch.
        self._fetched_at = self._clock()
        try:
            response = await self._http.get(self._certs_url)
            response.raise_for_status()
            body = response.json()
        except (httpx2.HTTPError, ValueError):
            raise AccessDenied("signing keys unavailable") from None
        entries = body.get("keys") if isinstance(body, dict) else None
        if not isinstance(entries, list):
            raise AccessDenied("signing keys unavailable")
        keys: dict[str, jwt.PyJWK] = {}
        for entry in entries:
            try:
                key = jwt.PyJWK.from_dict(entry)
            except (jwt.PyJWTError, TypeError, AttributeError, KeyError, ValueError):
                continue
            if key.key_id:
                keys[key.key_id] = key
        self._keys = keys

    async def _signing_key(self, kid: str) -> jwt.PyJWK:
        async with self._lock:
            # An unknown key id may be a rotation: look again, but no more often than the
            # interval, or a caller inventing key ids could make every request a fetch.
            if kid not in self._keys and (
                self._fetched_at is None
                or self._clock() - self._fetched_at >= KEY_REFETCH_INTERVAL
            ):
                await self._fetch_keys()
        try:
            return self._keys[kid]
        except KeyError:
            raise AccessDenied("unknown signing key") from None

    # @spec HUB-CONN-012
    async def validate(self, token: str) -> dict[str, Any]:
        """Return the token's claims, or raise `AccessDenied`."""
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError:
            raise AccessDenied("malformed token") from None
        if not isinstance(kid, str) or not kid:
            raise AccessDenied("token names no signing key")
        key = await self._signing_key(kid)
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": ["exp", "aud", "iss"]},
            )
        except jwt.PyJWTError:
            raise AccessDenied("token failed validation") from None
        return claims

    async def aclose(self) -> None:
        await self._http.aclose()


def host_allowed(host: str | None, allowed: Iterable[str]) -> bool:
    """Whether a Host header names an allowed host; a port, if any, is not part of the name."""
    if not host:
        return False
    host = host.strip().lower()
    name = host.rsplit(":", 1)[0] if not host.endswith("]") and ":" in host else host
    names = {entry.strip().lower() for entry in allowed}
    return host in names or name in names


class AccessMiddleware:
    """Everything but `/healthz` passes the host check and Access first."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        validator: AccessValidator,
        allowed_hosts: Iterable[str],
        healthy: Callable[[], bool],
    ) -> None:
        self._app = app
        self._validator = validator
        self._allowed_hosts = tuple(allowed_hosts)
        self._healthy = healthy

    # @spec HUB-CONN-012
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            # Anything else (a websocket) is refused here, not left to the router.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        if scope["path"] == HEALTH_PATH:
            # Kubelet probes arrive with the pod IP as Host and carry no Access token. Healthy
            # means the ledger directory can be read: a pod that cannot see it must not serve.
            healthy = await anyio.to_thread.run_sync(self._healthy)
            await Response(status_code=200 if healthy else 503)(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if not host_allowed(headers.get("host"), self._allowed_hosts):
            await self._refuse(scope, receive, send, 421, "host not allowed")
            return
        token = headers.get(JWT_HEADER)
        if not token:
            await self._refuse(scope, receive, send, 401, "missing Access token")
            return
        try:
            claims = await self._validator.validate(token)
        except AccessDenied as denied:
            await self._refuse(scope, receive, send, 401, str(denied))
            return
        email = claims.get("email")
        caller = email if isinstance(email, str) else None

        async def watched(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] >= 400:
                log_refusal(scope, int(message["status"]), "refused by the MCP app", caller)
            await send(message)

        await self._app(scope, receive, watched)

    async def _refuse(
        self, scope: Scope, receive: Receive, send: Send, status: int, reason: str
    ) -> None:
        log_refusal(scope, status, reason, None)
        error = {401: "unauthorized", 421: "misdirected"}.get(status, "refused")
        await JSONResponse({"error": error, "detail": reason}, status_code=status)(
            scope, receive, send
        )


def log_refusal(scope: Scope, status: int, reason: str, email: str | None) -> None:
    """One line per request answered with an error; never the Access token."""
    line: dict[str, Any] = {
        "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "status": status,
        "method": scope.get("method"),
        "path": str(scope.get("path", ""))[:PATH_LOG_LIMIT],
        "email": email,
        "reason": reason,
    }
    logger.info(json.dumps(line))
