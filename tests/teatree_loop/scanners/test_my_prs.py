"""F5.1 — MyPrsScanner fails LOUD when a PR carries no pipeline field.

GitHub's ``search/issues`` list carries no CI status, so a bare search hit drove
the my_pr.failed auto-debug lane with an empty status — the lane was structurally
inert on this deployment's forge. The backend now enriches each hit; the scanner
warns (throttled) about any PR that still arrives WITHOUT a pipeline field rather
than silently classifying it as a benign open PR.
"""

import logging
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.backends.gitlab import GitLabCodeHost
from teatree.core.merge import CodeHostQuery
from teatree.loop.dispatch import dispatch
from teatree.loop.scanners.my_prs import MyPrsScanner
from teatree.loop.scanners.my_prs_ci import BoundedCiEnricher, reset_ci_memo
from teatree.utils.pr_ref import PrRef
from teatree.utils.throttled_log import reset_throttle
from tests._control_store import ControlStore
from tests._overlay_hooks import stub_overlay
from tests._owner_aliases import register_owner_aliases
from tests.teatree_backends._gitlab_wire import GitLabWire
from tests.teatree_loop.test_scanners import FakeCodeHost

_OVERLAYS = "teatree.core.overlay_loader.get_all_overlays"


def _pr_without_pipeline(*, iid: int = 1) -> dict[str, object]:
    return {"iid": iid, "title": "Bare hit", "web_url": f"https://github.com/o/r/pull/{iid}"}


def _pr_with_rollup(*, iid: int = 2, state: str = "success") -> dict[str, object]:
    return {
        "iid": iid,
        "title": "Enriched",
        "web_url": f"https://github.com/o/r/pull/{iid}",
        "status_check_rollup": {"state": state},
    }


def test_warns_once_when_a_pr_has_no_pipeline_field(caplog) -> None:
    reset_throttle()
    host = FakeCodeHost(user="alice", my_prs=[_pr_without_pipeline()])
    with caplog.at_level(logging.WARNING, logger="teatree.loop.scanners.my_prs"):
        signals = MyPrsScanner(host=host).scan()
    # The bare hit still renders as an open PR (no red-lane data to fail on)...
    assert [s.kind for s in signals] == ["my_pr.open"]
    # ...but the gap is surfaced, not silent.
    assert any("no pipeline field" in r.message for r in caplog.records)


def test_no_warning_when_every_pr_is_enriched(caplog) -> None:
    reset_throttle()
    host = FakeCodeHost(user="alice", my_prs=[_pr_with_rollup(state="success")])
    with caplog.at_level(logging.WARNING, logger="teatree.loop.scanners.my_prs"):
        MyPrsScanner(host=host).scan()
    assert not any("no pipeline field" in r.message for r in caplog.records)


def test_enriched_failure_rollup_still_fires_the_failed_lane() -> None:
    reset_throttle()
    host = FakeCodeHost(user="alice", my_prs=[_pr_with_rollup(state="failure")])
    signals = MyPrsScanner(host=host).scan()
    assert [s.kind for s in signals] == ["my_pr.failed"]


class TestTheOwnersGitlabFindings(TestCase):
    def test_use_the_latest_note_on_open_threads_a_colleagues_bot_included(self) -> None:
        register_owner_aliases("alice")
        host = MagicMock(forge="gitlab")
        host.current_user.return_value = "alice"
        host.get_repo.return_value = {"id": 42}
        host.list_my_prs.return_value = [
            {
                "iid": 9,
                "title": "Review me",
                "web_url": "https://gitlab.example/org/repo/-/merge_requests/9",
                "sha": "a" * 40,
                "head_pipeline": {"status": "success"},
                "user_notes_count": 4,
                "author": {"username": "alice"},
            }
        ]
        host.list_pr_discussions.return_value = [
            {"notes": [{"id": 11, "resolvable": True, "resolved": False, "author": {"username": "project_2_bot_abc"}}]},
            {
                "notes": [
                    {"id": 20, "resolvable": True, "resolved": False, "author": {"username": "review-helper[bot]"}},
                    {"id": 42, "resolvable": True, "resolved": False, "author": {"username": "bob"}},
                ]
            },
            {"notes": [{"id": 99, "resolvable": True, "resolved": True, "author": {"username": "carol"}}]},
        ]

        (signal,) = MyPrsScanner(host=host).scan()

        assert signal.kind == "my_pr.findings_to_fix"
        assert signal.payload["draft_count"] == 2
        assert signal.payload["activity_key"] == 42
        host.list_pr_discussions.assert_called_once_with(repo="org/repo", pr_iid=9)


