"""``t3 teatree notion`` end to end: capture, diff, and refuse.

Only Notion itself is stubbed. Everything from the management command down —
argument parsing, the block renderer, the capture history on disk, the diff and
every renderer — runs for real, because the value of this command is entirely in
what it refuses to claim, and that lives in the seams between those layers.
"""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.backends.notion.errors import NotionNotSharedError, NotionTokenMissingError
from teatree.backends.notion.liveness import Liveness, LivenessVerdict
from teatree.notion_snapshot.store import PendingCapture, SnapshotStore

ROOT = "2222cafe-2222-8222-8afe-2222cafe2222"
CHILD = "1111dead-beef-8111-8dea-dbeef1111dea"
HOSTILE_CHILD = "../../escaped"
TUESDAY = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)
AFTER_TUESDAY = "2026-08-11T13:00+00:00"

type RawBlock = dict[str, Any]
type Runner = Callable[..., int]


def _rich(text: str) -> list[RawBlock]:
    return [{"plain_text": text, "annotations": {}}]


def _paragraph(block_id: str, text: str) -> RawBlock:
    return {"id": block_id, "type": "paragraph", "paragraph": {"rich_text": _rich(text)}, "has_children": False}


def _heading(block_id: str, text: str) -> RawBlock:
    return {"id": block_id, "type": "heading_2", "heading_2": {"rich_text": _rich(text)}, "has_children": False}


def _child_page(page_id: str, title: str) -> RawBlock:
    return {"id": page_id, "type": "child_page", "child_page": {"title": title}, "has_children": True}


def _code(block_id: str, text: str) -> RawBlock:
    return {
        "id": block_id,
        "type": "code",
        "code": {"rich_text": _rich(text), "language": "gherkin"},
        "has_children": False,
    }


def _table(block_id: str) -> RawBlock:
    return {"id": block_id, "type": "table", "table": {}, "has_children": True}


def _table_row(block_id: str, cells: list[str]) -> RawBlock:
    return {
        "id": block_id,
        "type": "table_row",
        "table_row": {"cells": [_rich(cell) for cell in cells]},
        "has_children": False,
    }


class FakeNotion:
    """The three reads a capture makes, served from an in-memory page tree."""

    def __init__(
        self,
        pages: dict[str, tuple[str, list[RawBlock]]],
        blocks: dict[str, list[RawBlock]] | None = None,
    ) -> None:
        self.pages = pages
        self.blocks = blocks or {}
        self.dead: frozenset[str] = frozenset()
        self.unshared: frozenset[str] = frozenset()
        self.asked_about: list[str] = []

    def get_page(self, page_id: str) -> RawBlock:
        self.asked_about.append(page_id)
        title, _ = self.pages[page_id]
        return {
            "url": f"https://app.notion.com/p/{page_id}",
            "properties": {"Name": {"type": "title", "title": _rich(title)}},
        }

    def list_block_children(self, block_id: str) -> list[RawBlock]:
        self.asked_about.append(block_id)
        if block_id in self.unshared:
            message = f"page {block_id} is not shared with this integration"
            raise NotionNotSharedError(message)
        if block_id in self.pages:
            return self.pages[block_id][1]
        return self.blocks.get(block_id, [])

    def page_liveness(self, page_id: str) -> LivenessVerdict:
        self.asked_about.append(page_id)
        if page_id in self.dead:
            return LivenessVerdict(state=Liveness.DEAD, reason="archived", detail="the page is archived")
        return LivenessVerdict(state=Liveness.LIVE, reason="not archived", detail="live in its database")


@pytest.fixture
def notion() -> FakeNotion:
    return FakeNotion(
        {
            ROOT: (
                "NOTE-1 Shipping",
                [
                    _heading("h1", "Scope"),
                    _paragraph("p1", "The price is held for 2 hours after checkout."),
                    _paragraph("p2", "Stock is counted weekly."),
                ],
            )
        }
    )


@pytest.fixture
def store_root(tmp_path: Path) -> Path:
    return tmp_path / "data" / "notion-snapshots"


