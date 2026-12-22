"""A run token is a bearer name for one run's grant; the book holds only its hash, so listing the directory leaks nothing."""

import hashlib
import json
from pathlib import Path

from teatree.agent_sandbox.grants import Grant, GrantBook, GrantScope
from teatree.utils.env import RUN_TASK_ENV


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _book(tmp_path: Path, clock: Clock | None = None) -> GrantBook:
    return GrantBook(tmp_path / "grants", clock=clock or Clock())


class TestMintingAndLookingUp:
    def test_a_minted_token_resolves_to_its_grant(self, tmp_path: Path) -> None:
        book = _book(tmp_path)

        token = book.mint(task_id=7, mcp_flags=("--read-only",), lifetime_seconds=60, env={RUN_TASK_ENV: "7"})

        assert book.lookup(token) == Grant(
            task_id=7, mcp_flags=("--read-only",), expires_at=1060.0, env=((RUN_TASK_ENV, "7"),)
        )

    def test_the_tickets_references_ride_with_the_grant_and_are_empty_when_none_were_given(
        self, tmp_path: Path
    ) -> None:
        book = _book(tmp_path)

        with_refs = book.mint(task_id=7, mcp_flags=(), lifetime_seconds=60, scope=GrantScope(("42", "535")))
        without = book.mint(task_id=7, mcp_flags=(), lifetime_seconds=60)

        assert book.lookup(with_refs) == Grant(task_id=7, mcp_flags=(), expires_at=1060.0, ticket_refs=("42", "535"))
        assert book.lookup(without) == Grant(task_id=7, mcp_flags=(), expires_at=1060.0)

    def test_a_grant_written_before_tickets_were_named_still_resolves_with_none(self, tmp_path: Path) -> None:
        book = _book(tmp_path)
        token = book.mint(task_id=7, mcp_flags=(), lifetime_seconds=60)
        path = tmp_path / "grants" / f"{hashlib.sha256(token.encode()).hexdigest()}.json"
        legacy = json.loads(path.read_text(encoding="utf-8"))
        del legacy["ticket_refs"]
        path.write_text(json.dumps(legacy), encoding="utf-8")

        assert book.lookup(token) == Grant(task_id=7, mcp_flags=(), expires_at=1060.0)

    def test_an_unknown_token_resolves_to_nothing(self, tmp_path: Path) -> None:
        assert _book(tmp_path).lookup("never-minted") is None

    def test_two_runs_get_different_tokens(self, tmp_path: Path) -> None:
        book = _book(tmp_path)

        assert book.mint(task_id=1, mcp_flags=(), lifetime_seconds=60) != book.mint(
            task_id=1, mcp_flags=(), lifetime_seconds=60
        )

    def test_a_revoked_token_resolves_to_nothing(self, tmp_path: Path) -> None:
        book = _book(tmp_path)
        token = book.mint(task_id=7, mcp_flags=(), lifetime_seconds=60)

        book.revoke(token)

        assert book.lookup(token) is None

    def test_revoking_a_token_that_is_gone_is_not_an_error(self, tmp_path: Path) -> None:
        _book(tmp_path).revoke("never-minted")

    def test_an_expired_token_resolves_to_nothing(self, tmp_path: Path) -> None:
        clock = Clock()
        book = _book(tmp_path, clock)
        token = book.mint(task_id=7, mcp_flags=(), lifetime_seconds=60)

        clock.now = 1060.0

        assert book.lookup(token) is None

    def test_a_grant_file_that_is_not_a_grant_resolves_to_nothing(self, tmp_path: Path) -> None:
        book = _book(tmp_path)
        token = book.mint(task_id=7, mcp_flags=(), lifetime_seconds=60)
        (tmp_path / "grants" / f"{hashlib.sha256(token.encode()).hexdigest()}.json").write_text("{", encoding="utf-8")

        assert book.lookup(token) is None


class TestWhatTheDirectoryShows:
    def test_a_slot_listing_it_learns_no_token(self, tmp_path: Path) -> None:
        book = _book(tmp_path)
        token = book.mint(task_id=7, mcp_flags=("--read-only",), lifetime_seconds=60)

        files = list((tmp_path / "grants").iterdir())

        assert [file.stem for file in files] == [hashlib.sha256(token.encode()).hexdigest()]
        assert token not in files[0].read_text(encoding="utf-8")

    def test_minting_sweeps_away_what_has_expired(self, tmp_path: Path) -> None:
        clock = Clock()
        book = _book(tmp_path, clock)
        stale = book.mint(task_id=1, mcp_flags=(), lifetime_seconds=10)
        clock.now = 2000.0

        book.mint(task_id=2, mcp_flags=(), lifetime_seconds=10)

        assert book.lookup(stale) is None
        assert len(list((tmp_path / "grants").iterdir())) == 1