def test_gitlab_latest_factory_and_gate_marker_notes_do_not_trigger_findings(control_store: ControlStore) -> None:
    control_store.set_setting("derived_forge_identities", {"gitlab.example": ["factory-bot"]})
    host = MagicMock(forge="gitlab")
    host.current_user.return_value = "alice"
    host.get_repo.return_value = {"id": 42}
    host.list_my_prs.return_value = [
        {
            "iid": 9,
            "title": "Review me",
            "web_url": "https://gitlab.example/org/repo/-/merge_requests/9",
            "head_pipeline": {"status": "success"},
            "user_notes_count": 3,
            "author": {"username": "alice"},
        }
    ]
    host.list_pr_discussions.return_value = [
        {
            "notes": [
                {"id": 10, "resolvable": True, "resolved": False, "author": {"username": "bob"}},
                {"id": 12, "resolvable": True, "resolved": False, "author": {"username": "Factory-Bot"}},
            ]
        },
        {
            "notes": [
                {
                    "id": 13,
                    "resolvable": True,
                    "resolved": False,
                    "author": {"username": "bob"},
                    "body": "[gate:merge] waiting",
                }
            ]
        },
    ]

    assert [signal.kind for signal in MyPrsScanner(host=host).scan()] == ["my_pr.open"]


def test_unreadable_gitlab_discussions_do_not_trigger_note_run(caplog) -> None:
    url = "https://gitlab.example/org/repo/-/merge_requests/9"
    host = MagicMock(forge="gitlab")
    host.current_user.return_value = "alice"
    host.get_repo.return_value = {"id": 42}
    host.list_my_prs.return_value = [
        {
            "iid": 9,
            "title": "Review me",
            "web_url": url,
            "head_pipeline": {"status": "success"},
            "user_notes_count": 1,
            "author": {"username": "alice"},
        }
    ]
    host.list_pr_discussions.side_effect = Exception("unavailable")

    assert [signal.kind for signal in MyPrsScanner(host=host).scan()] == ["my_pr.open"]
    assert any(url in record.message for record in caplog.records)


def test_gitlab_zero_notes_do_not_fetch_discussions() -> None:
    host = MagicMock(forge="gitlab")
    host.current_user.return_value = "alice"
    host.list_my_prs.return_value = [
        {
            "iid": 9,
            "title": "No notes",
            "web_url": "https://gitlab.example/org/repo/-/merge_requests/9",
            "head_pipeline": {"status": "success"},
            "user_notes_count": 0,
            "author": {"username": "alice"},
        }
    ]

    assert [signal.kind for signal in MyPrsScanner(host=host).scan()] == ["my_pr.open"]
    host.get_repo.assert_not_called()
    host.list_pr_discussions.assert_not_called()