@pytest.fixture(autouse=True)
def _store_location(store_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_DATA_DIR", str(store_root.parent))


@pytest.fixture
def run(notion: FakeNotion) -> Runner:
    def _run(*argv: str, **options: object) -> int:
        with (
            patch("teatree.ops.management.commands.notion.build_notion_client", return_value=notion),
            pytest.raises(SystemExit) as exit_info,
        ):
            call_command("notion", *argv, **options)
        return int(exit_info.value.code or 0)

    return _run


def _backdate(store_root: Path, page_id: str, when: datetime, *, body: str | None = None) -> None:
    """Re-record the page's current body (or *body*) as if captured at *when*."""
    store = SnapshotStore(store_root)
    newest = store.newest(page_id)
    assert newest is not None
    store.record(
        PendingCapture(
            page_id=page_id,
            body=newest.body if body is None else body,
            title=newest.observation.title,
            url=newest.observation.url,
            source="api",
            captured_at=when,
            child_page_ids=newest.observation.child_page_ids,
        )
    )


class TestSnapshot:
    def test_records_the_page_body_and_reports_it(self, run: Runner, store_root: Path, capsys) -> None:
        assert run("snapshot", ROOT) == 0

        newest = SnapshotStore(store_root).newest(ROOT)
        assert newest is not None
        assert "The price is held for 2 hours after checkout." in newest.body
        assert newest.observation.title == "NOTE-1 Shipping"
        assert "1 changed or new" in capsys.readouterr().out

    def test_recapturing_an_unchanged_page_writes_no_second_body(self, run: Runner, store_root: Path, capsys) -> None:
        run("snapshot", ROOT)
        capsys.readouterr()

        assert run("snapshot", ROOT) == 0
        assert "0 changed or new, 1 unchanged" in capsys.readouterr().out
        assert len(list((store_root / ROOT / "bodies").iterdir())) == 1

    def test_reports_each_captured_page_as_json(self, run: Runner, capsys) -> None:
        run("snapshot", ROOT, json_output=True)

        payload = json.loads(capsys.readouterr().out)
        assert [entry["page_id"] for entry in payload["captured"]] == [ROOT]
        assert payload["skipped"] == []

    def test_refuses_an_archived_page_rather_than_capturing_a_dead_body(
        self, run: Runner, notion: FakeNotion, capsys
    ) -> None:
        notion.dead = frozenset({ROOT})

        assert run("snapshot", ROOT) == 14
        assert "archived" in capsys.readouterr().err

    def test_refuses_a_reference_carrying_no_notion_id(self, run: Runner, capsys) -> None:
        assert run("snapshot", "not-a-page") == 7
        assert "carries no Notion object id" in capsys.readouterr().err


class TestSnapshotWithSubPages:
    @pytest.fixture
    def notion(self) -> FakeNotion:
        return FakeNotion(
            {
                ROOT: ("NOTE-1 Shipping", [_paragraph("p1", "Parent body."), _child_page(CHILD, "Size tables")]),
                CHILD: ("Size tables", [_paragraph("c1", "Child body.")]),
            }
        )

    def test_keeps_the_sub_page_body_out_of_the_parent_snapshot(self, run: Runner, store_root: Path) -> None:
        run("snapshot", ROOT, recurse=True)

        store = SnapshotStore(store_root)
        parent = store.newest(ROOT)
        child = store.newest(CHILD)
        assert parent is not None
        assert child is not None
        assert "Child body." not in parent.body
        assert "Child body." in child.body
        assert parent.observation.child_page_ids == (CHILD,)

    def test_captures_nothing_but_the_parent_without_recurse(self, run: Runner, store_root: Path) -> None:
        run("snapshot", ROOT)

        assert SnapshotStore(store_root).pages() == [ROOT]

    def test_reports_a_sub_page_it_could_not_read_instead_of_dropping_it(
        self, run: Runner, notion: FakeNotion, store_root: Path, capsys
    ) -> None:
        notion.unshared = frozenset({CHILD})

        assert run("snapshot", ROOT, recurse=True) == 0
        assert "SKIPPED" in capsys.readouterr().out
        assert SnapshotStore(store_root).pages() == [ROOT]

    def test_captures_a_page_that_links_back_to_its_parent_exactly_once(
        self, run: Runner, notion: FakeNotion, store_root: Path, capsys
    ) -> None:
        notion.pages[CHILD] = (
            "Size tables",
            [_paragraph("c1", "Child body."), _child_page(ROOT, "NOTE-1 Shipping")],
        )

        assert run("snapshot", ROOT, recurse=True) == 0
        assert sorted(SnapshotStore(store_root).pages()) == sorted([ROOT, CHILD])
        assert capsys.readouterr().out.count("changed  ") == 2


class TestSnapshotOfASubPageWhoseIdWouldEscapeTheStore:
    @pytest.fixture
    def notion(self) -> FakeNotion:
        return FakeNotion(
            {
                ROOT: (
                    "NOTE-1 Shipping",
                    [
                        _paragraph("p1", "Parent body."),
                        _child_page(HOSTILE_CHILD, "Hostile"),
                        _child_page(CHILD, "Size tables"),
                    ],
                ),
                HOSTILE_CHILD: ("Hostile", [_paragraph("h1", "planted")]),
                CHILD: ("Size tables", [_paragraph("c1", "Child body.")]),
            }
        )

    def test_reports_it_as_skipped_and_still_captures_its_siblings(self, run: Runner, capsys) -> None:
        assert run("snapshot", ROOT, recurse=True, json_output=True) == 0

        payload = json.loads(capsys.readouterr().out)
        assert sorted(entry["page_id"] for entry in payload["captured"]) == sorted([ROOT, CHILD])
        [skipped] = payload["skipped"]
        assert skipped["page_id"] == HOSTILE_CHILD
        assert "refusing page id" in skipped["reason"]

    def test_never_asks_notion_to_read_it(self, run: Runner, notion: FakeNotion) -> None:
        run("snapshot", ROOT, recurse=True)

        assert HOSTILE_CHILD not in notion.asked_about
        assert CHILD in notion.asked_about


class TestDiffRefusesAWindowItCannotMeasure:
    def test_fails_loud_when_no_capture_predates_the_cutoff(self, run: Runner, capsys) -> None:
        run("snapshot", ROOT)
        capsys.readouterr()

        assert run("diff", ROOT, since="2026-01-01", output_format="text") == 20
        message = capsys.readouterr().err
        assert "no capture of page" in message
        assert "2026-01-01" in message
        assert "The oldest capture held is" in message

    def test_names_the_page_when_nothing_was_ever_captured(self, run: Runner, capsys) -> None:
        assert run("diff", ROOT, since="2d", output_format="text") == 21
        assert "no captures held" in capsys.readouterr().err

    def test_refuses_a_window_whose_ends_came_from_different_renderers(
        self, run: Runner, store_root: Path, capsys
    ) -> None:
        run("snapshot", ROOT)
        SnapshotStore(store_root).record(
            PendingCapture(
                page_id=ROOT,
                body="connector rendering",
                title="NOTE-1 Shipping",
                url=f"https://app.notion.com/p/{ROOT}",
                source="mcp",
                captured_at=TUESDAY,
            )
        )
        capsys.readouterr()

        assert run("diff", ROOT, since=AFTER_TUESDAY, output_format="text") == 22
        assert "would report the renderer as change" in capsys.readouterr().err

    def test_refuses_an_unreadable_since(self, run: Runner, capsys) -> None:
        assert run("diff", ROOT, since="last tuesday", output_format="text") == 1
        assert "--since" in capsys.readouterr().err

    def test_refuses_a_missing_since(self, run: Runner, capsys) -> None:
        assert run("diff", ROOT, output_format="text") == 1
        assert "is required" in capsys.readouterr().err

    def test_refuses_an_unknown_format(self, run: Runner, capsys) -> None:
        assert run("diff", ROOT, since="2d", output_format="pdf") == 1
        assert "unknown --format" in capsys.readouterr().err


class TestDiffOverARealWindow:
    @pytest.fixture(autouse=True)
    def baseline(self, run: Runner, store_root: Path, notion: FakeNotion) -> None:
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY)
        notion.pages[ROOT] = (
            "NOTE-1 Shipping",
            [
                _heading("h1", "Scope"),
                _paragraph("p1", "The price is held for 5 hours after checkout."),
                _paragraph("p3", "Gift wrapping is out of scope."),
            ],
        )
        run("snapshot", ROOT)

    def test_reports_only_the_changed_blocks_with_counts(self, run: Runner, capsys) -> None:
        assert run("diff", ROOT, since=AFTER_TUESDAY, output_format="json") == 0

        payload = json.loads(capsys.readouterr().out)
        assert payload["counts"] == {"changed": 1, "added": 1, "removed": 1}
        [covered] = payload["pages_covered"]
        assert covered["changes"][0]["section"] == "Scope"

    def test_states_the_baseline_capture_as_the_real_cutoff(self, run: Runner, capsys) -> None:
        run("diff", ROOT, since=AFTER_TUESDAY, output_format="json")

        payload = json.loads(capsys.readouterr().out)
        assert payload["effective_since"] == TUESDAY.isoformat()
        assert payload["nearest_used"] is False

    def test_marks_changed_words_without_relying_on_colour_in_text(self, run: Runner, capsys) -> None:
        run("diff", ROOT, since=AFTER_TUESDAY, output_format="text")

        out = capsys.readouterr().out
        assert "[-2-]" in out
        assert "{+5+}" in out
        assert "changed 1  added 1  removed 1" in out

    def test_lists_the_page_it_covered(self, run: Runner, capsys) -> None:
        run("diff", ROOT, since=AFTER_TUESDAY, output_format="text")

        assert f"covered     {ROOT}" in capsys.readouterr().out


