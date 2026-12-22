"""The tick fold that turns per-PR sweep signals into ONE set-level claim.

Exercises the whole fold end to end — real :class:`ScanSignal` payloads in, a
fake ``main`` probe and a recording notifier as the only seams — so the signal
decoding, the per-repo grouping, the once-per-claim announcement and the
degrade-to-a-quiet-tick contract are all covered by the path the loop runs.
"""

import httpx
import pytest

from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loop.red_set_report import SetVerdict
from teatree.loop.red_set_surface import MainRead, _default_main_checks, record_red_set
from teatree.loop.scanners.base import ScanSignal

SLUG = "souliane/teatree"
_FORGE_DOWN = "forge down"
_SLACK_DOWN = "slack down"


class RecordingNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, *, text: str, idempotency_key: str) -> None:
        self.calls.append((text, idempotency_key))


def _skip_signal(pr_id: int, *failing: str, base_current: bool = True, overlay: str = "t3-teatree") -> ScanSignal:
    return ScanSignal(
        kind="pr_sweep.skip",
        summary=f"{SLUG}#{pr_id} skip (ci_red)",
        payload={
            "slug": SLUG,
            "pr_id": pr_id,
            "decision": "skip",
            "reason": "ci_red",
            "merged": False,
            "overlay": overlay,
            "url": f"https://gitlab.com/{SLUG}/-/merge_requests/{pr_id}",
            "failing_required": list(failing),
            "base_current": base_current,
        },
    )


def _green_main(*, slug: str, overlay: str) -> MainRead:
    return MainRead(frozenset())


def _unreadable_main(*, slug: str, overlay: str) -> MainRead:
    return MainRead(None)


def _main_red_on_shard_a(*, slug: str, overlay: str) -> MainRead:
    return MainRead(frozenset({"shard-a"}))