class TestCiEnrichmentReachesTheRedLane:
    """A payload with no pipeline field is the GitLab cross-project MR-list shape.

    Left alone it reads as in-progress, so ``my_pr.failed`` cannot fire for it
    however red the MR is. These pin that the enricher closes that hole — and that
    it stays bounded to the PRs this overlay actually claims.
    """

    @staticmethod
    def _mr(*, iid: int = 3) -> dict[str, object]:
        return {
            "iid": iid,
            "title": "Cross-project MR",
            "web_url": f"https://gitlab.example.com/group/repo/-/merge_requests/{iid}",
            "sha": f"{iid:040d}",
        }

    def test_a_red_mr_with_no_pipeline_field_now_fires_the_failed_lane(self) -> None:
        reset_ci_memo()
        reset_throttle()
        host = FakeCodeHost(user="alice", my_prs=[self._mr()])

        signals = MyPrsScanner(host=host, ci_enricher=BoundedCiEnricher(resolve=lambda _url: "failed")).scan()

        assert [s.kind for s in signals] == ["my_pr.failed"]

    def test_an_enriched_green_mr_renders_as_open(self) -> None:
        reset_ci_memo()
        reset_throttle()
        host = FakeCodeHost(user="alice", my_prs=[self._mr()])

        signals = MyPrsScanner(host=host, ci_enricher=BoundedCiEnricher(resolve=lambda _url: "green")).scan()

        assert [s.kind for s in signals] == ["my_pr.open"]

    def test_an_enriched_mr_no_longer_counts_as_structurally_inert(self, caplog) -> None:
        reset_ci_memo()
        reset_throttle()
        host = FakeCodeHost(user="alice", my_prs=[self._mr()])

        with caplog.at_level(logging.WARNING, logger="teatree.loop.scanners.my_prs"):
            MyPrsScanner(host=host, ci_enricher=BoundedCiEnricher(resolve=lambda _url: "green")).scan()

        assert not any("no pipeline field" in r.message for r in caplog.records)

    def test_an_mr_the_enricher_could_not_read_is_still_reported_as_inert(self, caplog) -> None:
        reset_ci_memo()
        reset_throttle()
        host = FakeCodeHost(user="alice", my_prs=[self._mr()])

        with caplog.at_level(logging.WARNING, logger="teatree.loop.scanners.my_prs"):
            signals = MyPrsScanner(host=host, ci_enricher=BoundedCiEnricher(resolve=lambda _url: "")).scan()

        assert [s.kind for s in signals] == ["my_pr.open"]
        assert any("no pipeline field" in r.message for r in caplog.records)

    def test_a_payload_that_already_carries_ci_is_never_re_read(self) -> None:
        reset_ci_memo()
        reset_throttle()
        reads: list[str] = []

        def _resolve(url: str) -> str:
            reads.append(url)
            return "failed"

        host = FakeCodeHost(user="alice", my_prs=[_pr_with_rollup(state="success")])
        MyPrsScanner(host=host, ci_enricher=BoundedCiEnricher(resolve=_resolve)).scan()

        assert reads == []

    def test_it_sizes_the_budget_from_the_in_scope_prs_the_payload_left_unread(self) -> None:
        reset_ci_memo()
        reset_throttle()
        in_scope = [self._mr(iid=iid) for iid in range(1, 9)]
        claimed_by_another_overlay = [
            {**self._mr(iid=iid), "web_url": f"https://gitlab.example.com/other/repo/-/merge_requests/{iid}"}
            for iid in range(20, 23)
        ]
        already_carrying_ci = [{**self._mr(iid=iid), "head_pipeline": {"status": "success"}} for iid in (30, 31)]
        enricher = BoundedCiEnricher(resolve=lambda _url: "green")

        MyPrsScanner(
            host=FakeCodeHost(user="alice", my_prs=[*in_scope, *claimed_by_another_overlay, *already_carrying_ci]),
            allowed_url_prefixes=("https://gitlab.example.com/group/",),
            ci_enricher=enricher,
        ).scan()

        assert enricher.read_budget == 8

    def test_a_pr_outside_the_overlays_url_claim_is_never_read(self) -> None:
        reset_ci_memo()
        reset_throttle()
        reads: list[str] = []

        def _resolve(url: str) -> str:
            reads.append(url)
            return "failed"

        host = FakeCodeHost(user="alice", my_prs=[self._mr()])
        MyPrsScanner(
            host=host,
            allowed_url_prefixes=("https://gitlab.example.com/other/",),
            ci_enricher=BoundedCiEnricher(resolve=_resolve),
        ).scan()

        assert reads == []


