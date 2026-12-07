"""Read the ledger's files and shape the answers the tools return.

The format is the contract in homelab-batch docs/intent/operator-hub/operator-hub-design.md,
"The ledger's on-disk format", which adjutant's `ledger` owns. The ledger writes each file whole
and renames it into place, so a read here takes no lock and writes nothing (HUB-CONN-007). A file
that does not match the format is refused, never guessed at (HUB-CONN-008).
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

STALE_HOURS = 12

NUMBER = (int, float)
# Per file: the fields an item must carry, and the fields it may carry, with their JSON types.
# `bool` is excluded from numbers below: JSON true is not a time.
REQUIRED: dict[str, dict[str, tuple[type, ...]]] = {
    "claims": {"session": (str,), "scope": (str,), "what": (str,), "since": NUMBER},
    "threads": {
        "id": (int,),
        "session": (str,),
        "where": (str,),
        "what": (str,),
        "since": NUMBER,
        "closed": (type(None), str),
    },
    "sessions": {"ref": (str,), "since": NUMBER},
}
OPTIONAL: dict[str, dict[str, tuple[type, ...]]] = {
    "claims": {},
    "threads": {},
    "sessions": {"window": (str,), "retired": NUMBER},
}


class LedgerFormatError(Exception):
    """A ledger file that does not parse or does not match its shape. The message names it."""


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def overlaps(a: str, b: str) -> bool:
    """The ledger's overlap rule (`ledger check`): equal, or one is a path prefix of the other."""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _typed(value: Any, types: tuple[type, ...]) -> bool:
    if isinstance(value, bool) and bool not in types:
        return False
    return isinstance(value, types)


def _load(directory: Path, name: str) -> list[dict[str, Any]]:
    """The items of `<name>.json`, checked against the format; [] if not written yet."""
    filename = f"{name}.json"
    path = directory / filename
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        # The ledger creates each file on its first write of that kind.
        return []
    except (OSError, UnicodeDecodeError) as error:
        raise LedgerFormatError(f"{filename}: unreadable ({type(error).__name__})") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise LedgerFormatError(f"{filename}: not valid JSON") from None
    if not isinstance(data, dict) or set(data) != {"next", "items"}:
        raise LedgerFormatError(f"{filename}: expected an object with next and items")
    if not _typed(data["next"], (int,)) or not isinstance(data["items"], list):
        raise LedgerFormatError(f"{filename}: next must be an integer and items a list")
    for index, item in enumerate(data["items"]):
        if not isinstance(item, dict):
            raise LedgerFormatError(f"{filename}: item {index} is not an object")
        for key, types in REQUIRED[name].items():
            if key not in item or not _typed(item[key], types):
                raise LedgerFormatError(f"{filename}: item {index} has no valid {key}")
        for key, types in OPTIONAL[name].items():
            if key in item and not _typed(item[key], types):
                raise LedgerFormatError(f"{filename}: item {index} has an invalid {key}")
    items: list[dict[str, Any]] = data["items"]
    return items


def _answer(key: str, rows: list[dict[str, Any]], read_at: float) -> dict[str, Any]:
    # @spec HUB-CONN-006
    return {"read_at": iso(read_at), key: rows}


# @spec HUB-CONN-001, HUB-CONN-004, HUB-CONN-005, HUB-CONN-007, HUB-CONN-008
def read_claims(
    directory: Path, *, session: str | None = None, scope: str | None = None
) -> dict[str, Any]:
    """Live claims, optionally held by `session` and overlapping `scope`."""
    items = _load(directory, "claims")
    read_at = time.time()
    rows = [
        {
            "scope": c["scope"],
            "what": c["what"],
            "session": c["session"],
            "since": iso(c["since"]),
            "stale": read_at - c["since"] > STALE_HOURS * 3600,
        }
        for c in sorted(items, key=lambda c: (c["scope"], c["session"]))
        if (session is None or c["session"] == session)
        and (scope is None or overlaps(c["scope"], scope))
    ]
    return _answer("claims", rows, read_at)


# @spec HUB-CONN-001, HUB-CONN-004, HUB-CONN-005, HUB-CONN-007, HUB-CONN-008
def read_threads(directory: Path, *, session: str | None = None) -> dict[str, Any]:
    """Open threads, optionally held by `session`."""
    items = _load(directory, "threads")
    read_at = time.time()
    rows = [
        {
            "id": t["id"],
            "session": t["session"],
            "where": t["where"],
            "what": t["what"],
            "since": iso(t["since"]),
        }
        for t in sorted(items, key=lambda t: t["id"])
        if t["closed"] is None and (session is None or t["session"] == session)
    ]
    return _answer("threads", rows, read_at)


# @spec HUB-CONN-001, HUB-CONN-004, HUB-CONN-005, HUB-CONN-007, HUB-CONN-008
def read_sessions(directory: Path) -> dict[str, Any]:
    """Recorded sessions: ref, window name, first seen, and retirement if any."""
    items = _load(directory, "sessions")
    read_at = time.time()
    rows: list[dict[str, Any]] = []
    for s in sorted(items, key=lambda s: s["ref"]):
        row: dict[str, Any] = {"ref": s["ref"], "since": iso(s["since"])}
        if "window" in s:
            row["window"] = s["window"]
        if "retired" in s:
            row["retired"] = iso(s["retired"])
        rows.append(row)
    return _answer("sessions", rows, read_at)
