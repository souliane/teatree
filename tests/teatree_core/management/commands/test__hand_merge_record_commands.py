"""``ticket record-hand-merge`` enters a merge a person did by hand, once the forge bears it out; it never merges."""

import os
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

import httpx
from django.core.management import call_command
from django.test import TestCase

from teatree.backends.gitlab.merge_rpc import GitLabApiMergeRpc
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.gates.owner_merge_evidence import owner_merger_login
from teatree.core.merge.errors import HandMergeRecordError
from teatree.core.modelkit.forge_merge_state import PrMergeState
from teatree.core.models import MergeVoid, PullRequest, Ticket
from teatree.core.overlays.optional_hooks import OptionalHooks
from teatree.core.session_identity import runner_identity_env
from teatree.utils.agent_spawn_marker import DISPATCHED_AGENT_ENV
from teatree.utils.pr_ref import PrRef
from tests._owner_aliases import register_owner_aliases
from tests.void_merge_fixtures import human_operator

_SLUG = "acme/widget"
_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/42"
_SHA = "a" * 40
_OTHER_SHA = "b" * 40
_MERGED = PrMergeState(state="MERGED", merge_commit_oid=_SHA, raw_merge_commit_oid=_SHA, merged_by="the-owner")


def _record(ticket: Ticket, *, url: str = _URL, sha: str = _SHA, by: str = "alice") -> dict[str, object]:
    args = [str(ticket.pk), url, "--merged-sha", sha, *(["--by", by] if by else [])]
    return cast("dict[str, object]", call_command("ticket", "record-hand-merge", *args))


def _coded_ticket(*, url: str = _URL) -> Ticket:
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.CODED)
    PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=url, repo=_SLUG, iid=url.rsplit("/", 1)[-1])
    return ticket


class _HandMergeCase(TestCase):
    def setUp(self) -> None:
        self.write_record = Mock(return_value=True)
        self.enterContext(patch.object(OptionalHooks, "hand_merge_record", self.write_record))
        self.forge = self.enterContext(
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state", return_value=_MERGED)
        )
        self.enterContext(human_operator())

    def assert_untouched(self, ticket: Ticket) -> None:
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        assert "forge_merge_evidence" not in (ticket.extra or {})
        assert set(PullRequest.objects.filter(ticket=ticket).values_list("state", flat=True)) <= {
            PullRequest.State.OPEN
        }
        self.write_record.assert_not_called()


