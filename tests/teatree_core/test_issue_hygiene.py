"""The issue-write facade: descriptions are the source of truth.

Five rules, each with its inverse control:

1. dedupe before create — a fitting open ticket is EXTENDED, never duplicated
2. a requirement never becomes a comment — it is written into its description section
3. a sweep posts zero comments, for every purpose
4. every mutation is attributable to a sweep run when one is active
5. only the owner's / the factory bot's tickets may change

The inverse controls carry the weight. "Appends a section" is satisfied by almost
any implementation; "refuses to touch a colleague's ticket" and "never widens a
comment into an edit of someone else's body" are what a regression would break.
"""

from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import IssueCloseReason, IssueResolutionSpec
from teatree.core.issue_hygiene import (
    MAX_APPEND_ATTEMPTS,
    CreateDecision,
    DeferralRefusedError,
    DescriptionSection,
    IssueClose,
    IssueDraft,
    IssueWriteConflictError,
    NotePurpose,
    SweepCommentRefusedError,
    _resolve_repo,
    append_description_section,
    close_with_rationale,
    create_or_extend,
    create_or_extend_by_marker,
    label_issue,
    record_issue_note,
    section_marker,
    write_issue_comment,
)
from teatree.core.modelkit import gate_registry
from teatree.core.models import ConfigSetting, PullRequest, SendAudit, Ticket, TicketSweepRun
from teatree.core.self_forge_identities import ExternalIssueRefusedError
from teatree.core.send_proxy import OutboundBlockedError

if TYPE_CHECKING:
    from collections.abc import Callable

_REPO = "acme/widgets"
_ISSUE = "https://gitlab.com/acme/widgets/-/issues/7"
_OWNER = "alice.example"


@pytest.fixture(autouse=True)
def _allow_expected_issue_repo() -> None:
    ConfigSetting.objects.set_value("send_proxy_allowlist", [f"gitlab:{_REPO}"])