class TestFold:
    def test_a_main_red_board_is_announced_once(self) -> None:
        notifier = RecordingNotifier()

        reports = record_red_set(
            [_skip_signal(4101, "shard-a"), _skip_signal(4102, "shard-a")],
            main_checks=_main_red_on_shard_a,
            notify=notifier,
        )

        assert [report.verdict for report in reports] == [SetVerdict.MAIN_RED]
        assert len(notifier.calls) == 1
        text, key = notifier.calls[0]
        assert "main-red" in text
        assert key == f"pr_sweep_red_set:{reports[0].signature()}"

    def test_a_lone_pr_inheriting_mains_red_is_not_announced(self) -> None:
        # A single PR inheriting main's red is already visible per-PR; only a SET
        # claim earns the DM.
        notifier = RecordingNotifier()

        reports = record_red_set([_skip_signal(4101, "shard-a")], main_checks=_main_red_on_shard_a, notify=notifier)

        assert [report.verdict for report in reports] == [SetVerdict.MAIN_RED]
        assert notifier.calls == []

    def test_replaying_one_pr_cannot_announce_a_multi_pr_failure(self) -> None:
        notifier = RecordingNotifier()
        same = _skip_signal(4101, "shard-a")
        (report,) = record_red_set([same, same], main_checks=_main_red_on_shard_a, notify=notifier)
        assert [row.ref for row in report.records] == [f"{SLUG}#4101"]
        assert notifier.calls == []

    def test_one_matching_check_and_an_unrelated_pr_do_not_trigger_a_set_announcement(self) -> None:
        notifier = RecordingNotifier()
        signals = [_skip_signal(4101, "shard-a"), _skip_signal(4102, "shard-b")]
        (report,) = record_red_set(signals, main_checks=_main_red_on_shard_a, notify=notifier)
        assert report.verdict is SetVerdict.MAIN_RED
        assert notifier.calls == []
        assert "every PR here inherits" not in report.render()

    def test_the_same_stalled_set_keys_the_same_announcement_every_tick(self) -> None:
        # The ledger no-ops a key it has already delivered, so an unchanged set is
        # announced ONCE however long it stays stalled.
        notifier = RecordingNotifier()
        signals = [_skip_signal(4101, "shard-a"), _skip_signal(4102, "shard-a")]

        record_red_set(signals, main_checks=_main_red_on_shard_a, notify=notifier)
        record_red_set(signals, main_checks=_main_red_on_shard_a, notify=notifier)

        assert len({key for _text, key in notifier.calls}) == 1

    def test_an_ordinary_disjoint_red_board_is_logged_not_announced(self) -> None:
        # Two PRs failing different checks on a green main is the ordinary board.
        # This surface sees no dependency evidence, so it says nothing.
        notifier = RecordingNotifier()

        reports = record_red_set(
            [_skip_signal(4101, "shard-a"), _skip_signal(4102, "shard-b")],
            main_checks=_green_main,
            notify=notifier,
        )

        assert [report.verdict for report in reports] == [SetVerdict.DISJOINT_REDS]
        assert notifier.calls == []

    def test_a_shared_cause_board_is_logged_not_announced(self) -> None:
        notifier = RecordingNotifier()

        reports = record_red_set(
            [_skip_signal(4101, "shard-a"), _skip_signal(4102, "shard-a")],
            main_checks=_green_main,
            notify=notifier,
        )

        assert [report.verdict for report in reports] == [SetVerdict.SHARED_CAUSE]
        assert notifier.calls == []

    def test_an_unreadable_main_never_claims_a_cycle(self) -> None:
        notifier = RecordingNotifier()

        reports = record_red_set(
            [_skip_signal(4101, "shard-a"), _skip_signal(4102, "shard-b")],
            main_checks=_unreadable_main,
            notify=notifier,
        )

        assert [report.verdict for report in reports] == [SetVerdict.MAIN_INDETERMINATE]
        assert notifier.calls == []

    def test_each_repo_gets_its_own_set(self) -> None:
        other = ScanSignal(
            kind="pr_sweep.skip",
            summary="souliane/other#7 skip (ci_red)",
            payload={
                "slug": "souliane/other",
                "pr_id": 7,
                "overlay": "t3-teatree",
                "url": "",
                "failing_required": ["shard-z"],
                "base_current": True,
            },
        )
        notifier = RecordingNotifier()

        reports = record_red_set(
            [_skip_signal(4101, "shard-a"), _skip_signal(4102, "shard-b"), other],
            main_checks=_green_main,
            notify=notifier,
        )

        assert {report.slug for report in reports} == {SLUG, "souliane/other"}
        assert {report.verdict for report in reports} == {SetVerdict.DISJOINT_REDS, SetVerdict.INDEPENDENT}

    def test_the_same_repo_under_two_overlays_stays_two_sets(self) -> None:
        notifier = RecordingNotifier()

        reports = record_red_set(
            [_skip_signal(4101, "shard-a"), _skip_signal(4102, "shard-b", overlay="other-overlay")],
            main_checks=_green_main,
            notify=notifier,
        )

        assert [report.verdict for report in reports] == [SetVerdict.INDEPENDENT, SetVerdict.INDEPENDENT]
        assert notifier.calls == []


class TestQuietPaths:
    def test_a_tick_with_no_sweep_signals_probes_nothing(self) -> None:
        probed: list[str] = []

        def probe(*, slug: str, overlay: str) -> MainRead:
            probed.append(slug)
            return MainRead(frozenset())

        assert record_red_set([ScanSignal(kind="my_pr.failed", summary="x")], main_checks=probe) == []
        assert probed == []

    def test_a_green_pr_is_not_part_of_the_red_set(self) -> None:
        assert record_red_set([_skip_signal(4101)], main_checks=_green_main) == []

    def test_a_malformed_payload_is_dropped_not_raised(self) -> None:
        malformed = ScanSignal(kind="pr_sweep.skip", summary="x", payload={"slug": SLUG, "pr_id": "not-an-int"})

        assert record_red_set([malformed], main_checks=_green_main) == []

    def test_a_raising_probe_is_indeterminate_never_a_green_main(self) -> None:
        # A probe that blows up is the same condition as one that cannot tell —
        # degrading to "main is green" would claim a cycle for an inherited red.
        notifier = RecordingNotifier()

        def boom(*, slug: str, overlay: str) -> MainRead:
            raise RuntimeError(_FORGE_DOWN)

        reports = record_red_set(
            [_skip_signal(4101, "shard-a"), _skip_signal(4102, "shard-b")],
            main_checks=boom,
            notify=notifier,
        )

        assert [report.verdict for report in reports] == [SetVerdict.MAIN_INDETERMINATE]
        assert notifier.calls == []

    def test_a_failing_notifier_never_aborts_the_tick(self) -> None:
        def boom(*, text: str, idempotency_key: str) -> None:
            raise RuntimeError(_SLACK_DOWN)

        reports = record_red_set(
            [_skip_signal(4101, "shard-a"), _skip_signal(4102, "shard-a")],
            main_checks=_main_red_on_shard_a,
            notify=boom,
        )

        assert [report.verdict for report in reports] == [SetVerdict.MAIN_RED]


