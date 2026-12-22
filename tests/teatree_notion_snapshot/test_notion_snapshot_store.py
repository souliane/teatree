"""The capture history: what a repeat capture records, and how a baseline resolves.

The store is the only thing standing between "what changed since Tuesday?" and
an unanswerable question, so the two properties pinned hardest here are that a
re-read of an unchanged page does not invent a change point, and that a window
with no capture before its cutoff is a refusal rather than a nearest match.
"""

import errno
import json
import multiprocessing
import resource
import signal
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from teatree.notion_snapshot.store import (
    CaptureSource,
    NoSnapshotsError,
    PendingCapture,
    RecordOutcome,
    SnapshotStore,
    SnapshotStoreError,
    content_hash,
    default_store_root,
)

PAGE = "2222cafe-2222-8222-8afe-2222cafe2222"
NEVER_CAPTURED = "9f1e2d3c-0000-4000-8000-000000000000"
MONDAY = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)

type Recorder = Callable[..., RecordOutcome]

HOSTILE_PAGE_IDS = {
    "parent traversal": "../escaped",
    "absolute path": "{tmp}/absolute",
    "traversal around an embedded uuid": f"{PAGE}/../../escaped",
    "traversal into a uuid directory": f"../{PAGE}",
    "empty": "",
    "uppercase uuid": PAGE.upper(),
    "undashed uuid": PAGE.replace("-", ""),
    "uuid with a trailing newline": f"{PAGE}\n",
    "free text": "never-captured",
}


@pytest.fixture
def scene(tmp_path: Path) -> Path:
    """The store's parent: every path a hostile page id or digest can reach, and nothing the test harness made."""
    root = tmp_path / "scene"
    root.mkdir()
    return root


@pytest.fixture
def store(scene: Path) -> SnapshotStore:
    return SnapshotStore(scene / "snapshots")


@pytest.fixture
def record(store: SnapshotStore) -> Recorder:
    def _record(
        body: str, at: datetime, *, source: CaptureSource = "api", children: tuple[str, ...] = ()
    ) -> RecordOutcome:
        return store.record(
            PendingCapture(
                page_id=PAGE,
                body=body,
                title="NOTE-1 Shipping",
                url=f"https://app.notion.com/p/{PAGE}",
                source=source,
                captured_at=at,
                child_page_ids=children,
            )
        )

    return _record


class TestRecapturingAnUnchangedPage:
    def test_writes_no_second_copy_of_the_body(self, store: SnapshotStore, record: Recorder) -> None:
        record("same text", MONDAY)
        second = record("same text", MONDAY + timedelta(hours=2))

        assert second.body_was_new is False
        bodies = list((store.root / PAGE / "bodies").iterdir())
        assert [path.name for path in bodies] == [f"{content_hash('same text')}.md"]

    def test_still_records_that_the_page_was_read_again(self, store: SnapshotStore, record: Recorder) -> None:
        record("same text", MONDAY)
        record("same text", MONDAY + timedelta(hours=2))

        assert [observation.captured_at for observation in store.observations(PAGE)] == [
            MONDAY,
            MONDAY + timedelta(hours=2),
        ]

    def test_leaves_the_change_point_on_the_real_edit(self, store: SnapshotStore, record: Recorder) -> None:
        record("first", MONDAY)
        record("first", MONDAY + timedelta(hours=1))
        record("second", MONDAY + timedelta(hours=2))
        record("second", MONDAY + timedelta(hours=3))

        assert [point.captured_at for point in store.change_points(PAGE)] == [
            MONDAY,
            MONDAY + timedelta(hours=2),
        ]

    def test_dates_the_content_from_the_edit_not_the_latest_read(self, store: SnapshotStore, record: Recorder) -> None:
        record("first", MONDAY)
        record("second", MONDAY + timedelta(hours=2))
        record("second", MONDAY + timedelta(hours=5))

        newest = store.newest(PAGE)
        assert newest is not None
        assert newest.captured_at == MONDAY + timedelta(hours=5)
        assert newest.unchanged_since == MONDAY + timedelta(hours=2)


def _capture_with_limited_disk_write(root: Path, capture: PendingCapture) -> None:
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (128, hard))
    try:
        SnapshotStore(root).record(capture)
    except OSError as exc:
        if exc.errno == errno.EFBIG:
            return
        raise
    raise AssertionError("The snapshot write unexpectedly fit the file size limit")