class _FakeHost:
    """An in-memory forge: issues keyed by URL, every write recorded."""

    def __init__(self, issues: dict[str, dict[str, Any]] | None = None) -> None:
        self.issues = issues or {}
        self.comments: list[tuple[str, str]] = []
        self.updates: list[tuple[str, str]] = []
        self.creates: list[dict[str, Any]] = []
        self.next_iid = 100
        # Lets a test stage a racing/dropped write without rebinding a bound method.
        self.on_update: Callable[[str, str], bool] | None = None

    # reads
    def get_issue(self, issue_url: str) -> dict[str, Any]:
        return dict(self.issues.get(issue_url, {"error": f"not found: {issue_url}"}))

    def list_repo_open_issues(self, *, repo: str) -> list[dict[str, Any]]:
        return [dict(issue) for issue in self.issues.values() if issue.get("state") == "opened"]

    def current_user(self) -> str:
        return _OWNER

    # writes
    def post_issue_comment(self, *, issue_url: str, body: str) -> dict[str, Any]:
        self.comments.append((issue_url, body))
        return {"id": len(self.comments)}

    def update_issue(self, *, issue_url: str, body: str) -> dict[str, Any]:
        self.updates.append((issue_url, body))
        if self.on_update is None or self.on_update(issue_url, body):
            self.issues.setdefault(issue_url, {})["description"] = body
        return {"web_url": issue_url}

    def create_issue(
        self,
        *,
        repo: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        self.creates.append(
            {
                "repo": repo,
                "title": title,
                "body": body,
                "labels": labels,
            }
        )
        url = f"https://gitlab.com/{repo}/-/issues/{self.next_iid}"
        self.next_iid += 1
        self.issues[url] = _issue(url, body=body, title=title)
        return {"web_url": url, "iid": self.next_iid - 1}

    def create_issue_resolving_threads(self, spec: IssueResolutionSpec) -> dict[str, Any]:
        created = self.create_issue(repo=spec.repo, title=spec.title, body=spec.body, labels=list(spec.labels))
        self.creates[-1]["merge_request_to_resolve_discussions_of"] = spec.merge_request_iid
        self.creates[-1]["discussion_to_resolve"] = spec.thread_id
        return created

    def repo_for_issue_url(self, issue_url: str) -> str:
        return _REPO

    @property
    def mutations(self) -> int:
        return len(self.comments) + len(self.updates) + len(self.creates)


class _EditsAfterFirstRead(_FakeHost):
    """Another writer lands *edit* right after our first read of the issue."""

    def __init__(self, issues: dict[str, dict[str, Any]], *, edit: str) -> None:
        super().__init__(issues)
        self._edit = edit
        self._reads = 0

    def get_issue(self, issue_url: str) -> dict[str, Any]:
        snapshot = super().get_issue(issue_url)
        self._reads += 1
        if self._reads == 1:
            self.issues[issue_url]["description"] = self._edit
        return snapshot


def _issue(url: str, *, body: str = "", title: str = "t", author: str = _OWNER, state: str = "opened") -> dict:
    return {
        "web_url": url,
        "title": title,
        "description": body,
        "state": state,
        "updated_at": "2026-09-22T00:00:00Z",
        "author": {"username": author},
    }


def _owner_host(body: str = "Original body.") -> _FakeHost:
    return _FakeHost({_ISSUE: _issue(_ISSUE, body=body)})


class TestRepoResolution(TestCase):
    def test_known_issue_url_provides_slug_when_host_returns_nothing(self) -> None:
        host = _owner_host()
        with patch.object(host, "repo_for_issue_url", return_value=""):
            assert _resolve_repo(host, _ISSUE) == _REPO


def _section(body: str, *, heading: str = "Request added") -> DescriptionSection:
    return DescriptionSection(heading=heading, body=body)


def _no_scrub() -> Any:
    """Pass outbound text through untouched — the leak gate has its own tests."""
    return patch("teatree.core.issue_hygiene.route_forge_write", side_effect=lambda **kw: kw["text"])


class _HygieneTestCase(TestCase):
    def setUp(self) -> None:
        self._scrub = _no_scrub()
        self._scrub.start()
        self.addCleanup(self._scrub.stop)


class TestRecordIssueNotePurposeRouting(_HygieneTestCase):
    """Rule 2: a requirement edits the description; only status/evidence stay comments."""

    def test_normative_purposes_append_to_the_description_and_post_no_comment(self) -> None:
        for purpose in (
            NotePurpose.REQUIREMENT,
            NotePurpose.CHANGE_REQUEST,
            NotePurpose.SCOPE_CHANGE,
            NotePurpose.DECISION,
        ):
            with self.subTest(purpose=purpose.value):
                host = _owner_host()
                outcome = record_issue_note(
                    host=host, issue_url=_ISSUE, purpose=purpose, content=f"the {purpose.value} text"
                )
                assert outcome.kind == "appended"
                assert host.comments == [], "a requirement in a comment is the bug this ticket fixes"
                assert len(host.updates) == 1
                written = host.updates[0][1]
                assert "Original body." in written, "the append must never rewrite what was there"
                assert f"the {purpose.value} text" in written

    def test_a_revised_section_replaces_its_old_requirement_and_preserves_the_rest(self) -> None:
        host = _owner_host("## Schedule\nRun every hour.\n\n## Output\nWrite a local report.")
        change = "## Schedule\nRun once per day."
        for _ in range(2):
            record_issue_note(host=host, issue_url=_ISSUE, purpose=NotePurpose.SCOPE_CHANGE, content=change)

        assert len(host.updates) == 1
        current = host.updates[0][1]
        assert "Run every hour." not in current
        assert current.count("## Schedule") == 1
        assert "Run once per day." in current
        assert "## Output\nWrite a local report." in current
        assert host.comments == []

    def test_plain_requirements_share_one_undated_section(self) -> None:
        host = _owner_host("Original body.")
        for content in ("Show the total.", "Show the tax.", "Show the total."):
            record_issue_note(host=host, issue_url=_ISSUE, purpose=NotePurpose.REQUIREMENT, content=content)
        written = host.updates[-1][1]
        assert written.count("## Requirements") == 1
        assert written.count("Show the total.") == written.count("Show the tax.") == 1
        assert "Original body." in written
        assert "Requirement added (" not in written

    def test_replaying_an_older_revision_keeps_the_newer_requirement(self) -> None:
        host = _owner_host("## Schedule\nRun daily.")
        for content in ("## Schedule\nRun weekly.", "## Schedule\nRun monthly.", "## Schedule\nRun weekly."):
            record_issue_note(host=host, issue_url=_ISSUE, purpose=NotePurpose.REQUIREMENT, content=content)
        assert len(host.updates) == 2
        written = host.updates[-1][1]
        assert "Run monthly." in written
        assert "Run weekly." not in written

    def test_a_heading_in_a_code_example_is_not_the_ticket_section(self) -> None:
        example = "````markdown\n## Schedule\n```\n## Output\n````"
        host = _owner_host(f"{example}\n\n## Schedule\nRun hourly.\n\n## Output\nKeep this.")
        record_issue_note(
            host=host, issue_url=_ISSUE, purpose=NotePurpose.SCOPE_CHANGE, content="## Schedule\nRun daily."
        )
        written = host.updates[-1][1]
        assert example in written
        assert "## Output\nKeep this." in written
        assert "Run daily." in written
        assert "Run hourly." not in written

    def test_an_existing_dated_requirement_is_updated_in_place(self) -> None:
        previous = section_marker("1224556677889900")
        host = _owner_host(f"Original.\n\n{previous}\n\n## Requirement added (2026-09-11)\n\n## Schedule\nRun hourly.")
        record_issue_note(
            host=host, issue_url=_ISSUE, purpose=NotePurpose.REQUIREMENT, content="## Schedule\nRun daily."
        )
        written = host.updates[-1][1]
        assert previous in written
        assert "Original." in written
        assert "Requirement added (" not in written
        assert "Run hourly." not in written
        assert written.count("## Schedule") == 1

    def test_revising_a_section_already_amended_under_a_dated_wrapper(self) -> None:
        receipt = section_marker("1224556677889900")
        body = f"## Schedule\nDaily.\n\n## Output\nLocal.\n\n{receipt}\n\n## Scope change (2026-09-10)\n\n## Schedule\nHourly."
        host = _owner_host(body)
        record_issue_note(host=host, issue_url=_ISSUE, purpose=NotePurpose.REQUIREMENT, content="## Schedule\nWeekly.")
        written = host.updates[-1][1]
        assert written.count("## Schedule") == 1
        assert "Daily." not in written and "Hourly." not in written
        assert "Weekly." in written and "Local." in written and receipt in written

    def test_a_forge_that_keeps_only_the_receipt_does_not_confirm_the_revision(self) -> None:
        host = _owner_host("## Schedule\nDaily.")

        def drop_revision(url: str, proposed: str) -> bool:
            host.issues[url]["description"] = proposed.replace("Weekly.", "")
            return False

        host.on_update = drop_revision
        with pytest.raises(IssueWriteConflictError):
            record_issue_note(
                host=host, issue_url=_ISSUE, purpose=NotePurpose.REQUIREMENT, content="## Schedule\nWeekly."
            )

    def test_old_plain_requirements_join_the_current_list_without_losing_their_receipts(self) -> None:
        receipts = [section_marker(key * 16) for key in ("a", "b")]
        body = "Original body." + "".join(
            f"\n\n{receipt}\n\n## Requirement added (2026-09-10)\n\n{content}"
            for receipt, content in zip(receipts, ("First request.", "Second request."), strict=True)
        )
        host = _owner_host(body)
        record_issue_note(host=host, issue_url=_ISSUE, purpose=NotePurpose.REQUIREMENT, content="Third request.")
        written = host.updates[-1][1]
        assert written.startswith("Original body.")
        assert written.count("## Requirements") == 1
        for expected in (*receipts, "First request.", "Second request.", "Third request."):
            assert written.count(expected) == 1

    def test_a_revision_preserves_a_concurrent_change_to_another_section(self) -> None:
        start = "## Schedule\nDaily.\n\n## Output\nLocal."
        host = _EditsAfterFirstRead(
            {_ISSUE: _issue(_ISSUE, body=start)}, edit=start.replace("Local.", "Local and remote.")
        )
        record_issue_note(host=host, issue_url=_ISSUE, purpose=NotePurpose.REQUIREMENT, content="## Schedule\nWeekly.")
        written = host.updates[-1][1]
        assert "Daily." not in written
        assert "Weekly." in written
        assert "Local and remote." in written

    def test_observational_purposes_stay_comments_outside_a_sweep(self) -> None:
        for purpose in (NotePurpose.STATUS, NotePurpose.EVIDENCE):
            with self.subTest(purpose=purpose.value):
                host = _owner_host()
                outcome = record_issue_note(host=host, issue_url=_ISSUE, purpose=purpose, content="a screenshot")
                assert outcome.kind == "commented"
                assert host.updates == [], "a status note is not the specification; it must not edit the body"
                assert host.comments == [(_ISSUE, "a screenshot")]

    def test_an_untyped_note_is_refused(self) -> None:
        host = _owner_host()
        with pytest.raises(ValueError, match="purpose"):
            record_issue_note(host=host, issue_url=_ISSUE, purpose="", content="something")
        assert host.mutations == 0

    def test_an_empty_note_is_refused_before_any_write(self) -> None:
        host = _owner_host()
        with pytest.raises(ValueError, match="content"):
            record_issue_note(host=host, issue_url=_ISSUE, purpose=NotePurpose.REQUIREMENT, content="   ")
        assert host.mutations == 0

    def test_a_normative_note_on_a_colleagues_ticket_is_refused_not_downgraded_to_a_comment(self) -> None:
        host = _FakeHost({_ISSUE: _issue(_ISSUE, author="someone.else")})
        with pytest.raises(ExternalIssueRefusedError):
            record_issue_note(host=host, issue_url=_ISSUE, purpose=NotePurpose.REQUIREMENT, content="do X")
        assert host.mutations == 0, "refusing must not fall back to posting a comment"

    def test_the_outbound_text_is_scrubbed_through_the_shared_forge_write_seam(self) -> None:
        """The leak gate must fire on the description append, not only on comments."""
        self._scrub.stop()
        host = _owner_host()
        with patch("teatree.core.issue_hygiene.route_forge_write", return_value="REDACTED") as scrub:
            record_issue_note(host=host, issue_url=_ISSUE, purpose=NotePurpose.REQUIREMENT, content="secret name")
        assert scrub.called
        assert "secret name" not in host.updates[0][1]
        self._scrub.start()


class TestObservationalNotesAreOurTicketsOnly(_HygieneTestCase):
    def test_a_status_or_evidence_comment_on_a_colleagues_ticket_is_refused(self) -> None:
        for purpose in (NotePurpose.STATUS, NotePurpose.EVIDENCE):
            with self.subTest(purpose=purpose.value):
                host = _FakeHost({_ISSUE: _issue(_ISSUE, author="someone.else")})
                with pytest.raises(ExternalIssueRefusedError):
                    record_issue_note(host=host, issue_url=_ISSUE, purpose=purpose, content="x")
                assert host.mutations == 0


class TestSweepPostsNoComments(_HygieneTestCase):
    """Rule 3: under a sweep run id, EVERY comment purpose is refused."""

    def test_every_purpose_is_refused_as_a_comment_during_a_sweep(self) -> None:
        for purpose in NotePurpose:
            with self.subTest(purpose=purpose.value):
                host = _owner_host()
                if purpose in {NotePurpose.STATUS, NotePurpose.EVIDENCE}:
                    with pytest.raises(SweepCommentRefusedError):
                        record_issue_note(
                            host=host, issue_url=_ISSUE, purpose=purpose, content="x", sweep_run_id="run-1"
                        )
                    assert host.mutations == 0
                else:
                    outcome = record_issue_note(
                        host=host, issue_url=_ISSUE, purpose=purpose, content="x", sweep_run_id="run-1"
                    )
                    assert outcome.kind == "appended"
                    assert host.comments == []


class TestAppendDescriptionSection(_HygieneTestCase):
    """The one compare-and-append primitive every description write goes through."""

    def test_the_section_is_marked_and_written_under_its_one_undated_heading(self) -> None:
        host = _owner_host("Existing.")
        outcome = append_description_section(host=host, issue_url=_ISSUE, section=_section("new text"))
        append_description_section(host=host, issue_url=_ISSUE, section=_section("more text"))
        written = host.updates[-1][1]
        assert written.startswith("Existing.")
        assert section_marker(outcome.digest) in written
        assert "## Request added" in written.splitlines()
        assert written.count("## Request added") == 1
        assert "## Request added (" not in written
        assert written.index("new text") < written.index("more text")

    def test_a_repeat_append_is_a_detected_no_op(self) -> None:
        host = _owner_host("Existing.")
        first = append_description_section(host=host, issue_url=_ISSUE, section=_section("new text"))
        second = append_description_section(host=host, issue_url=_ISSUE, section=_section("new text"))
        assert first.kind == "appended"
        assert second.kind == "already_present"
        assert len(host.updates) == 1, "a retry must not append the same section twice"

    def test_a_concurrent_human_edit_is_preserved_and_the_append_retries_onto_it(self) -> None:
        host = _owner_host("Original.")
        human_text = "Human correction added mid-flight."
        state = {"raced": False}

        def human_wins_the_first_race(issue_url: str, _body: str) -> bool:
            if state["raced"]:
                return True
            state["raced"] = True
            host.issues[issue_url]["description"] = f"Original.\n\n{human_text}"
            return False

        host.on_update = human_wins_the_first_race
        outcome = append_description_section(host=host, issue_url=_ISSUE, section=_section("new text"))

        assert outcome.kind == "appended"
        final = host.issues[_ISSUE]["description"]
        assert human_text in final, "the human's concurrent edit must survive"
        assert "new text" in final
        assert final.count(section_marker(outcome.digest)) == 1

    def test_an_edit_landing_between_the_read_and_the_write_is_never_overwritten(self) -> None:
        host = _EditsAfterFirstRead({_ISSUE: _issue(_ISSUE, body="Original.")}, edit="Original.\n\nConcurrent edit.")
        outcome = append_description_section(host=host, issue_url=_ISSUE, section=_section("new text"))

        final = host.issues[_ISSUE]["description"]
        assert outcome.kind == "appended"
        assert "Concurrent edit." in final
        assert "new text" in final
        assert all("Concurrent edit." in body for _url, body in host.updates)

    def test_a_description_that_never_takes_the_write_raises_rather_than_reporting_success(self) -> None:
        host = _owner_host("Original.")
        host.on_update = lambda _url, _body: False
        with pytest.raises(IssueWriteConflictError) as caught:
            append_description_section(host=host, issue_url=_ISSUE, section=_section("new text"))
        assert str(MAX_APPEND_ATTEMPTS) in str(caught.value)

    def test_a_colleagues_description_is_never_appended_to(self) -> None:
        host = _FakeHost({_ISSUE: _issue(_ISSUE, author="someone.else")})
        with pytest.raises(ExternalIssueRefusedError):
            append_description_section(host=host, issue_url=_ISSUE, section=_section("x"))
        assert host.mutations == 0

    def test_authority_is_checked_before_the_outbound_is_even_audited(self) -> None:
        """A refused write must leave no SendAudit row — it was never going to happen."""
        self._scrub.stop()
        host = _FakeHost({_ISSUE: _issue(_ISSUE, author="someone.else")})
        with (
            patch("teatree.core.issue_hygiene.route_forge_write") as scrub,
            pytest.raises(ExternalIssueRefusedError),
        ):
            append_description_section(host=host, issue_url=_ISSUE, section=_section("x"))
        scrub.assert_not_called()
        self._scrub.start()


class TestCreateOrExtend(_HygieneTestCase):
    """Rule 1: search the open backlog, extend what fits, record what did not."""

    def _landscape(self) -> _FakeHost:
        return _FakeHost(
            {
                "https://gitlab.com/acme/widgets/-/issues/1": _issue(
                    "https://gitlab.com/acme/widgets/-/issues/1", title="flaky deploy probe"
                ),
                "https://gitlab.com/acme/widgets/-/issues/2": _issue(
                    "https://gitlab.com/acme/widgets/-/issues/2", title="slow test lane"
                ),
            }
        )

    def test_a_fitting_open_ticket_is_extended_and_nothing_is_created(self) -> None:
        host = self._landscape()
        fits = "https://gitlab.com/acme/widgets/-/issues/1"
        outcome = create_or_extend(
            host=host,
            draft=IssueDraft(repo=_REPO, title="deploy probe flakes again", body="it flaked twice today"),
            decisions=[
                CreateDecision(candidate_url=fits, fits=True),
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/2", reason="unrelated lane"),
            ],
        )
        assert outcome.kind == "extended_existing"
        assert outcome.issue_url == fits
        assert host.creates == [], "a fitting ticket means no new ticket"
        assert "it flaked twice today" in host.issues[fits]["description"]
        audit = SendAudit.objects.get(action="issue_create_judgment")
        assert audit.target == fits
        assert f"{fits} fits" in audit.payload_summary
        assert "unrelated lane" in audit.payload_summary

    def test_a_folded_request_updates_the_sections_the_ticket_already_has_in_place(self) -> None:
        fits = "https://gitlab.com/acme/widgets/-/issues/1"
        host = _FakeHost(
            {
                fits: _issue(
                    fits,
                    title="export widgets",
                    body="## Goal\n\nExport the widget list.\n\n## Acceptance\n\n- The export has a header row.",
                )
            }
        )
        request = "## Acceptance\n\n- Dates are written in ISO 8601.\n\n## Notes\n\nCSV only."

        outcome = create_or_extend(
            host=host,
            draft=IssueDraft(repo=_REPO, title="export dates", body=request),
            decisions=[CreateDecision(candidate_url=fits, fits=True)],
        )

        written = host.issues[fits]["description"]
        acceptance = written.split("## Acceptance", 1)[1].split("## ", 1)[0]
        assert outcome.kind == "extended_existing"
        assert written.count("## Acceptance") == 1
        assert "- The export has a header row." in acceptance
        assert "- Dates are written in ISO 8601." in acceptance
        assert written.index("## Goal") < written.index("## Acceptance") < written.index("## Notes")
        assert written.count(section_marker("").removesuffix(" -->")) == 1
        assert "Request added" not in written

    def test_all_candidates_rejected_creates_once_without_publishing_rejections(self) -> None:
        host = self._landscape()
        outcome = create_or_extend(
            host=host,
            draft=IssueDraft(repo=_REPO, title="new thing", body="body text"),
            decisions=[
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/1", reason="different probe"),
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/2", reason="unrelated lane"),
            ],
        )
        assert outcome.kind == "created_new"
        assert len(host.creates) == 1
        filed = host.creates[0]["body"]
        assert filed == "body text"
        audit = SendAudit.objects.get(action="issue_create_judgment")
        assert "issues/1" in audit.payload_summary
        assert "different probe" in audit.payload_summary
        assert "issues/2" in audit.payload_summary
        assert "unrelated lane" in audit.payload_summary

    def test_an_empty_backlog_does_not_publish_an_audit(self) -> None:
        host = _FakeHost({})
        outcome = create_or_extend(
            host=host, draft=IssueDraft(repo=_REPO, title="first ticket", body="body"), decisions=[]
        )
        assert outcome.kind == "created_new"
        assert host.creates[0]["body"] == "body"
        assert "0 candidates judged" in SendAudit.objects.get(action="issue_create_judgment").payload_summary

    def test_a_gitlab_nit_issue_forwards_discussion_resolution_fields(self) -> None:
        host = _FakeHost({})

        outcome = create_or_extend(
            host=host,
            draft=IssueDraft(
                repo=_REPO,
                title="NIT follow-up",
                body="Review the inline points.",
                labels=("nit", "backend"),
                merge_request_to_resolve_discussions_of=42,
                discussion_to_resolve="discussion-7",
            ),
            decisions=[],
        )

        assert outcome.kind == "created_new"
        assert host.creates[0]["merge_request_to_resolve_discussions_of"] == 42
        assert host.creates[0]["discussion_to_resolve"] == "discussion-7"

    def test_audit_records_each_live_candidate_reason_and_ignores_stale_urls(self) -> None:
        host = self._landscape()
        fitting = "https://gitlab.com/acme/widgets/-/issues/1"
        outcome = create_or_extend(
            host=host,
            draft=IssueDraft(repo=_REPO, title="same thing", body="body"),
            decisions=[
                CreateDecision(candidate_url=fitting, fits=True, reason="same request"),
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/2", reason="different"),
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/99", reason="stale"),
            ],
        )
        assert outcome.kind == "extended_existing"
        summary = SendAudit.objects.get(action="issue_create_judgment").payload_summary
        assert "2 candidates judged" in summary
        assert f"{fitting} fits: same request" in summary
        assert "issues/99" not in summary

    def test_stale_fitting_decision_cannot_redirect_a_live_backlog_create(self) -> None:
        host = self._landscape()
        outcome = create_or_extend(
            host=host,
            draft=IssueDraft(repo=_REPO, title="new topic", body="body"),
            decisions=[
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/1", reason="different"),
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/2", reason="unrelated"),
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/99", fits=True),
            ],
        )
        assert outcome.kind == "created_new"
        assert len(host.creates) == 1
        assert host.updates == []

    def test_open_fit_outside_closest_set_refuses_create(self) -> None:
        urls = [f"https://gitlab.com/acme/widgets/-/issues/{number:02}" for number in range(1, 23)]
        host = _FakeHost({url: _issue(url, title="unrelated") for url in urls})
        decisions = [CreateDecision(candidate_url=url, reason="different") for url in urls[:20]]
        decisions.append(CreateDecision(candidate_url=urls[21], fits=True))

        with pytest.raises(ValueError, match="outside the judged set"):
            create_or_extend(
                host=host,
                draft=IssueDraft(repo=_REPO, title="new topic", body="new request"),
                decisions=decisions,
                snapshot_urls=urls[:20],
            )

        assert host.mutations == 0
        assert SendAudit.objects.count() == 0

    def test_an_unjudged_open_candidate_refuses_the_create(self) -> None:
        """Skipping the landscape pass is the failure mode; silence is not a rejection."""
        host = self._landscape()
        with pytest.raises(ValueError, match="unjudged"):
            create_or_extend(
                host=host,
                draft=IssueDraft(repo=_REPO, title="new thing", body="body"),
                decisions=[
                    CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/1", reason="different")
                ],
            )
        assert host.mutations == 0
        assert SendAudit.objects.count() == 0

    def test_a_rejection_without_a_reason_refuses_the_create(self) -> None:
        host = self._landscape()
        with pytest.raises(ValueError, match="reason"):
            create_or_extend(
                host=host,
                draft=IssueDraft(repo=_REPO, title="new thing", body="body"),
                decisions=[
                    CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/1", reason="  "),
                    CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/2", reason="unrelated"),
                ],
            )
        assert host.mutations == 0
        assert SendAudit.objects.count() == 0

    def test_a_fitting_external_ticket_blocks_both_the_edit_and_the_duplicate(self) -> None:
        external = "https://gitlab.com/acme/widgets/-/issues/1"
        host = self._landscape()
        host.issues[external]["author"] = {"username": "someone.else"}
        outcome = create_or_extend(
            host=host,
            draft=IssueDraft(repo=_REPO, title="same thing", body="body"),
            decisions=[
                CreateDecision(candidate_url=external, fits=True),
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/2", reason="unrelated"),
            ],
        )
        assert outcome.kind == "external_conflict"
        assert outcome.issue_url == external
        assert host.mutations == 0, "an external match must not be edited AND must not be duplicated"
        assert "external_conflict" in SendAudit.objects.get(action="issue_create_judgment").payload_summary

    def test_a_closed_ticket_is_not_a_candidate_and_is_never_reopened(self) -> None:
        closed = "https://gitlab.com/acme/widgets/-/issues/3"
        host = self._landscape()
        host.issues[closed] = _issue(closed, title="flaky deploy probe", state="closed")
        outcome = create_or_extend(
            host=host,
            draft=IssueDraft(repo=_REPO, title="flaky deploy probe", body="body"),
            decisions=[
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/1", reason="a"),
                CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/2", reason="b"),
            ],
        )
        assert outcome.kind == "created_new"
        assert closed not in [url for url, _ in host.updates]

    def test_a_landscape_that_grew_since_the_decisions_were_made_is_stale(self) -> None:
        host = self._landscape()
        decisions = [
            CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/1", reason="a"),
            CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/2", reason="b"),
        ]
        new_url = "https://gitlab.com/acme/widgets/-/issues/9"
        host.issues[new_url] = _issue(new_url, title="filed a second ago")
        outcome = create_or_extend(
            host=host,
            draft=IssueDraft(repo=_REPO, title="new thing", body="body"),
            decisions=decisions,
            snapshot_urls=("https://gitlab.com/acme/widgets/-/issues/1", "https://gitlab.com/acme/widgets/-/issues/2"),
        )
        assert outcome.kind == "stale_snapshot"
        assert new_url in outcome.unjudged
        assert host.mutations == 0
        assert SendAudit.objects.count() == 0

    def test_a_rejection_reason_never_reaches_the_forge_write(self) -> None:
        self._scrub.stop()
        host = self._landscape()
        with patch("teatree.core.issue_hygiene.route_forge_write", return_value="REDACTED") as scrub:
            outcome = create_or_extend(
                host=host,
                draft=IssueDraft(repo=_REPO, title="new thing", body="body text"),
                decisions=[
                    CreateDecision(
                        candidate_url="https://gitlab.com/acme/widgets/-/issues/1", reason="secret codename"
                    ),
                    CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/2", reason="unrelated"),
                ],
            )
        self._scrub.start()
        assert outcome.kind == "created_new"
        assert scrub.called
        filed = host.creates[0]["body"]
        assert "secret codename" not in filed, "an unscrubbed rejection reason must never reach the forge"
        assert filed == "REDACTED"
        assert all("secret codename" not in call.kwargs["text"] for call in scrub.call_args_list)
        assert "secret codename" in SendAudit.objects.get(action="issue_create_judgment").payload_summary

    def test_a_forge_create_error_is_raised_not_reported_as_created_new(self) -> None:
        """An unresolvable-project error dict must not be reported as a filed issue with no URL."""
        host = self._landscape()
        with (
            patch.object(host, "create_issue", return_value={"error": "404 Project Not Found"}),
            pytest.raises(IssueWriteConflictError, match="404 Project Not Found"),
        ):
            create_or_extend(
                host=host,
                draft=IssueDraft(repo=_REPO, title="new thing", body="body"),
                decisions=[
                    CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/1", reason="a"),
                    CreateDecision(candidate_url="https://gitlab.com/acme/widgets/-/issues/2", reason="b"),
                ],
            )
        assert SendAudit.objects.count() == 0, "a write the forge refused must leave no judgment record"


class TestSweepCountsWhatItFiles(_HygieneTestCase):
    def test_a_newly_filed_ticket_is_recorded_against_the_sweep_run(self) -> None:
        run = TicketSweepRun.objects.begin(source="interactive")
        host = _FakeHost()

        outcome = create_or_extend(
            host=host,
            draft=IssueDraft(repo=_REPO, title="t", body="b"),
            decisions=[],
            sweep_run_id=run.run_id,
        )

        run.refresh_from_db()
        assert outcome.kind == "created_new"
        assert run.changed_urls == [outcome.issue_url]


class TestMarkerJudgedCreate(TestCase):
    """A deterministic filer still pays the landscape pass — it just judges mechanically.

    A retro filer or a dream reconciler has a stable fingerprint marker, so it needs no
    agent to read the backlog. What it must NOT get is a licence to skip the backlog:
    :func:`create_or_extend_by_marker` judges every open ticket from ONE fresh listing,
    which is also why it cannot race itself into an ``unjudged`` refusal the way a caller
    listing separately would.
    """

    def test_an_empty_marker_is_refused_before_any_write(self) -> None:
        candidate = "https://gitlab.com/acme/widgets/-/issues/9"
        host = _FakeHost({candidate: _issue(candidate, body="anything")})
        with _no_scrub(), pytest.raises(ValueError, match="marker"):
            create_or_extend_by_marker(host=host, draft=IssueDraft(repo=_REPO, title="t", body="b"), marker="  ")
        assert host.mutations == 0

    def test_a_marked_ticket_is_extended_never_duplicated(self) -> None:
        marked = "https://gitlab.com/acme/widgets/-/issues/9"
        host = _FakeHost({marked: _issue(marked, body="body\n\n<!-- fp: abc -->")})
        with _no_scrub():
            outcome = create_or_extend_by_marker(
                host=host, draft=IssueDraft(repo=_REPO, title="t", body="the request"), marker="<!-- fp: abc -->"
            )
        assert outcome.kind == "extended_existing"
        assert outcome.issue_url == marked
        assert host.creates == []
        assert (
            f"{marked} fits: marker <!-- fp: abc --> found"
            in SendAudit.objects.get(action="issue_create_judgment").payload_summary
        )

    def test_an_unmarked_backlog_files_once_and_logs_every_rejection(self) -> None:
        other = "https://gitlab.com/acme/widgets/-/issues/9"
        host = _FakeHost({other: _issue(other, body="unrelated")})
        with _no_scrub():
            outcome = create_or_extend_by_marker(
                host=host, draft=IssueDraft(repo=_REPO, title="t", body="b"), marker="<!-- fp: abc -->"
            )
        assert outcome.kind == "created_new"
        assert len(host.creates) == 1
        assert host.creates[0]["body"] == "b"
        assert (
            f"{other} rejected: marker <!-- fp: abc --> missing"
            in SendAudit.objects.get(action="issue_create_judgment").payload_summary
        )

    def test_marker_filer_still_judges_every_open_ticket_beyond_manual_cap(self) -> None:
        urls = [f"https://gitlab.com/acme/widgets/-/issues/{number}" for number in range(1, 23)]
        host = _FakeHost({url: _issue(url, body="unrelated") for url in urls})

        with _no_scrub():
            outcome = create_or_extend_by_marker(
                host=host, draft=IssueDraft(repo=_REPO, title="t", body="b"), marker="<!-- fp: abc -->"
            )

        assert outcome.kind == "created_new"
        assert "22 candidates judged" in SendAudit.objects.get(action="issue_create_judgment").payload_summary

    def test_an_empty_backlog_logs_the_check_without_publishing_it(self) -> None:
        host = _FakeHost()
        with _no_scrub():
            create_or_extend_by_marker(
                host=host, draft=IssueDraft(repo=_REPO, title="t", body="b"), marker="<!-- fp: abc -->"
            )
        assert host.creates[0]["body"] == "b"
        assert "0 candidates judged" in SendAudit.objects.get(action="issue_create_judgment").payload_summary

    def test_a_closed_marked_ticket_is_not_reused(self) -> None:
        closed = "https://gitlab.com/acme/widgets/-/issues/9"
        host = _FakeHost({closed: _issue(closed, body="<!-- fp: abc -->", state="closed")})
        with _no_scrub():
            outcome = create_or_extend_by_marker(
                host=host, draft=IssueDraft(repo=_REPO, title="t", body="b"), marker="<!-- fp: abc -->"
            )
        assert outcome.kind == "created_new"

    def test_a_marked_ticket_someone_else_filed_is_a_conflict_not_a_duplicate(self) -> None:
        theirs = "https://gitlab.com/acme/widgets/-/issues/9"
        host = _FakeHost({theirs: _issue(theirs, body="<!-- fp: abc -->", author="a.colleague")})
        with _no_scrub():
            outcome = create_or_extend_by_marker(
                host=host, draft=IssueDraft(repo=_REPO, title="t", body="b"), marker="<!-- fp: abc -->"
            )
        assert outcome.kind == "external_conflict"
        assert host.creates == []
        assert host.updates == []

    def test_a_second_identical_file_appends_nothing_new(self) -> None:
        marked = "https://gitlab.com/acme/widgets/-/issues/9"
        host = _FakeHost({marked: _issue(marked, body="<!-- fp: abc -->")})
        draft = IssueDraft(repo=_REPO, title="t", body="the request")
        with _no_scrub():
            create_or_extend_by_marker(host=host, draft=draft, marker="<!-- fp: abc -->")
            create_or_extend_by_marker(host=host, draft=draft, marker="<!-- fp: abc -->")
        assert len(host.updates) == 1


class _ClosingHost(_FakeHost):
    """A forge that records the close reason it was handed and reports back the one it landed."""

    def __init__(
        self, issues: dict[str, dict[str, Any]], *, landed: str = "", closing_merges: dict[int, bool] | None = None
    ):
        super().__init__(issues)
        self.closes: list[tuple[str, IssueCloseReason]] = []
        self.landed = landed
        self.closing_merges = closing_merges or {}

    def close_issue(self, *, issue_url: str, reason: IssueCloseReason, comment: str = "") -> dict[str, Any]:
        self.closes.append((issue_url, reason))
        return {"state": "closed", "state_reason": self.landed or reason.value}

    def list_issue_related_prs(self, *, issue_url: str) -> list[dict[str, Any]]:
        return [
            {"url": f"https://gitlab.com/{_REPO}/-/merge_requests/{pr_id}", "state": "merged", "closes": closes}
            for pr_id, closes in self.closing_merges.items()
        ]


def _close(host: _ClosingHost, reason: IssueCloseReason) -> None:
    with _no_scrub():
        close_with_rationale(host=host, issue_url=_ISSUE, close=IssueClose("why", reason))


def _ticket_on_the_issue(state: str) -> Ticket:
    return Ticket.objects.create(overlay="acme", issue_url=_ISSUE, state=state)


class TestACloseThatDefersWorkNeedsTheOpenObligationThatCarriesIt(TestCase):
    def _close_saying(self, rationale: str, host: _ClosingHost) -> None:
        with _no_scrub(), patch.dict(gate_registry._REGISTRY):
            gate_registry.register_resolver(gate_registry.OPEN_OBLIGATION, lambda pk: pk == 12)
            close_with_rationale(host=host, issue_url=_ISSUE, close=IssueClose(rationale, IssueCloseReason.NOT_PLANNED))

    def test_a_rationale_that_says_follow_up_is_refused_and_nothing_is_written(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)})

        with pytest.raises(DeferralRefusedError, match="stays open: the text says 'follow-up'"):
            self._close_saying("Closed: a follow-up redoes it.", host)

        assert (host.updates, host.closes) == ([], [])

    def test_the_same_rationale_citing_an_open_obligation_closes_the_issue(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)})

        self._close_saying("Closed: a follow-up redoes it, tracked as obligation:12.", host)

        assert host.closes == [(_ISSUE, IssueCloseReason.NOT_PLANNED)]