class TestARecordedHandMerge(_HandMergeCase):
    def test_it_sets_the_row_merged_stores_the_hand_session_audit_advances_the_ticket_and_writes_the_record(
        self,
    ) -> None:
        ticket = _coded_ticket()

        result = _record(ticket)

        ticket.refresh_from_db()
        evidence = ticket.extra["forge_merge_evidence"]
        assert result["changed"] is True
        assert result["ticket_state"] == Ticket.State.MERGED
        assert ticket.state == Ticket.State.MERGED
        assert PullRequest.objects.get(ticket=ticket).state == PullRequest.State.MERGED
        assert (evidence["slug"], evidence["pr_id"], evidence["merged_sha"]) == (_SLUG, 42, _SHA)
        assert (evidence["actor_kind"], evidence["recorded_by"]) == ("hand_session", "alice")
        assert evidence["merged_by"] == "the-owner"
        self.write_record.assert_called_once_with(PrRef(_SLUG, 42, "gitlab"), _SHA, "alice")

    def test_a_backfill_keeps_the_merger_the_ticket_already_names_when_the_forge_names_none(self) -> None:
        ticket = _coded_ticket()
        ticket.merge_extra(
            set_keys={
                "forge_merge_evidence": {"slug": _SLUG, "pr_id": 42, "merged_sha": _SHA, "merged_by": "the-owner"}
            }
        )
        self.forge.return_value = PrMergeState(state="MERGED", merge_commit_oid=_SHA, raw_merge_commit_oid=_SHA)

        result = _record(ticket)

        ticket.refresh_from_db()
        evidence = ticket.extra["forge_merge_evidence"]
        assert result["changed"] is True
        assert (evidence["actor_kind"], evidence["merged_by"]) == ("hand_session", "the-owner")

    def test_a_gitlab_head_sha_alone_records_the_merge_but_never_names_the_owner_as_its_merger(self) -> None:
        register_owner_aliases("the-owner")
        cases = (
            ({"merge_commit_sha": _SHA, "sha": _OTHER_SHA}, "the-owner"),
            ({"squash_commit_sha": _SHA, "sha": _OTHER_SHA}, "the-owner"),
            ({"sha": _SHA}, None),
        )
        for fields, merger in cases:
            with self.subTest(fields=fields):
                ticket = _coded_ticket()
                payload = {"state": "merged", "merge_user": {"username": "the-owner"}, **fields}
                self.forge.return_value = GitLabApiMergeRpc(
                    SimpleNamespace(get_json=lambda _endpoint, payload=payload: payload)
                ).fetch_pr_merge_state(slug=_SLUG, pr_id=42)

                result = _record(ticket)

                ticket.refresh_from_db()
                assert result["changed"] is True
                assert ticket.extra["forge_merge_evidence"].get("merged_by") == merger
                assert owner_merger_login(ticket) == merger
                PullRequest.objects.filter(ticket=ticket).delete()

    def test_a_rerun_stores_the_merger_the_forge_names_after_a_record_made_while_it_named_none(self) -> None:
        ticket = _coded_ticket()
        self.forge.return_value = PrMergeState(state="MERGED", merge_commit_oid=_SHA, raw_merge_commit_oid=_SHA)
        _record(ticket)
        self.forge.return_value = _MERGED
        self.write_record.return_value = False

        again = _record(ticket)

        ticket.refresh_from_db()
        assert again["changed"] is True
        assert ticket.extra["forge_merge_evidence"]["merged_by"] == "the-owner"

    def test_a_merger_the_evidence_names_for_another_request_is_not_carried_onto_this_merge(self) -> None:
        ticket = _coded_ticket()
        ticket.merge_extra(
            set_keys={
                "forge_merge_evidence": {"slug": _SLUG, "pr_id": 7, "merged_sha": _OTHER_SHA, "merged_by": "the-owner"}
            }
        )
        self.forge.return_value = PrMergeState(state="MERGED", merge_commit_oid=_SHA)

        _record(ticket)

        ticket.refresh_from_db()
        evidence = ticket.extra["forge_merge_evidence"]
        assert (evidence["pr_id"], evidence["merged_sha"]) == (42, _SHA)
        assert "merged_by" not in evidence

    def test_a_second_run_changes_nothing_and_says_so(self) -> None:
        ticket = _coded_ticket()
        _record(ticket)
        ticket.refresh_from_db()
        before = (ticket.state, ticket.extra, PullRequest.objects.get(ticket=ticket).state)
        self.write_record.return_value = False

        again = _record(ticket)

        ticket.refresh_from_db()
        assert again["changed"] is False
        assert again["ticket_state"] == Ticket.State.MERGED
        assert (ticket.state, ticket.extra, PullRequest.objects.get(ticket=ticket).state) == before

    def test_a_merge_request_another_open_request_of_the_ticket_does_not_finish_leaves_the_ticket_where_it_is(
        self,
    ) -> None:
        ticket = _coded_ticket()
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url=f"https://gitlab.com/{_SLUG}/-/merge_requests/43",
            repo=_SLUG,
            iid="43",
        )

        result = _record(ticket)

        ticket.refresh_from_db()
        assert result["ticket_state"] == Ticket.State.CODED
        assert ticket.state == Ticket.State.CODED
        assert ticket.extra["forge_merge_evidence"]["merged_sha"] == _SHA
        assert PullRequest.objects.get(ticket=ticket, iid="42").state == PullRequest.State.MERGED

    def test_a_merge_request_only_the_tickets_own_record_names_gets_its_row_merged(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.CODED, extra={"pr_urls": [_URL]})

        result = _record(ticket)

        assert result["changed"] is True
        assert PullRequest.objects.get(ticket=ticket).state == PullRequest.State.MERGED
        assert PullRequest.objects.get(ticket=ticket).url == _URL