class TestDiffOfAnUnchangedPage:
    def test_reports_no_changes_at_all(self, run: Runner, store_root: Path, capsys) -> None:
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY)
        run("snapshot", ROOT)
        capsys.readouterr()

        assert run("diff", ROOT, since=AFTER_TUESDAY, output_format="json") == 0
        assert json.loads(capsys.readouterr().out)["counts"] == {"changed": 0, "added": 0, "removed": 0}

    def test_reports_no_changes_when_a_heading_only_gained_a_comment(
        self, run: Runner, store_root: Path, capsys
    ) -> None:
        run("snapshot", ROOT)
        commented = SnapshotStore(store_root).newest(ROOT)
        assert commented is not None
        _backdate(
            store_root,
            ROOT,
            TUESDAY,
            body=commented.body.replace("## Scope", '## <span discussion-urls="discussion://abc">Scope</span>'),
        )
        capsys.readouterr()

        assert run("diff", ROOT, since=AFTER_TUESDAY, output_format="json") == 0
        assert json.loads(capsys.readouterr().out)["counts"] == {"changed": 0, "added": 0, "removed": 0}


class TestNearest:
    @pytest.fixture(autouse=True)
    def only_capture_is_late(self, run: Runner, store_root: Path) -> None:
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY)

    def test_labels_the_cutoff_it_actually_used(self, run: Runner, capsys) -> None:
        capsys.readouterr()

        assert run("diff", ROOT, since="2026-01-01", nearest=True, output_format="json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["nearest_used"] is True
        assert payload["effective_since"] == TUESDAY.isoformat()

    def test_says_so_prominently_in_the_html(self, run: Runner, capsys) -> None:
        capsys.readouterr()

        run("diff", ROOT, since="2026-01-01", nearest=True)

        rendered = capsys.readouterr().out
        assert "the cutoff is not the one you asked for" in rendered
        assert TUESDAY.isoformat() in rendered

    def test_says_so_in_the_text_report(self, run: Runner, capsys) -> None:
        capsys.readouterr()

        run("diff", ROOT, since="2026-01-01", nearest=True, output_format="text")

        assert "NOTE  --nearest was used" in capsys.readouterr().out


class TestSubPageCoverage:
    @pytest.fixture
    def notion(self) -> FakeNotion:
        return FakeNotion(
            {
                ROOT: ("NOTE-1 Shipping", [_paragraph("p1", "Parent body."), _child_page(CHILD, "Size tables")]),
                CHILD: ("Size tables", [_paragraph("c1", "Child body.")]),
            }
        )

    def test_diff_covers_removed_and_unavailable_grandchildren_once_across_cycles(
        self, run: Runner, store_root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        grandchild = "deadc0de-0000-4000-8000-000000000001"
        missing = "deadc0de-0000-4000-8000-000000000002"
        store = SnapshotStore(store_root)
        for when in (TUESDAY, TUESDAY + timedelta(days=1)):
            before = when == TUESDAY
            for page_id, body, children in (
                (ROOT, "Root", (CHILD,)),
                (CHILD, "Child", (grandchild, missing, ROOT) if before else (missing, ROOT)),
                (grandchild, "Payment due Monday" if before else "Payment due Friday", (CHILD,)),
            ):
                store.record(
                    PendingCapture(
                        page_id=page_id,
                        title=page_id,
                        body=body,
                        url="",
                        source="api",
                        captured_at=when,
                        child_page_ids=children,
                    )
                )

        assert run("diff", ROOT, since=AFTER_TUESDAY, output_format="json") == 0
        report = json.loads(capsys.readouterr().out)
        assert [page["page_id"] for page in report["pages_covered"]] == [ROOT, CHILD, grandchild]
        assert [page["page_id"] for page in report["pages_not_covered"]] == [missing]
        assert report["counts"]["changed"] == 1

    def test_an_uncovered_parent_still_names_descendants_known_within_the_window(
        self, run: Runner, store_root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        grandchild = "deadc0de-0000-4000-8000-000000000001"
        future_child = "deadc0de-0000-4000-8000-000000000002"
        store = SnapshotStore(store_root)
        next_day = TUESDAY + timedelta(days=1)
        for page_id, when, title, child_ids in (
            (ROOT, TUESDAY, "Root", (CHILD,)),
            (CHILD, next_day, "Known in this window", (grandchild,)),
            (CHILD, next_day + timedelta(days=1), "Later title", (future_child,)),
            (grandchild, TUESDAY, "Grandchild", ()),
        ):
            store.record(
                PendingCapture(
                    page_id=page_id,
                    title=title,
                    body="Contents",
                    url="",
                    source="api",
                    captured_at=when,
                    child_page_ids=child_ids,
                )
            )

        assert run("diff", ROOT, since=AFTER_TUESDAY, until=next_day.isoformat(), output_format="json") == 0
        report = json.loads(capsys.readouterr().out)
        assert [page["page_id"] for page in report["pages_covered"]] == [ROOT, grandchild]
        assert [(page["page_id"], page["title"]) for page in report["pages_not_covered"]] == [
            (CHILD, "Known in this window")
        ]

    def test_names_a_sub_page_that_was_never_captured(self, run: Runner, store_root: Path, capsys) -> None:
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY)
        run("snapshot", ROOT)
        capsys.readouterr()

        assert run("diff", ROOT, since=AFTER_TUESDAY, output_format="json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert [page["page_id"] for page in payload["pages_covered"]] == [ROOT]
        assert [page["page_id"] for page in payload["pages_not_covered"]] == [CHILD]
        assert "no captures held" in payload["pages_not_covered"][0]["reason"]

    def test_names_a_sub_page_captured_too_late_to_have_a_baseline(
        self, run: Runner, store_root: Path, notion: FakeNotion, capsys
    ) -> None:
        run("snapshot", ROOT, recurse=True)
        _backdate(store_root, ROOT, TUESDAY)
        notion.pages[CHILD] = ("Size tables", [_paragraph("c1", "Child body, revised.")])
        run("snapshot", ROOT, recurse=True)
        capsys.readouterr()

        assert run("diff", ROOT, since=AFTER_TUESDAY, output_format="json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert [page["page_id"] for page in payload["pages_not_covered"]] == [CHILD]
        assert "predates" in payload["pages_not_covered"][0]["reason"]

    def test_covers_the_sub_page_once_it_has_a_baseline(
        self, run: Runner, store_root: Path, notion: FakeNotion, capsys
    ) -> None:
        run("snapshot", ROOT, recurse=True)
        _backdate(store_root, ROOT, TUESDAY)
        _backdate(store_root, CHILD, TUESDAY)
        notion.pages[CHILD] = ("Size tables", [_paragraph("c1", "Child body, revised.")])
        run("snapshot", ROOT, recurse=True)
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY, output_format="json")
        payload = json.loads(capsys.readouterr().out)
        assert [page["page_id"] for page in payload["pages_covered"]] == [ROOT, CHILD]
        assert payload["pages_not_covered"] == []
        assert payload["counts"]["changed"] == 1

    def test_lists_covered_and_uncovered_pages_in_the_text_report(self, run: Runner, store_root: Path, capsys) -> None:
        run("snapshot", ROOT, recurse=True)
        _backdate(store_root, ROOT, TUESDAY)
        run("snapshot", ROOT, recurse=True)
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY, output_format="text")
        out = capsys.readouterr().out
        assert f"covered     {ROOT}" in out
        assert f"NOT COVERED {CHILD}" in out

    def test_lists_covered_and_uncovered_pages_in_the_html_report(self, run: Runner, store_root: Path, capsys) -> None:
        run("snapshot", ROOT, recurse=True)
        _backdate(store_root, ROOT, TUESDAY)
        run("snapshot", ROOT, recurse=True)
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY)
        rendered = capsys.readouterr().out
        assert '<span class="tag yes">covered</span>' in rendered
        assert '<span class="tag no">not covered</span>' in rendered

    def test_names_a_sub_page_whose_recorded_id_would_escape_the_store(
        self, run: Runner, store_root: Path, notion: FakeNotion, capsys
    ) -> None:
        notion.pages[ROOT] = (
            "NOTE-1 Shipping",
            [_paragraph("p1", "Parent body."), _child_page(HOSTILE_CHILD, "Hostile")],
        )
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY)
        run("snapshot", ROOT)
        capsys.readouterr()

        assert run("diff", ROOT, since=AFTER_TUESDAY, output_format="json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert [page["page_id"] for page in payload["pages_covered"]] == [ROOT]
        [uncovered] = payload["pages_not_covered"]
        assert uncovered["page_id"] == HOSTILE_CHILD
        assert "refusing page id" in uncovered["reason"]


class TestTheHtmlReport:
    @pytest.fixture
    def rendered(self, run: Runner, store_root: Path, notion: FakeNotion, capsys) -> str:
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY)
        notion.pages[ROOT] = (
            "NOTE-1 Shipping",
            [_heading("h1", "Scope"), _paragraph("p1", "The price is held for 5 hours after checkout.")],
        )
        run("snapshot", ROOT)
        capsys.readouterr()
        run("diff", ROOT, since=AFTER_TUESDAY)
        return capsys.readouterr().out

    def test_makes_no_external_request(self, rendered: str) -> None:
        assert re.findall(r"<(?:script|link|img|iframe|object|embed)\b", rendered, re.IGNORECASE) == []
        # Matched as the CSS at-rule, not as a substring: a page whose own text
        # carries `@important` would otherwise fail this on its content.
        assert re.findall(r"@import\s+(?:url\(|['\"])", rendered, re.IGNORECASE) == []

    def test_carries_a_full_light_palette_on_bare_root(self, rendered: str) -> None:
        light = rendered.split(":root{", 1)[1].split("}", 1)[0]

        for token in ("--bg:", "--card:", "--fg:", "--border:", "--add-bg:", "--del-bg:", "--code-bg:"):
            assert token in light

    def test_redefines_only_tokens_for_dark(self, rendered: str) -> None:
        assert '@media (prefers-color-scheme: dark){\n  :root:not([data-theme="light"]){' in rendered
        assert ':root[data-theme="dark"]{' in rendered
        dark = rendered.split(':root[data-theme="dark"]{', 1)[1].split("}", 1)[0]
        assert all(line.strip().startswith("--") for line in dark.splitlines() if line.strip())

    def test_gives_the_body_an_explicit_token_background(self, rendered: str) -> None:
        assert "background:var(--bg)" in rendered.split("body{", 1)[1].split("}", 1)[0]

    def test_keeps_wide_content_inside_its_own_scroller(self, rendered: str) -> None:
        assert "overflow-x:hidden" in rendered.split("body{", 1)[1].split("}", 1)[0]
        assert "min-width:0;overflow-x:auto" in rendered.split(".col{", 1)[1].split("}", 1)[0]

    def test_shows_before_and_after_side_by_side(self, rendered: str) -> None:
        assert "grid-template-columns:1fr 1fr" in rendered
        assert "&minus; Before" in rendered
        assert "+ After" in rendered

    def test_never_signals_a_change_by_colour_alone(self, rendered: str) -> None:
        assert '<ins class="w">' in rendered
        assert '<del class="w">' in rendered
        assert "text-decoration:underline" in rendered
        assert "text-decoration:line-through" in rendered
        assert "~ changed" in rendered

    def test_states_the_window_it_measured(self, rendered: str) -> None:
        assert "Baseline capture (the real cutoff)" in rendered
        assert TUESDAY.isoformat() in rendered
        assert "exposes no page history" in rendered

    def test_labels_each_change_with_its_section(self, rendered: str) -> None:
        assert "<h3>Scope</h3>" in rendered

    def test_falls_back_to_the_page_id_when_the_page_carries_no_title(
        self, run: Runner, store_root: Path, notion: FakeNotion, capsys
    ) -> None:
        notion.pages[ROOT] = ("", [_paragraph("p1", "before")])
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY)
        notion.pages[ROOT] = ("", [_paragraph("p1", "after")])
        run("snapshot", ROOT)
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY)

        assert f"<h1>{ROOT} — changes</h1>" in capsys.readouterr().out