class TestACloseCarriesAClosedSetReason(TestCase):
    def test_a_not_planned_close_needs_no_delivery_and_hands_the_reason_to_the_forge(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)})

        _close(host, IssueCloseReason.NOT_PLANNED)

        assert host.closes == [(_ISSUE, IssueCloseReason.NOT_PLANNED)]

    def test_a_completed_close_with_nothing_delivered_is_refused_and_writes_nothing(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)})
        _ticket_on_the_issue(Ticket.State.PR_OPENED)

        with pytest.raises(IssueWriteConflictError, match=r"stays open: ticket .* is already pr_opened"):
            _close(host, IssueCloseReason.COMPLETED)

        assert (host.updates, host.closes) == ([], [])

    def test_a_completed_close_behind_a_delivered_author_ticket_goes_through(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)})
        _ticket_on_the_issue(Ticket.State.DELIVERED)

        _close(host, IssueCloseReason.COMPLETED)

        assert host.closes == [(_ISSUE, IssueCloseReason.COMPLETED)]

    def test_a_merged_ticket_alone_is_not_delivery(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)})
        _ticket_on_the_issue(Ticket.State.MERGED)

        with pytest.raises(IssueWriteConflictError):
            _close(host, IssueCloseReason.COMPLETED)

    def test_a_completed_close_behind_a_merged_pull_request_with_a_closing_keyword_goes_through(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)}, closing_merges={4: True})
        ticket = _ticket_on_the_issue(Ticket.State.MERGED)
        PullRequest.objects.create(
            ticket=ticket,
            overlay="acme",
            url="https://gitlab.com/acme/widgets/-/merge_requests/4",
            repo=_REPO,
            iid="4",
            state=PullRequest.State.MERGED,
        )

        _close(host, IssueCloseReason.COMPLETED)

        assert host.closes == [(_ISSUE, IssueCloseReason.COMPLETED)]

    def test_a_merged_pull_request_that_only_relates_to_the_issue_is_not_delivery(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)}, closing_merges={4: False})
        ticket = _ticket_on_the_issue(Ticket.State.MERGED)
        PullRequest.objects.create(
            ticket=ticket,
            overlay="acme",
            url="https://gitlab.com/acme/widgets/-/merge_requests/4",
            repo=_REPO,
            iid="4",
            state=PullRequest.State.MERGED,
        )

        with pytest.raises(IssueWriteConflictError):
            _close(host, IssueCloseReason.COMPLETED)

    def test_a_forge_that_lands_another_reason_than_the_one_asked_for_is_reported(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)}, landed="not_planned")
        _ticket_on_the_issue(Ticket.State.DELIVERED)

        with pytest.raises(IssueWriteConflictError, match="not_planned"):
            _close(host, IssueCloseReason.COMPLETED)


