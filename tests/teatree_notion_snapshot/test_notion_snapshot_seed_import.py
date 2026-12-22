"""Reading the connector's tool-result files, including the ones that are not page fetches.

The search glob matches every Notion fetch a session left behind, so the parser
is what keeps an unrelated or truncated file out of the history: it returns
``None`` rather than seeding a body that would then read as a real observation.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from teatree.notion_snapshot.capture import page_title
from teatree.notion_snapshot.seed_import import import_tool_results, read_tool_result
from teatree.notion_snapshot.store import PendingCapture, SnapshotStore

PAGE = "2222cafe222282228afe2222cafe2222"
DASHED = "2222cafe-2222-8222-8afe-2222cafe2222"


def _write(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload) if not isinstance(payload, str) else payload, encoding="utf-8")
    return path


def _fetch_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "title": "NOTE-1 Shipping",
        "url": f"https://app.notion.com/p/{PAGE}",
        "text": (
            'Here is the result of "view" for the Page with URL x as of 2026-08-11T10:05:00.000Z:\n'
            "<content>## Scope\n\nbody</content>"
        ),
    }
    return payload | overrides


def test_import_counts_the_observation_once_across_duplicate_files_and_other_sources(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path / "history")
    results = tmp_path / "session" / "tool-results"
    results.mkdir(parents=True)
    file = _write(results / "Notion-notion-fetch-1.txt", _fetch_payload())
    _write(results / "Notion-notion-fetch-2.txt", _fetch_payload())
    captured = read_tool_result(file)
    assert captured is not None
    store.record(
        PendingCapture(
            page_id=DASHED,
            body=captured.body,
            title=captured.title,
            url=captured.url,
            source="api",
            captured_at=captured.captured_at,
        )
    )

    first = import_tool_results(store, page_id=DASHED, search_root=tmp_path)
    second = import_tool_results(store, page_id=DASHED, search_root=tmp_path)

    assert (first.matched, first.recorded, first.bodies_written) == (2, 1, 0)
    assert second.recorded == 0
    assert [observation.source for observation in store.observations(DASHED)] == ["api", "mcp"]


class TestAWellFormedPageFetch:
    def test_is_read_with_its_own_capture_time(self, tmp_path: Path) -> None:
        capture = read_tool_result(_write(tmp_path / "fetch.txt", _fetch_payload()))

        assert capture is not None
        assert capture.page_id == DASHED
        assert capture.title == "NOTE-1 Shipping"
        assert capture.body == "## Scope\n\nbody"
        assert capture.captured_at == datetime(2026, 8, 11, 10, 5, tzinfo=UTC)


class TestFilesThatAreNotPageFetches:
    @pytest.mark.parametrize(
        ("name", "payload"),
        [
            ("not-json", "this is not json"),
            ("a-list", ["not", "an", "object"]),
            ("no-content-element", _fetch_payload(text="as of 2026-08-11T10:05:00.000Z: nothing else")),
            ("no-as-of-stamp", _fetch_payload(text="<content>body</content>")),
            ("no-url", _fetch_payload(url="")),
            ("url-without-an-id", _fetch_payload(url="https://app.notion.com/p/not-an-id")),
        ],
    )
    def test_are_skipped_rather_than_seeded(self, tmp_path: Path, name: str, payload: object) -> None:
        assert read_tool_result(_write(tmp_path / f"{name}.txt", payload)) is None

    def test_an_unreadable_file_is_skipped(self, tmp_path: Path) -> None:
        assert read_tool_result(tmp_path / "does-not-exist.txt") is None


class TestReadingAPageTitle:
    def test_finds_the_title_property_whatever_it_is_named(self) -> None:
        page = {"properties": {"Task": {"type": "title", "title": [{"plain_text": "NOTE-1"}]}}}

        assert page_title(page) == "NOTE-1"

    @pytest.mark.parametrize(
        "page",
        [
            {},
            {"properties": "not a mapping"},
            {"properties": {"Status": {"type": "status", "status": {"name": "Done"}}}},
            {"properties": {"Name": {"type": "title", "title": "not a list"}}},
        ],
    )
    def test_is_empty_when_the_page_carries_none(self, page: dict[str, object]) -> None:
        assert page_title(page) == ""