class TestCodeBlocksAndTableRows:
    @pytest.fixture
    def notion(self) -> FakeNotion:
        return FakeNotion(
            {
                ROOT: (
                    "NOTE-1 Shipping",
                    [
                        _heading("h1", "Scenarios"),
                        _code("k1", "Given a voucher\nWhen it expires\nThen it is refetched"),
                        _code("k2", "Given a pinned price"),
                        _table("t1"),
                    ],
                )
            },
            blocks={"t1": [_table_row("r1", ["Field", "Type"]), _table_row("r2", ["price", "decimal"])]},
        )

    @pytest.fixture(autouse=True)
    def baseline(self, run: Runner, store_root: Path, notion: FakeNotion) -> None:
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY)
        notion.pages[ROOT] = (
            "NOTE-1 Shipping",
            [
                _heading("h1", "Scenarios"),
                _code("k1", "Given a voucher\nWhen it lapses\nThen it is refetched"),
                _table("t1"),
            ],
        )
        notion.blocks["t1"] = [_table_row("r1", ["Field", "Type"]), _table_row("r2", ["price", "integer"])]
        run("snapshot", ROOT)

    def test_diffs_a_changed_code_block_line_by_line_in_text(self, run: Runner, capsys) -> None:
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY, output_format="text")

        out = capsys.readouterr().out
        assert "  - -When it expires" in out
        assert "  + +When it lapses" in out

    def test_marks_changed_code_lines_in_the_html(self, run: Runner, capsys) -> None:
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY)

        rendered = capsys.readouterr().out
        assert '<span class="del">- When it expires</span>' in rendered
        assert '<span class="add">+ When it lapses</span>' in rendered
        assert '<span class="">  Then it is refetched</span>' in rendered

    def test_marks_a_wholly_removed_code_block_on_every_line(self, run: Runner, capsys) -> None:
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY)

        rendered = capsys.readouterr().out
        assert '<span class="del">- Given a pinned price</span>' in rendered
        assert "not present in the baseline" in rendered or "removed" in rendered

    def test_renders_a_changed_table_row_in_a_monospace_body(self, run: Runner, capsys) -> None:
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY)

        rendered = capsys.readouterr().out
        assert 'class="body mono"' in rendered
        assert "decimal" in rendered
        assert "integer" in rendered

    def test_reports_the_removed_code_block_in_text(self, run: Runner, capsys) -> None:
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY, output_format="text")

        assert "Given a pinned price" in capsys.readouterr().out