class TestCapturePublication:
    @pytest.mark.parametrize("body", ["short new text", "long body" * 100], ids=["index", "body"])
    def test_retry_after_a_failed_write_recovers_the_complete_history_and_body(
        self, store: SnapshotStore, record: Recorder, body: str
    ) -> None:
        record("Original", MONDAY)
        capture = PendingCapture(
            page_id=PAGE, body=body, title="Next", url="", source="api", captured_at=MONDAY + timedelta(days=1)
        )
        writer = multiprocessing.get_context("spawn").Process(
            target=_capture_with_limited_disk_write, args=(store.root, capture)
        )
        writer.start()
        writer.join(timeout=30)
        assert writer.exitcode == 0
        assert [observation.captured_at for observation in store.observations(PAGE)] == [MONDAY]
        store.record(capture)
        assert store.require_newest(PAGE).body == body
        assert [observation.captured_at for observation in store.observations(PAGE)] == [MONDAY, capture.captured_at]

    def test_recapturing_repairs_an_incomplete_body_from_an_older_write(
        self, store: SnapshotStore, record: Recorder
    ) -> None:
        original = "First line\r\nSecond line"
        outcome = record(original, MONDAY)
        (body_path,) = (store.root / PAGE / "bodies").glob("*.md")
        body_path.write_bytes(b"First")
        with pytest.raises(SnapshotStoreError, match="digest"):
            store.body(PAGE, outcome.observation.content_sha256)

        record(original, MONDAY)
        assert store.require_newest(PAGE).body == original
        assert len(store.observations(PAGE)) == 1

    def test_simultaneous_captures_preserve_all_observations_and_publish_one_body(
        self, store: SnapshotStore, record: Recorder
    ) -> None:
        count = 8
        ready = Barrier(count, timeout=30)

        def capture(offset: int) -> RecordOutcome:
            ready.wait()
            return record("Shared page text", MONDAY + timedelta(seconds=offset))

        with ThreadPoolExecutor(max_workers=count) as pool:
            outcomes = list(pool.map(capture, range(count)))

        assert sum(outcome.body_was_new for outcome in outcomes) == 1
        assert [item.captured_at for item in store.observations(PAGE)] == [
            MONDAY + timedelta(seconds=i) for i in range(count)
        ]

    def test_retrying_an_observation_keeps_its_original_source_and_distinct_reads(
        self, store: SnapshotStore, record: Recorder
    ) -> None:
        record("Same text", MONDAY)
        record("Same text", MONDAY)
        record("Same text", MONDAY, source="mcp")
        record("Same text", MONDAY + timedelta(seconds=1))
        assert [(item.captured_at, item.source) for item in store.observations(PAGE)] == [
            (MONDAY, "api"),
            (MONDAY, "mcp"),
            (MONDAY + timedelta(seconds=1), "api"),
        ]


class TestResolvingTheBaseline:
    def test_picks_the_newest_capture_at_or_before_the_cutoff(self, store: SnapshotStore, record: Recorder) -> None:
        record("monday", MONDAY)
        record("tuesday", MONDAY + timedelta(days=1))
        record("wednesday", MONDAY + timedelta(days=2))

        baseline = store.newest_at_or_before(PAGE, MONDAY + timedelta(days=1, hours=6))
        assert baseline is not None
        assert baseline.body == "tuesday"

    def test_has_no_baseline_when_every_capture_is_newer_than_the_cutoff(
        self, store: SnapshotStore, record: Recorder
    ) -> None:
        record("only capture", MONDAY)

        assert store.newest_at_or_before(PAGE, MONDAY - timedelta(days=1)) is None

    def test_confirms_the_body_up_to_the_last_read_that_agreed(self, store: SnapshotStore, record: Recorder) -> None:
        record("stable", MONDAY)
        record("stable", MONDAY + timedelta(hours=4))
        record("edited", MONDAY + timedelta(hours=6))

        baseline = store.newest_at_or_before(PAGE, MONDAY + timedelta(hours=1))
        assert baseline is not None
        assert baseline.confirmed_at == MONDAY + timedelta(hours=4)