class _SeamHost:
    forge = "gitlab"

    def __init__(self) -> None:
        self.comments: list[tuple[str, str]] = []
        self.updated: list[tuple[str, int, str]] = []
        self.labelled: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []

    def post_issue_comment(self, *, issue_url: str, body: str) -> dict[str, Any]:
        self.comments.append((issue_url, body))
        return {"id": 41}

    def update_issue_comment(self, *, issue_url: str, comment_id: int, body: str) -> dict[str, Any]:
        self.updated.append((issue_url, comment_id, body))
        return {"body": body}

    def edit_issue_labels(self, *, issue_url: str, add: tuple[str, ...], remove: tuple[str, ...]) -> dict[str, Any]:
        self.labelled.append((issue_url, add, remove))
        return {}

    def repo_for_issue_url(self, issue_url: str) -> str:
        return _REPO


def _seam(**outcome: Any) -> Any:
    return patch("teatree.core.issue_hygiene.route_forge_write", **outcome)


class TestWriteIssueCommentGoesThroughTheForgeWriteSeam(TestCase):
    """The comment a caller writes is the text the shared seam returned, posted or updated, never the raw one."""

    def test_a_new_comment_posts_the_text_the_seam_returned(self) -> None:
        host = _SeamHost()
        with _seam(return_value="SCRUBBED") as scrub:
            written = write_issue_comment(host=host, issue_url=_ISSUE, body="raw", action="evidence")

        assert (host.comments, host.updated, written) == ([(_ISSUE, "SCRUBBED")], [], {"id": 41})
        assert scrub.call_args.kwargs == {
            "forge": "gitlab",
            "repo": _REPO,
            "text": "raw",
            "action": "evidence",
            "target": _ISSUE,
        }

    def test_a_named_comment_is_updated_with_the_scrubbed_text_and_no_second_comment_is_posted(self) -> None:
        host = _SeamHost()
        with _seam(return_value="SCRUBBED"):
            write_issue_comment(host=host, issue_url=_ISSUE, body="raw", action="evidence", comment_id=9)

        assert (host.comments, host.updated) == ([], [(_ISSUE, 9, "SCRUBBED")])

    def test_text_the_seam_refuses_is_neither_posted_nor_updated(self) -> None:
        host = _SeamHost()
        for comment_id in (None, 9):
            with _seam(side_effect=OutboundBlockedError("refused")), pytest.raises(OutboundBlockedError):
                write_issue_comment(host=host, issue_url=_ISSUE, body="raw", action="evidence", comment_id=comment_id)

        assert (host.comments, host.updated) == ([], [])