class TestARecordTheForgeDoesNotBearOut(_HandMergeCase):
    def test_each_refusal_leaves_the_row_the_ticket_the_evidence_and_the_write_record_untouched(self) -> None:
        voided = _coded_ticket(url=f"https://gitlab.com/{_SLUG}/-/merge_requests/44")
        MergeVoid.objects.create(
            host_kind="gitlab",
            slug=_SLUG,
            pr_id=44,
            pr_url=voided.pull_requests.get().url,
            merged_sha=_SHA,
            content_head=_SHA,
            merge_base=_SHA,
            default_branch="main",
            default_tip=_SHA,
            changed_paths=[],
            evidence={"tickets": [], "kept": [], "pull_requests": [], "open_clears": []},
            reason="the history was rewritten",
            actor="alice",
        )
        other = _coded_ticket(url=f"https://gitlab.com/{_SLUG}/-/merge_requests/45")
        base = _coded_ticket()
        cases = {
            "still open": (base, {}, PrMergeState(state="OPEN", merge_commit_oid=""), "is OPEN"),
            "closed unmerged": (base, {}, PrMergeState(state="CLOSED", merge_commit_oid=""), "is CLOSED"),
            "merged at another sha": (base, {"sha": _OTHER_SHA}, _MERGED, "is not the sha"),
            "an abbreviated sha": (base, {"sha": _SHA[:8]}, _MERGED, "full 40-hex"),
            "a forge that cannot be read": (base, {}, PrMergeState(state="", merge_commit_oid=""), "could not"),
            "a merge request of no ticket": (
                base,
                {"url": f"https://gitlab.com/{_SLUG}/-/merge_requests/99"},
                _MERGED,
                "belongs to no ticket",
            ),
            "another tickets merge request": (
                base,
                {"url": f"https://gitlab.com/{_SLUG}/-/merge_requests/45"},
                _MERGED,
                f"belongs to ticket {other.pk}",
            ),
            "a voided merge": (voided, {"url": f"https://gitlab.com/{_SLUG}/-/merge_requests/44"}, _MERGED, "voided"),
            "no one named as the recorder": (base, {"by": ""}, _MERGED, "--by"),
            "a url that is no merge request": (
                base,
                {"url": "https://gitlab.com/acme/widget"},
                _MERGED,
                "merge request URL",
            ),
        }
        for name, (ticket, asked, state, reason) in cases.items():
            with self.subTest(name):
                self.forge.return_value = state

                result = _record(ticket, **asked)

                assert reason in str(result["error"])
                self.assert_untouched(ticket)

    def test_a_forge_read_that_fails_is_a_refusal_naming_the_failure(self) -> None:
        ticket = _coded_ticket()
        for failure in (BackendResolutionError("no token"), httpx.ConnectError("down"), OSError("socket")):
            with self.subTest(failure=type(failure).__name__):
                self.forge.side_effect = failure

                result = _record(ticket)

                assert f"could not be read for {_URL} ({type(failure).__name__})" in str(result["error"])
                self.assert_untouched(ticket)

    def test_an_unknown_ticket_is_refused(self) -> None:
        result = cast(
            "dict[str, object]",
            call_command("ticket", "record-hand-merge", "99999", _URL, "--merged-sha", _SHA, "--by", "alice"),
        )

        assert "not found" in str(result["error"])

    def test_a_dispatched_agent_is_refused(self) -> None:
        ticket = _coded_ticket()
        with patch.dict(os.environ, {DISPATCHED_AGENT_ENV: "1"}):
            result = _record(ticket)

        assert "a dispatched agent may not" in str(result["error"])
        self.assert_untouched(ticket)

    def test_the_factory_loop_is_refused(self) -> None:
        ticket = _coded_ticket()
        with patch.dict(os.environ, runner_identity_env(os.getpid())):
            result = _record(ticket)

        assert "the factory loop may not" in str(result["error"])
        self.assert_untouched(ticket)

    def test_a_write_record_the_overlay_cannot_make_leaves_the_database_untouched(self) -> None:
        ticket = _coded_ticket()
        self.write_record.side_effect = HandMergeRecordError("the forge writer socket is absent")

        result = _record(ticket)

        assert "the forge writer socket is absent" in str(result["error"])
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        assert "forge_merge_evidence" not in (ticket.extra or {})
        assert PullRequest.objects.get(ticket=ticket).state == PullRequest.State.OPEN

    def test_no_overlay_that_keeps_a_write_record_is_a_refusal_not_a_silent_skip(self) -> None:
        ticket = _coded_ticket()
        with patch.object(OptionalHooks, "hand_merge_record", None):
            result = _record(ticket)

        assert "keeps no write record" in str(result["error"])
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