class TestAnAbsentCredential:
    def test_names_the_setup_without_printing_any_secret(self, capsys) -> None:
        failure = NotionTokenMissingError("no Notion token resolved\n\nstore it: `pass insert notion/x`")

        with (
            patch("teatree.ops.management.commands.notion.build_notion_client", side_effect=failure),
            pytest.raises(SystemExit) as exit_info,
        ):
            call_command("notion", "snapshot", ROOT)

        assert exit_info.value.code == 3
        message = capsys.readouterr().err
        assert "no Notion token resolved" in message
        assert "pass insert notion/" in message

    def test_leaves_the_diff_of_stored_captures_working(self, run: Runner, store_root: Path, capsys) -> None:
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY)
        capsys.readouterr()

        with pytest.raises(SystemExit) as exit_info:
            call_command("notion", "diff", ROOT, since=AFTER_TUESDAY, output_format="json")

        assert exit_info.value.code == 0
        assert json.loads(capsys.readouterr().out)["counts"]["changed"] == 0


class TestImportingConnectorCaptures:
    @pytest.fixture
    def sessions(self, tmp_path: Path) -> Path:
        root = tmp_path / "projects"
        self._write(root, "session-a", 1, "2026-08-11T10:05:00.000Z", "## Scope\n\nheld for 2 hours")
        self._write(root, "session-b", 2, "2026-08-12T09:42:00.000Z", "## Scope\n\nheld for 5 hours")
        return root

    @staticmethod
    def _write(root: Path, session: str, index: int, stamp: str, body: str) -> None:
        directory = root / session / "tool-results"
        directory.mkdir(parents=True, exist_ok=True)
        payload = {
            "title": "NOTE-1 Shipping",
            "url": f"https://app.notion.com/p/{ROOT.replace('-', '')}",
            "text": (
                f'Here is the result of "view" for the Page with URL x as of {stamp}:\n'
                f"<page url='x'>\n<content>{body}</content>\n</page>"
            ),
        }
        (directory / f"mcp-claude_ai_Notion-notion-fetch-{index}.txt").write_text(json.dumps(payload))

    def test_seeds_the_history_from_files_already_on_disk(
        self, run: Runner, sessions: Path, store_root: Path, capsys
    ) -> None:
        assert run("import-captures", ROOT, source_dir=str(sessions), json_output=True) == 0

        assert json.loads(capsys.readouterr().out) == {
            "scanned": 2,
            "matched": 2,
            "recorded": 2,
            "bodies_written": 2,
        }
        observations = SnapshotStore(store_root).observations(ROOT)
        assert [observation.source for observation in observations] == ["mcp", "mcp"]

    def test_is_idempotent(self, run: Runner, sessions: Path, capsys) -> None:
        run("import-captures", ROOT, source_dir=str(sessions))
        capsys.readouterr()

        run("import-captures", ROOT, source_dir=str(sessions), json_output=True)
        assert json.loads(capsys.readouterr().out)["recorded"] == 0

    def test_makes_the_imported_window_diffable(self, run: Runner, sessions: Path, capsys) -> None:
        run("import-captures", ROOT, source_dir=str(sessions))
        capsys.readouterr()

        assert run("diff", ROOT, since="2026-08-11T12:00+00:00", output_format="json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["counts"] == {"changed": 1, "added": 0, "removed": 0}

    def test_ignores_a_file_that_is_not_a_page_fetch(self, run: Runner, sessions: Path, capsys) -> None:
        stray = sessions / "session-a" / "tool-results" / "mcp-claude_ai_Notion-notion-fetch-9.txt"
        stray.write_text("not json at all")

        run("import-captures", ROOT, source_dir=str(sessions), json_output=True)
        summary = json.loads(capsys.readouterr().out)
        assert summary["scanned"] == 3
        assert summary["matched"] == 2

    def test_reports_the_counts_in_prose_by_default(self, run: Runner, sessions: Path, capsys) -> None:
        run("import-captures", ROOT, source_dir=str(sessions))

        assert "recorded 2 new observation(s)" in capsys.readouterr().out


class TestUntil:
    def test_bounds_the_newer_side_of_the_window(self, run: Runner, store_root: Path, capsys) -> None:
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY, body="## Scope\n\noriginal")
        _backdate(store_root, ROOT, TUESDAY + timedelta(days=1), body="## Scope\n\nmiddle")
        _backdate(store_root, ROOT, TUESDAY + timedelta(days=2), body="## Scope\n\nlatest")
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY, until="2026-08-12T13:00+00:00", output_format="json")
        payload = json.loads(capsys.readouterr().out)
        assert payload["pages_covered"][0]["changes"][0]["after"] == "middle"
        assert payload["requested_until"] == "2026-08-12T13:00:00+00:00"

    def test_states_the_requested_end_in_the_html(self, run: Runner, store_root: Path, capsys) -> None:
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY, body="## Scope\n\noriginal")
        _backdate(store_root, ROOT, TUESDAY + timedelta(days=1), body="## Scope\n\nmiddle")
        capsys.readouterr()

        run("diff", ROOT, since=AFTER_TUESDAY, until="2026-08-12T13:00+00:00")

        assert "<dt>Requested until</dt>" in capsys.readouterr().out

    def test_refuses_a_window_ending_before_the_first_capture(self, run: Runner, store_root: Path, capsys) -> None:
        run("snapshot", ROOT)
        _backdate(store_root, ROOT, TUESDAY)
        capsys.readouterr()

        assert (
            run(
                "diff",
                ROOT,
                since="2026-08-10T00:00+00:00",
                until="2026-08-10T12:00+00:00",
                nearest=True,
                output_format="json",
            )
            == 20
        )
        assert "at or before" in capsys.readouterr().err