class TestLabelIssueGoesThroughTheForgeWriteSeam(TestCase):
    def test_the_labels_are_scrubbed_as_text_then_added_to_the_issue(self) -> None:
        host = _SeamHost()
        with _seam(side_effect=lambda **kw: kw["text"]) as scrub:
            label_issue(host=host, issue_url=_ISSUE, add=("needs-info", "backend"), action="triage_label")

        assert host.labelled == [(_ISSUE, ("needs-info", "backend"), ())]
        assert scrub.call_args.kwargs == {
            "forge": "gitlab",
            "repo": _REPO,
            "text": "needs-info, backend",
            "action": "triage_label",
            "target": _ISSUE,
        }

    def test_labels_the_seam_refuses_are_not_added(self) -> None:
        host = _SeamHost()
        with _seam(side_effect=OutboundBlockedError("refused")), pytest.raises(OutboundBlockedError):
            label_issue(host=host, issue_url=_ISSUE, add=("needs-info",), action="triage_label")

        assert host.labelled == []

    def test_labels_the_seam_rewrites_are_not_added_either(self) -> None:
        host = _SeamHost()
        with _seam(return_value="[redacted]"), pytest.raises(OutboundBlockedError, match="changed by the forge write"):
            label_issue(host=host, issue_url=_ISSUE, add=("customer-name",), action="triage_label")

        assert host.labelled == []
