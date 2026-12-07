"""The ledger's on-disk format, as adjutant's fixtures pin it (HUB-CONN-011).

tests/fixtures/ledger-format/ holds copies of adjutant's scripts/tests/fixtures/ledger-format/,
and SOURCE names the adjutant commit they were copied from. Changing the format means changing
adjutant's fixtures and copying them here in the same change set.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from ledger_mcp.reader import read_claims, read_sessions, read_threads

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ledger-format"
FILES = ("claims", "threads", "sessions")


# @spec HUB-CONN-011
def test_fixtures_are_adjutants_with_the_commit_they_came_from() -> None:
    source = (FIXTURES / "SOURCE").read_text()
    assert re.search(r"^adjutant [0-9a-f]{40}$", source, re.M), source
    for name in FILES:
        assert (FIXTURES / f"{name}.json").is_file(), name


# @spec HUB-CONN-011, HUB-CONN-005
def test_the_connector_answers_every_fixture(tmp_path: Path) -> None:
    for name in FILES:
        shutil.copy(FIXTURES / f"{name}.json", tmp_path / f"{name}.json")
    claims = read_claims(tmp_path)["claims"]
    threads = read_threads(tmp_path)["threads"]
    sessions = read_sessions(tmp_path)["sessions"]
    assert claims and threads and sessions
    raw = {name: json.loads((FIXTURES / f"{name}.json").read_text()) for name in FILES}
    open_ids = {t["id"] for t in raw["threads"]["items"] if t["closed"] is None}
    assert {t["id"] for t in threads} == open_ids
    assert len(claims) == len(raw["claims"]["items"])
    withheld = [
        str(item[key])
        for name in FILES
        for item in raw[name]["items"]
        for key in ("sid", "session_id", "app_session", "window_id")
        if key in item
    ]
    assert withheld, "the fixtures hold no id to withhold"
    text = json.dumps([claims, threads, sessions])
    for value in withheld:
        assert value not in text