def _gitlab_mr_whose_pipeline_is(status: str) -> dict[str, object]:
    return {
        "iid": 4,
        "title": "GitLab MR",
        "web_url": "https://gitlab.example.com/group/repo/-/merge_requests/4",
        "head_pipeline": {"status": status},
    }


def _routes(status: str) -> list[tuple[str, str, str]]:
    reset_throttle()
    signals = MyPrsScanner(host=FakeCodeHost(user="alice", my_prs=[_gitlab_mr_whose_pipeline_is(status)])).scan()
    return [(signal.kind, action.kind, action.zone) for signal in signals for action in dispatch([signal])]


class TestOnlyARealFailureDispatchesDebug:
    """Each pipeline state is decided explicitly: skipped is settled, manual waits on a person, failed is broken."""

    def test_a_pipeline_every_job_of_which_was_skipped_is_settled_and_dispatches_no_debug(self) -> None:
        assert _routes("skipped") == [("my_pr.open", "statusline", "in_flight")]

    def test_a_manual_pipeline_waits_for_a_person_and_dispatches_no_debug(self) -> None:
        assert _routes("manual") == [("my_pr.manual_action", "statusline", "action_needed")]

    def test_a_manual_pipeline_is_reported_as_needing_a_manual_action(self) -> None:
        reset_throttle()
        (signal,) = MyPrsScanner(
            host=FakeCodeHost(user="alice", my_prs=[_gitlab_mr_whose_pipeline_is("manual")])
        ).scan()

        assert "waiting for a manual action" in signal.summary

    def test_control_a_failed_pipeline_still_dispatches_debug(self) -> None:
        assert _routes("failed") == [
            ("my_pr.failed", "agent", "t3:debug"),
            ("my_pr.failed", "statusline", "action_needed"),
        ]


def test_a_canceled_merge_train_pipeline_in_front_of_a_green_head_dispatches_no_debug() -> None:
    head, train = "a" * 40, "c" * 40
    mr_url = "https://gitlab.example/group/repo/-/merge_requests/1"
    wire = GitLabWire(
        {
            "user": {"username": "alice"},
            "merge_requests": [{"iid": 1, "project_id": 42, "sha": head, "title": "GitLab MR", "web_url": mr_url}],
            "projects/42/merge_requests/1/pipelines": [
                {"status": "canceled", "sha": train, "source": "merge_train", "ref": "refs/merge-requests/1/train"},
                {"status": "success", "sha": head, "source": "merge_request_event"},
            ],
        }
    )
    reset_throttle()

    signals = MyPrsScanner(host=GitLabCodeHost(client=wire)).scan()

    assert [(signal.kind, action.kind) for signal in signals for action in dispatch([signal])] == [
        ("my_pr.open", "statusline"),
    ]


def test_a_head_whose_pipeline_gitlab_has_not_created_yet_dispatches_no_debug() -> None:
    head, older = "a" * 40, "b" * 40
    mr_url = "https://gitlab.example/group/repo/-/merge_requests/1"
    wire = GitLabWire(
        {
            "user": {"username": "alice"},
            "merge_requests": [{"iid": 1, "project_id": 42, "sha": head, "title": "GitLab MR", "web_url": mr_url}],
            "projects/42/merge_requests/1/pipelines": [{"status": "failed", "sha": older, "source": "push"}],
            "projects/group%2Frepo/merge_requests/1": {"iid": 1, "sha": head},
            "projects/group%2Frepo/merge_requests/1/pipelines": [{"status": "failed", "sha": older, "source": "push"}],
        }
    )
    host = GitLabCodeHost(client=wire)
    enricher = BoundedCiEnricher(
        resolve=lambda _url: CodeHostQuery(
            ref=PrRef(slug="group/repo", pr_id=1, host_kind="gitlab"), backend=host
        ).required_checks_status()
    )
    reset_throttle()
    reset_ci_memo()

    signals = MyPrsScanner(host=host, ci_enricher=enricher).scan()

    assert [(signal.kind, action.kind) for signal in signals for action in dispatch([signal])] == [
        ("my_pr.open", "statusline"),
    ]


