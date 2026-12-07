"""What the connector reads from the ledger's files and what it answers.

Design: homelab-batch docs/intent/operator-hub/operator-hub-design.md, "The Ledger Connector" and
"The ledger's on-disk format".
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest

from ledger_mcp.reader import LedgerFormatError, read_claims, read_sessions, read_threads
from tests.conftest import OTHER_SID, SID, WITHHELD, Ledger, write_ledger

if TYPE_CHECKING:
    from pathlib import Path


def scopes(answer: dict[str, Any]) -> list[str]:
    return sorted(c["scope"] for c in answer["claims"])


# --- claims, threads and sessions -----------------------------------------------------------


# @spec HUB-CONN-001, HUB-CONN-004
def test_claims_returns_every_live_claim_with_its_fields(ledger: Ledger) -> None:
    answer = read_claims(ledger.path)
    assert scopes(answer) == ["repo:adjutant", "repo:gonk-infra/k8s", "system:registry"]
    first = next(c for c in answer["claims"] if c["scope"] == "repo:gonk-infra/k8s")
    assert first["what"] == "netpol"
    assert first["session"] == "abc123"
    assert first["since"].endswith("Z")
    assert first["stale"] is False


# @spec HUB-CONN-004
def test_a_claim_older_than_twelve_hours_is_marked_stale(ledger: Ledger) -> None:
    answer = read_claims(ledger.path)
    stale = {c["scope"]: c["stale"] for c in answer["claims"]}
    assert stale["repo:adjutant"] is True
    assert stale["system:registry"] is False


# @spec HUB-CONN-001
def test_claims_filter_by_session(ledger: Ledger) -> None:
    assert scopes(read_claims(ledger.path, session="abc123")) == ["repo:gonk-infra/k8s"]
    assert scopes(read_claims(ledger.path, session="nobody")) == []


# @spec HUB-CONN-001
@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ("repo:gonk-infra", ["repo:gonk-infra/k8s"]),  # a wider scope overlaps a narrower one
        ("repo:gonk-infra/k8s/workloads", ["repo:gonk-infra/k8s"]),  # and the other way round
        ("repo:gonk-infra/k8s", ["repo:gonk-infra/k8s"]),
        ("repo:gonk", []),  # a prefix that is not a path segment does not overlap
        ("repo:adjutant/scripts", ["repo:adjutant"]),
        ("system:registry", ["system:registry"]),
        ("system:k3s-api", []),
    ],
)
def test_claims_filter_by_scope_the_way_ledger_check_overlaps(
    ledger: Ledger, scope: str, expected: list[str]
) -> None:
    assert scopes(read_claims(ledger.path, scope=scope)) == expected


# @spec HUB-CONN-001
def test_claims_filters_combine(ledger: Ledger) -> None:
    assert scopes(read_claims(ledger.path, session="def456", scope="repo:gonk-infra")) == []


# @spec HUB-CONN-001, HUB-CONN-004
def test_threads_returns_only_open_threads_with_their_fields(ledger: Ledger) -> None:
    answer = read_threads(ledger.path)
    assert [t["id"] for t in answer["threads"]] == [1, 2]
    first = answer["threads"][0]
    assert first == {
        "id": 1,
        "session": "abc123",
        "where": "gonk-infra#900",
        "what": "frigate",
        "since": first["since"],
    }
    assert first["since"].endswith("Z")


# @spec HUB-CONN-001
def test_threads_filter_by_session(ledger: Ledger) -> None:
    assert [t["id"] for t in read_threads(ledger.path, session="def456")["threads"]] == [2]


# @spec HUB-CONN-004
def test_sessions_returns_ref_window_first_seen_and_retirement(ledger: Ledger) -> None:
    rows = {s["ref"]: s for s in read_sessions(ledger.path)["sessions"]}
    assert set(rows) == {"abc123", "def456"}
    assert rows["abc123"]["window"] == "vigil-netpol"
    assert rows["abc123"]["since"].endswith("Z")
    assert rows["abc123"].get("retired") is None
    assert rows["def456"]["retired"].endswith("Z")


# @spec HUB-CONN-005
def test_no_answer_carries_a_session_app_or_window_id(ledger: Ledger) -> None:
    for read in (read_claims, read_threads, read_sessions):
        answer = read(ledger.path)
        text = json.dumps(answer)
        for value in WITHHELD:
            assert value not in text
        for key in ("sid", "session_id", "app_session", "window_id"):
            assert f'"{key}"' not in text


# @spec HUB-CONN-006
def test_every_answer_carries_the_utc_time_the_files_were_read(ledger: Ledger) -> None:
    before = datetime.now(UTC).replace(microsecond=0)
    for read in (read_claims, read_threads, read_sessions):
        answer = read(ledger.path)
        read_at = answer["read_at"]
        assert read_at.endswith("Z")
        when = datetime.strptime(read_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        assert before <= when <= datetime.now(UTC)


# @spec HUB-CONN-015
def test_a_ledger_file_not_yet_written_reads_as_empty(tmp_path: Path) -> None:
    # The ledger writes a file on its first write of that kind; until then there is nothing.
    empty = tmp_path / "ledger"
    empty.mkdir()
    assert read_claims(empty)["claims"] == []
    assert read_threads(empty)["threads"] == []
    assert read_sessions(empty)["sessions"] == []


# --- reading without the lock ----------------------------------------------------------------


# @spec HUB-CONN-007
def test_reads_take_no_lock_and_write_nothing(ledger: Ledger) -> None:
    before = sorted(p.name for p in ledger.path.iterdir())
    for f in ledger.path.iterdir():
        f.chmod(stat.S_IRUSR)
    ledger.path.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        with mock.patch.object(fcntl, "flock", side_effect=AssertionError("took a lock")):
            read_claims(ledger.path)
            read_threads(ledger.path)
            read_sessions(ledger.path)
    finally:
        ledger.path.chmod(stat.S_IRWXU)
    assert sorted(p.name for p in ledger.path.iterdir()) == before


# --- a file that does not match the format ---------------------------------------------------


BAD: list[tuple[str, str]] = [
    ("claims", "{not json"),
    ("claims", json.dumps({"next": 1, "items": {}})),
    ("claims", json.dumps({"items": []})),
    ("claims", json.dumps({"next": 2, "items": [{"session": "a", "what": "w", "since": 1}]})),
    (
        "claims",
        json.dumps(
            {
                "next": 2,
                "items": [{"session": "a", "scope": "repo:x", "what": "w", "since": "yesterday"}],
            }
        ),
    ),
    (
        "threads",
        json.dumps(
            {
                "next": 2,
                "items": [
                    {
                        "id": "1",
                        "session": "a",
                        "where": "-",
                        "what": "w",
                        "since": 1,
                        "closed": None,
                    }
                ],
            }
        ),
    ),
    (
        "threads",
        json.dumps(
            {
                "next": 2,
                "items": [{"id": 1, "session": "a", "where": "-", "what": "w", "since": 1}],
            }
        ),
    ),
    ("sessions", json.dumps({"next": 2, "items": [{"since": 1}]})),
    ("sessions", json.dumps({"next": 2, "items": [{"ref": "a", "since": 1, "window": 7}]})),
    ("sessions", json.dumps([])),
]
READERS = {"claims": read_claims, "threads": read_threads, "sessions": read_sessions}


# @spec HUB-CONN-008
@pytest.mark.parametrize(("name", "text"), BAD)
def test_a_file_that_does_not_match_is_refused_naming_the_file(
    ledger: Ledger, name: str, text: str
) -> None:
    (ledger.path / f"{name}.json").write_text(text)
    with pytest.raises(LedgerFormatError) as caught:
        READERS[name](ledger.path)
    assert f"{name}.json" in str(caught.value)


# @spec HUB-CONN-008
def test_one_bad_item_withholds_the_whole_file(ledger: Ledger) -> None:
    items: list[dict[str, Any]] = [
        {"session": "a", "scope": "repo:fine", "what": "ok", "since": 1},
        {"session": "b", "scope": 5, "what": "bad", "since": 1},
    ]
    write_ledger(ledger.path, "claims", items)
    with pytest.raises(LedgerFormatError) as caught:
        read_claims(ledger.path)
    assert "repo:fine" not in str(caught.value)


# @spec HUB-CONN-008
def test_a_bad_file_does_not_stop_the_others(ledger: Ledger) -> None:
    (ledger.path / "claims.json").write_text("{not json")
    assert read_threads(ledger.path)["threads"]
    assert read_sessions(ledger.path)["sessions"]


# @spec HUB-CONN-016
def test_unknown_extra_fields_are_ignored(ledger: Ledger) -> None:
    write_ledger(
        ledger.path,
        "claims",
        [{"session": "a", "scope": "repo:x", "what": "w", "since": 1, "future": {"x": 1}}],
    )
    [claim] = read_claims(ledger.path)["claims"]
    assert "future" not in claim


# --- a ledger that is not there, or not the ledger -------------------------------------------


# @spec HUB-CONN-008, HUB-CONN-015
def test_a_missing_ledger_directory_is_an_error_not_an_empty_ledger(tmp_path: Path) -> None:
    # "Nobody holds this" is the answer the lead acts on; a wrong path must not give it.
    for read in (read_claims, read_threads, read_sessions):
        with pytest.raises(LedgerFormatError, match="directory"):
            read(tmp_path / "not-the-ledger")


# @spec HUB-CONN-015
def test_a_file_the_ledger_has_written_before_must_be_there(ledger: Ledger) -> None:
    (ledger.path / ".claims.lock").write_text("")
    (ledger.path / "claims.json").unlink()
    with pytest.raises(LedgerFormatError, match=r"claims\.json"):
        read_claims(ledger.path)


# @spec HUB-CONN-008
def test_a_file_that_is_not_regular_or_too_large_is_refused(ledger: Ledger) -> None:
    (ledger.path / "threads.json").unlink()
    os.mkfifo(ledger.path / "threads.json")
    with pytest.raises(LedgerFormatError, match=r"threads\.json"):
        read_threads(ledger.path)
    with (
        mock.patch("ledger_mcp.reader.MAX_FILE_BYTES", 10),
        pytest.raises(LedgerFormatError, match=r"claims\.json"),
    ):
        read_claims(ledger.path)


# @spec HUB-CONN-008
@pytest.mark.parametrize("since", ["NaN", "Infinity", "1e300", "-1", "253402300800"])
def test_a_time_out_of_range_is_refused_naming_the_file(ledger: Ledger, since: str) -> None:
    item = '{"session": "a", "scope": "repo:x", "what": "w", "since": ' + since + "}"
    (ledger.path / "claims.json").write_text('{"next": 2, "items": [' + item + "]}")
    with pytest.raises(LedgerFormatError, match=r"claims\.json"):
        read_claims(ledger.path)


# --- one session under two labels ------------------------------------------------------------


# @spec HUB-CONN-017
def test_session_filter_counts_entries_with_the_same_session_id(ledger: Ledger) -> None:
    # A worker adopts pending:vigil-netpol (entries labelled vigil-netpol) and later claims
    # under its ref; the ledger counts both as one session's, by session id.
    write_ledger(
        ledger.path,
        "claims",
        [
            {"session": "vigil-netpol", "scope": "repo:a", "what": "w", "since": 1, "sid": SID},
            {"session": "abc123", "scope": "repo:b", "what": "w", "since": 1, "sid": SID},
            {"session": "def456", "scope": "repo:c", "what": "w", "since": 1, "sid": OTHER_SID},
        ],
    )
    assert scopes(read_claims(ledger.path, session="vigil-netpol")) == ["repo:a", "repo:b"]
    # The ref's recorded session id (sessions.json) finds the adopted entries too.
    assert scopes(read_claims(ledger.path, session="abc123")) == ["repo:a", "repo:b"]
    assert [t["id"] for t in read_threads(ledger.path, session="abc123")["threads"]] == [1]