class TestAnUncapturedPage:
    def test_has_no_observations(self, store: SnapshotStore) -> None:
        assert store.observations(NEVER_CAPTURED) == []
        assert store.oldest(NEVER_CAPTURED) is None
        assert store.newest(NEVER_CAPTURED) is None
        assert store.pages() == []

    def test_refuses_a_caller_that_has_no_fallback(self, store: SnapshotStore) -> None:
        with pytest.raises(NoSnapshotsError) as failure:
            store.require_oldest(NEVER_CAPTURED)

        assert failure.value.exit_code == 21


class TestObservationsSurviveARestart:
    def test_a_fresh_store_reads_back_what_the_previous_one_wrote(self, store: SnapshotStore, record: Recorder) -> None:
        record("body", MONDAY, children=("child-a", "child-b"))

        reopened = SnapshotStore(store.root)
        [observation] = reopened.observations(PAGE)
        assert observation.child_page_ids == ("child-a", "child-b")
        assert observation.source == "api"
        assert observation.char_count == len("body")
        assert reopened.pages() == [PAGE]


class TestTheDefaultStoreRoot:
    def test_honours_an_explicit_data_dir(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "explicit"))

        assert default_store_root() == tmp_path / "explicit" / "notion-snapshots"

    def test_falls_back_to_the_xdg_data_dir(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("T3_DATA_DIR", raising=False)
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

        assert default_store_root() == tmp_path / "xdg" / "teatree" / "notion-snapshots"

    def test_falls_back_to_the_home_share_dir(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("T3_DATA_DIR", raising=False)
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "home"))

        assert default_store_root() == tmp_path / "home" / ".local" / "share" / "teatree" / "notion-snapshots"


class TestRefusingAPageIdThatIsNotACanonicalUuid:
    @pytest.mark.parametrize("page_id", list(HOSTILE_PAGE_IDS.values()), ids=list(HOSTILE_PAGE_IDS))
    def test_a_capture_under_it_writes_nothing_anywhere(self, page_id: str, store: SnapshotStore, scene: Path) -> None:
        with pytest.raises(SnapshotStoreError, match="refusing page id"):
            store.record(
                PendingCapture(
                    page_id=page_id.format(tmp=scene),
                    body="planted",
                    title="",
                    url="",
                    source="api",
                    captured_at=MONDAY,
                )
            )

        assert list(scene.rglob("*")) == []

    @pytest.mark.parametrize("page_id", ["../escaped", "{tmp}/absolute"], ids=["parent traversal", "absolute path"])
    def test_a_read_of_it_never_reaches_a_file_outside_the_root(
        self, page_id: str, store: SnapshotStore, scene: Path
    ) -> None:
        for outside in (scene / "escaped", scene / "absolute"):
            outside.mkdir()
            (outside / "index.json").write_text(json.dumps({"page_id": "x", "observations": []}), encoding="utf-8")

        with pytest.raises(SnapshotStoreError, match="refusing page id"):
            store.observations(page_id.format(tmp=scene))


class TestListingThePagesHeld:
    def test_skips_a_directory_whose_name_is_not_a_canonical_page_id(
        self, store: SnapshotStore, record: Recorder
    ) -> None:
        record("body", MONDAY)
        stray = store.root / "not-a-page-id"
        stray.mkdir()
        (stray / "index.json").write_text(json.dumps({"page_id": "x", "observations": []}), encoding="utf-8")

        assert store.pages() == [PAGE]


class TestRefusingATamperedIndexDigest:
    def test_a_body_read_never_follows_a_digest_out_of_the_bodies_directory(
        self, store: SnapshotStore, record: Recorder, scene: Path
    ) -> None:
        record("genuine body", MONDAY)
        (scene / "outside.md").write_text("not a captured body", encoding="utf-8")
        index = store.root / PAGE / "index.json"
        payload = json.loads(index.read_text(encoding="utf-8"))
        payload["observations"][0]["content_sha256"] = "../../../outside"
        index.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(SnapshotStoreError, match="refusing content digest"):
            store.newest(PAGE)

    def test_a_digest_that_is_not_lowercase_hex_is_refused_even_when_a_file_by_that_name_exists(
        self, store: SnapshotStore, record: Recorder
    ) -> None:
        record("genuine body", MONDAY)
        upper = content_hash("genuine body").upper()
        (store.root / PAGE / "bodies" / f"{upper}.md").write_text("shadow", encoding="utf-8")

        with pytest.raises(SnapshotStoreError, match="refusing content digest"):
            store.body(PAGE, upper)