def test_a_merge_request_the_declared_factory_bot_opened_is_listed_and_recorded(control_store: ControlStore) -> None:
    """The factory bot opens the factory's merge requests, so the owner's handles alone list none of them."""
    control_store.set_setting("derived_forge_identities", {"gitlab.example": ["factory-bot"]})
    url = "https://gitlab.example/org/repo/-/merge_requests/9"
    opened_by_bot = {
        "iid": 9,
        "title": "Fix the date coercion",
        "web_url": url,
        "head_pipeline": {"status": "success"},
        "user_notes_count": 0,
        "author": {"username": "factory-bot"},
    }
    host = MagicMock(forge="gitlab")
    host.list_my_prs.side_effect = lambda *, author, updated_after=None: (
        [opened_by_bot] if author == "factory-bot" else []
    )
    recorded: list[str] = []

    signals = MyPrsScanner(
        host=host,
        identities=("alice",),
        host_origin="https://gitlab.example",
        inventory_writer=lambda _key, entries: recorded.extend(entry.url for entry in entries),
    ).scan()

    assert [signal.payload["url"] for signal in signals] == [url]
    assert recorded == [url]


def test_open_requests_include_the_authenticated_login_beside_configured_aliases(control_store: ControlStore) -> None:
    control_store.set_setting("derived_forge_identities", {})
    host = MagicMock(forge="gitlab")
    host.current_user.return_value = "live-login"
    host.list_my_prs.return_value = []
    MyPrsScanner(host=host, identities=("alias",), host_origin="https://gitlab.example").scan()
    assert [call.kwargs["author"] for call in host.list_my_prs.call_args_list] == ["alias", "live-login"]
    host.current_user.assert_called_once_with()


def _overlays(**review: object) -> dict[str, object]:
    return {"an-overlay": stub_overlay(**review)}


def _disowns_colleagues(url: str, author: str) -> bool:
    return author == "a-colleague"


def _colleagues_red_pr() -> dict[str, object]:
    return {**_pr_with_rollup(state="failure"), "author": {"username": "a-colleague"}}


class TestAPullRequestAnOverlayDisownsIsNotOursToFix:
    def test_a_red_pull_request_the_overlay_disowns_emits_nothing(self) -> None:
        reset_throttle()
        host = FakeCodeHost(user="alice", my_prs=[_colleagues_red_pr()])
        with patch(_OVERLAYS, return_value=_overlays(not_ours_to_fix=_disowns_colleagues)):
            assert MyPrsScanner(host=host).scan() == []

    def test_a_pull_request_the_overlay_keeps_still_fires_the_failed_lane(self) -> None:
        reset_throttle()
        host = FakeCodeHost(user="alice", my_prs=[_pr_with_rollup(state="failure")])
        with patch(_OVERLAYS, return_value=_overlays(not_ours_to_fix=_disowns_colleagues)):
            assert [s.kind for s in MyPrsScanner(host=host).scan()] == ["my_pr.failed"]

    def test_without_the_hook_the_listing_is_unchanged(self) -> None:
        reset_throttle()
        host = FakeCodeHost(user="alice", my_prs=[_colleagues_red_pr()])
        with patch(_OVERLAYS, return_value=_overlays()):
            assert [s.kind for s in MyPrsScanner(host=host).scan()] == ["my_pr.failed"]