class TestMainProbe:
    """The one live read the report makes — the latest pipeline on ``main``.

    Only the GitLab client is faked; the endpoint the probe builds and the status
    classification run for real.
    """

    ENDPOINT = "projects/souliane%2Fteatree/pipelines?ref=main&per_page=1&source=push"

    @staticmethod
    def _probe(
        monkeypatch: pytest.MonkeyPatch, *, latest: object = None, error: Exception | None = None
    ) -> tuple[MainRead, list[str]]:
        endpoints: list[str] = []

        class Api:
            def get_json(self, endpoint: str) -> object:
                endpoints.append(endpoint)
                if error is not None:
                    raise error
                return latest

        monkeypatch.setattr("teatree.loop.red_set_surface.gitlab_api_for", lambda _resolution: Api())
        monkeypatch.setattr(
            "teatree.forge_credentials.resolve_named_overlay_token",
            lambda overlay, *, credential: ForgeTokenResolution(
                credential, overlay, ForgeTokenState.TOKEN, token="test-token"
            ),
        )
        return _default_main_checks(slug=SLUG, overlay="t3-teatree"), endpoints

    @pytest.mark.parametrize(
        ("status", "expected"),
        [("failed", frozenset({"pipeline"})), ("success", frozenset())],
    )
    def test_a_finished_pipeline_is_read_as_its_verdict(
        self, monkeypatch: pytest.MonkeyPatch, status: str, expected: frozenset[str]
    ) -> None:
        checks, endpoints = self._probe(
            monkeypatch, latest=[{"id": 9, "ref": "main", "source": "push", "status": status, "sha": "c0ffee"}]
        )

        assert checks == MainRead(expected, "c0ffee")
        assert endpoints == [self.ENDPOINT]

    @pytest.mark.parametrize("source", ["schedule", "web", None])
    def test_a_scheduled_or_hand_started_lane_is_not_main_s_verdict(
        self, monkeypatch: pytest.MonkeyPatch, source: str | None
    ) -> None:
        latest = [{"id": 9, "ref": "main", "source": source, "status": "failed", "sha": "c0ffee"}]

        assert self._probe(monkeypatch, latest=latest)[0].failing is None

    @pytest.mark.parametrize("status", ["running", "canceled", None])
    def test_a_pipeline_that_is_not_finished_green_or_red_is_indeterminate(
        self, monkeypatch: pytest.MonkeyPatch, status: str | None
    ) -> None:
        assert (
            self._probe(monkeypatch, latest=[{"id": 9, "ref": "main", "source": "push", "status": status}])[0].failing
            is None
        )

    @pytest.mark.parametrize("latest", [[], {"status": "success"}, ["failed"]])
    def test_a_body_that_is_not_one_pipeline_is_indeterminate_not_green(
        self, monkeypatch: pytest.MonkeyPatch, latest: object
    ) -> None:
        assert self._probe(monkeypatch, latest=latest)[0].failing is None

    @pytest.mark.parametrize("error", [httpx.ConnectError("forge down"), ValueError("not json")])
    def test_a_read_failure_is_indeterminate_not_green(self, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
        assert self._probe(monkeypatch, error=error)[0].failing is None

    def test_an_unrouted_credential_never_reads_main(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clients: list[object] = []
        monkeypatch.setattr("teatree.loop.red_set_surface.gitlab_api_for", clients.append)
        monkeypatch.setattr(
            "teatree.forge_credentials.resolve_named_overlay_token",
            lambda overlay, *, credential: ForgeTokenResolution(credential, overlay, ForgeTokenState.UNSET),
        )

        assert _default_main_checks(slug=SLUG, overlay="t3-teatree") == MainRead(None)
        assert clients == []
