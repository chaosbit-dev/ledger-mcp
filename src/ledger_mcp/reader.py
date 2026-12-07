"""Read the ledger's files and shape the answers the tools return.

The format is the contract in homelab-batch docs/intent/operator-hub/operator-hub-design.md,
"The ledger's on-disk format", which adjutant's `ledger` owns. The ledger writes each file whole
and renames it into place, so a read here takes no lock and writes nothing (HUB-CONN-007). A file
that does not match the format is refused, never guessed at (HUB-CONN-008).
"""

from __future__ import annotations

import json
import math
import stat
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

STALE_HOURS = 12
# The ledger's files hold a few hundred entries; anything this large is not the ledger.
MAX_FILE_BYTES = 8 * 1024 * 1024
# Epoch seconds a timestamp may hold: from 1970 to the end of year 9999.
MAX_EPOCH = 253402300799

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
    if types is NUMBER and isinstance(value, NUMBER):
        return math.isfinite(value) and 0 <= value <= MAX_EPOCH
    return isinstance(value, types)


def check_dir(directory: Path) -> None:
    """Raise unless the ledger directory exists and can be listed.

    A missing directory must not read as an empty ledger: "nobody holds this" is the answer
    the lead acts on.
    """
    try:
        mode = directory.stat().st_mode
    except OSError as error:
        raise LedgerFormatError(f"ledger directory unreadable ({type(error).__name__})") from None
    if not stat.S_ISDIR(mode):
        raise LedgerFormatError("ledger directory is not a directory")


# @spec HUB-CONN-015, HUB-CONN-016
def _load(directory: Path, name: str) -> list[dict[str, Any]]:
    """The items of `<name>.json`, checked against the format; [] if not written yet."""
    filename = f"{name}.json"
    path = directory / filename
    check_dir(directory)
    try:
        info = path.stat()
    except FileNotFoundError:
        if (directory / f".{name}.lock").exists():
            # The ledger has written this file before; it never deletes one.
            raise LedgerFormatError(f"{filename}: missing") from None
        # The ledger creates each file on its first write of that kind.
        return []
    except OSError as error:
        raise LedgerFormatError(f"{filename}: unreadable ({type(error).__name__})") from None
    if not stat.S_ISREG(info.st_mode):
        raise LedgerFormatError(f"{filename}: not a regular file")
    if info.st_size > MAX_FILE_BYTES:
        raise LedgerFormatError(f"{filename}: larger than {MAX_FILE_BYTES} bytes")
    try:
        text = path.read_text(encoding="utf-8")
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


# @spec HUB-CONN-017
def _session_ids(directory: Path, session: str, *item_lists: list[dict[str, Any]]) -> set[str]:
    """The Claude session ids recorded for `session`, so its entries under another label match.

    The ledger counts entries with one session id as one session's, whatever label each carries
    (a worker adopts `pending:<name>` and later claims under its ref). The ids stay in here.
    """
    ids = {
        r["session_id"]
        for r in _load(directory, "sessions")
        if r["ref"] == session and isinstance(r.get("session_id"), str) and r["session_id"]
    }
    for items in item_lists:
        ids |= {
            i["sid"]
            for i in items
            if i["session"] == session and isinstance(i.get("sid"), str) and i["sid"]
        }
    return ids


def _held(item: dict[str, Any], session: str, ids: set[str]) -> bool:
    sid = item.get("sid")
    return item["session"] == session or (isinstance(sid, str) and sid in ids)


def _answer(key: str, rows: list[dict[str, Any]], read_at: float) -> dict[str, Any]:
    # @spec HUB-CONN-006
    return {"read_at": iso(read_at), key: rows}


# @spec HUB-CONN-001, HUB-CONN-004, HUB-CONN-005, HUB-CONN-007, HUB-CONN-008
def read_claims(
    directory: Path, *, session: str | None = None, scope: str | None = None
) -> dict[str, Any]:
    """Live claims, optionally held by `session` and overlapping `scope`."""
    items = _load(directory, "claims")
    ids = _session_ids(directory, session, items) if session is not None else set()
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
        if (session is None or _held(c, session, ids))
        and (scope is None or overlaps(c["scope"], scope))
    ]
    return _answer("claims", rows, read_at)


# @spec HUB-CONN-001, HUB-CONN-004, HUB-CONN-005, HUB-CONN-007, HUB-CONN-008
def read_threads(directory: Path, *, session: str | None = None) -> dict[str, Any]:
    """Open threads, optionally held by `session`."""
    items = _load(directory, "threads")
    ids = _session_ids(directory, session, items) if session is not None else set()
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
        if t["closed"] is None and (session is None or _held(t, session, ids))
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
