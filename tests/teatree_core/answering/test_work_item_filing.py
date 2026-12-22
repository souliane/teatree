"""An owner request becomes a REAL forge issue, or it becomes a stated refusal.

The failure this module pins: the answering phase drafted a reply, the reply
promised "tracking as ticket N", and N was a row with no ``issue_url`` that
intake — which discovers work from the forge — could never see. Fifty such rows
accumulated, each the only surviving record of one owner request.

So the filer's contract is: file (or attach to) something intake CAN find, dedupe
so a retry never forks a second issue, route every outbound byte through the
public-repo leak gate, and fail LOUD rather than return a quiet nothing that a
caller reads as "there was nothing to file".
"""

from dataclasses import dataclass, field
from typing import cast

import pytest

from teatree.core.answering.work_item_filing import UnknownForgeError, WorkItemFilingError, file_work_item
from teatree.core.models import Session, Task, ThreadBinding, Ticket
from teatree.core.send_proxy import OutboundBlockedError
from teatree.types import RawAPIDict
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL
from tests._send_gate import allow_github_repos

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = [pytest.mark.django_db]

_REPO = "souliane/teatree"
_Refused = OutboundBlockedError("leak in outbound text")
_ANCHOR = f"{SYNTHETIC_LOOP_UMBRELLA_URL}#slack=D-owner/1.0/dm"


@pytest.fixture(autouse=True)
def _allow_filing_repo() -> None:
    allow_github_repos(_REPO)


@dataclass
class RecordingHost:
    """In-memory ``CodeHostBackend`` recording every issue it is asked to file."""

    created: list[dict] = field(default_factory=list)
    open_issues: list[RawAPIDict] = field(default_factory=list)
    next_number: int = 7000
    forge: str = "github"

    def create_issue(self, *, repo: str, title: str, body: str, labels: list[str] | None = None) -> RawAPIDict:
        self.created.append({"repo": repo, "title": title, "body": body, "labels": list(labels or [])})
        url = f"https://github.com/{repo}/issues/{self.next_number}"
        self.next_number += 1
        raw: RawAPIDict = {"html_url": url, "body": body}
        self.open_issues.append(raw)
        return raw

    def search_open_issues(self, *, repo: str, query: str) -> list[RawAPIDict]:
        _ = repo
        return [raw for raw in self.open_issues if query in str(raw.get("body") or "")]


_ADMINS_WORDS = {"title": "the slow nightly export", "body": "the slow nightly export must never recur"}


def _in_repo(title: str, body: str) -> str:
    _ = (title, body)
    return _REPO


def _conversation_ticket(**extra_slack: object) -> Ticket:
    slack: dict = {
        "channel": "D-owner",
        "slack_ts": "1.0",
        "question": "the slow nightly export must never recur",
        "fingerprint": "fp-export",
        "intent": "instruction",
        "work_summary": "detect the slow nightly export and prevent recurrence",
    }
    slack.update(extra_slack)
    return Ticket.objects.create(
        issue_url=_ANCHOR,
        overlay="t3-teatree",
        short_description="detect the slow nightly export and prevent recurrence",
        extra={"slack_answer": slack},
    )


def _answering(ticket: Ticket) -> Task:
    Task.objects.filter(ticket=ticket, phase="answering").update(status=Task.Status.FAILED)
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="answering")


def _blocked_write(*, forge: str, repo: str, text: str, action: str, target: str) -> str:
    _ = (forge, repo, text, action, target)
    raise _Refused


class TestANewRequestBecomesAnAdmissibleIssue:
    """The primary path — the owner's request lands somewhere intake can find it."""

    def test_the_issue_is_filed_and_its_ticket_is_admissible(self) -> None:
        host = RecordingHost()

        filed = file_work_item(
            _answering(_conversation_ticket()),
            {"title": "Detect the slow nightly export", "body": "Alert when the export is slow."},
            host=host,
            repo_for=_in_repo,
        )

        assert filed is not None
        assert filed.url.startswith(f"https://github.com/{_REPO}/issues/")
        work = Ticket.objects.get(issue_url=filed.url)
        assert work.is_admissible(), "the filed row is still not something intake could discover"
        assert work.short_description == "Detect the slow nightly export"

    def test_work_ticket_inherits_the_conversation_requester(self) -> None:
        conversation = _conversation_ticket()
        conversation.record_requester("slack:U-operator")
        filed = file_work_item(
            _answering(conversation),
            {"title": "Detect the slow export", "body": "Alert when it is slow."},
            host=RecordingHost(),
            repo_for=_in_repo,
        )
        assert filed is not None
        assert Ticket.objects.get(issue_url=filed.url).requested_by == "slack:U-operator"

    def test_existing_work_ticket_keeps_its_first_requester(self) -> None:
        conversation = _conversation_ticket()
        conversation.record_requester("slack:U-operator")
        url = "https://github.com/souliane/teatree/issues/12"
        Ticket.objects.create(issue_url=url, requested_by="github:alice")
        file_work_item(_answering(conversation), {"existing_issue_url": url}, host=RecordingHost(), repo_for=_in_repo)
        assert Ticket.objects.get(issue_url=url).requested_by == "github:alice"

    @pytest.mark.parametrize("forge", ["github", "gitlab"])
    def test_issue_write_uses_the_hosts_forge(self, monkeypatch: pytest.MonkeyPatch, forge: str) -> None:
        routed_forges: list[str] = []

        def route(*, forge: str, repo: str, text: str, action: str, target: str) -> str:
            _ = (repo, action, target)
            routed_forges.append(forge)
            return text

        monkeypatch.setattr("teatree.core.answering.work_item_filing.route_forge_write", route)
        file_work_item(
            _answering(_conversation_ticket()),
            {"title": "t", "body": "b"},
            host=RecordingHost(forge=forge),
            repo_for=_in_repo,
        )

        assert routed_forges == [forge, forge]

    @pytest.mark.parametrize("forge", ["", "forgejo"])
    def test_an_unknown_host_forge_refuses_before_the_send(self, monkeypatch: pytest.MonkeyPatch, forge: str) -> None:
        host = RecordingHost(forge=forge)

        def unexpected_write(**_kwargs: object) -> str:
            pytest.fail("an unknown forge reached the outbound send")

        monkeypatch.setattr("teatree.core.answering.work_item_filing.route_forge_write", unexpected_write)
        with pytest.raises(UnknownForgeError, match=f"forge for {_REPO} could not be determined"):
            file_work_item(
                _answering(_conversation_ticket()), {"title": "t", "body": "b"}, host=host, repo_for=_in_repo
            )

        assert host.created == []

    def test_an_unknown_host_forge_does_not_attach_a_fingerprint_match(self) -> None:
        host = RecordingHost(forge="")
        matching_url = f"https://github.com/{_REPO}/issues/99"
        host.open_issues.append({"html_url": matching_url, "body": "<!-- slack-request-fingerprint:fp-export -->"})
        ticket = _conversation_ticket()

        with pytest.raises(UnknownForgeError, match=f"forge for {_REPO} could not be determined"):
            file_work_item(_answering(ticket), {"title": "t", "body": "b"}, host=host, repo_for=_in_repo)

        assert not Ticket.objects.filter(issue_url=matching_url).exists()
        ticket.refresh_from_db()
        assert "work_issue_url" not in ticket.extra["slack_answer"]

    @pytest.mark.parametrize("forge", [None, 17])
    def test_a_non_string_host_forge_is_a_filing_refusal(self, forge: object) -> None:
        host = RecordingHost(forge=cast("str", forge))

        with pytest.raises(UnknownForgeError, match=f"forge for {_REPO} could not be determined"):
            file_work_item(
                _answering(_conversation_ticket()), {"title": "t", "body": "b"}, host=host, repo_for=_in_repo
            )

        assert host.created == []

    @pytest.mark.parametrize("asker", [{}, {"asker_level": "colleague"}, {"asker_level": "unknown"}])
    def test_an_issue_no_admin_ordered_is_withheld_behind_needs_triage(self, asker: dict[str, str]) -> None:
        host = RecordingHost()

        file_work_item(_answering(_conversation_ticket(**asker)), _ADMINS_WORDS, host=host, repo_for=_in_repo)

        assert host.created[0]["labels"] == ["needs-triage"]

    def test_an_issue_in_the_admins_own_words_carries_no_label(self) -> None:
        host = RecordingHost()

        file_work_item(
            _answering(_conversation_ticket(asker_level="admin")), _ADMINS_WORDS, host=host, repo_for=_in_repo
        )

        assert host.created[0]["labels"] == []

    def test_an_admins_request_reworded_by_the_agent_keeps_needs_triage(self) -> None:
        host = RecordingHost()

        file_work_item(
            _answering(_conversation_ticket(asker_level="admin")),
            {"title": "Detect the slow nightly export", "body": "Alert when the export is slow."},
            host=host,
            repo_for=_in_repo,
        )

        assert host.created[0]["labels"] == ["needs-triage"]

    def test_the_conversation_row_records_where_the_work_went(self) -> None:
        ticket = _conversation_ticket()
        ThreadBinding.bind(ticket=ticket, channel="D-owner", thread_ts="1.0")

        filed = file_work_item(
            _answering(ticket),
            {"title": "Detect the slow nightly export", "body": "Alert when the export is slow."},
            host=RecordingHost(),
            repo_for=_in_repo,
        )

        assert filed is not None
        ticket.refresh_from_db()
        assert ticket.extra["slack_answer"]["work_issue_url"] == filed.url
        assert ThreadBinding.objects.get(channel="D-owner", thread_ts="1.0").ticket.issue_url == filed.url


class TestARetryNeverForksASecondIssue:
    """Idempotency — a re-run of a recorded run must attach, never re-file."""

    def test_the_recorded_url_short_circuits_before_any_forge_read(self) -> None:
        ticket = _conversation_ticket(work_issue_url="https://github.com/souliane/teatree/issues/4242")
        host = RecordingHost()

        filed = file_work_item(_answering(ticket), {"title": "t", "body": "b"}, host=host, repo_for=_in_repo)

        assert filed is not None
        assert filed.url == "https://github.com/souliane/teatree/issues/4242"
        assert host.created == [], "a second issue was filed for a request already tracked"

    def test_the_forge_fingerprint_marker_dedupes_an_unrecorded_refile(self) -> None:
        """A crash between the forge write and the DB stamp must not fork a second issue."""
        host = RecordingHost()
        ticket = _conversation_ticket()
        first = file_work_item(_answering(ticket), {"title": "t", "body": "b"}, host=host, repo_for=_in_repo)
        ticket.refresh_from_db()
        ticket.extra["slack_answer"].pop("work_issue_url")
        ticket.save(update_fields=["extra"])

        second = file_work_item(_answering(ticket), {"title": "t", "body": "b"}, host=host, repo_for=_in_repo)

        assert first is not None
        assert second is not None
        assert second.url == first.url
        assert len(host.created) == 1, "the fingerprint marker did not dedupe a re-file"

    def test_a_refused_first_attempt_reuses_a_sibling_fingerprint_hit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ticket = _conversation_ticket()
        stored = Ticket.objects.create(issue_url="https://gitlab.com/acme/app/-/work_items/256")
        host = RecordingHost(forge="gitlab")
        monkeypatch.setattr("teatree.core.answering.work_item_filing.route_forge_write", _blocked_write)

        first = file_work_item(
            _answering(ticket), {"title": "Track request", "body": "Details"}, host=host, repo_for=_in_repo
        )
        ticket.refresh_from_db()
        assert first is not None
        assert first.withheld
        assert "work_issue_url" not in ticket.extra["slack_answer"]

        hit = "https://gitlab.com/acme/app/-/issues/256"
        host.open_issues.append({"web_url": hit, "body": "<!-- slack-request-fingerprint:fp-export -->"})
        second = file_work_item(
            _answering(ticket), {"title": "Track request", "body": "Details"}, host=host, repo_for=_in_repo
        )

        assert second is not None
        assert second.url == hit
        assert Ticket.objects.count() == 2
        assert Ticket.objects.get(pk=stored.pk).issue_url.endswith("/work_items/256")
        assert host.created == []

    def test_a_recorded_sibling_url_reuses_the_stored_ticket(self) -> None:
        stored = Ticket.objects.create(issue_url="https://gitlab.com/acme/app/-/work_items/256")
        recorded = "https://gitlab.com/acme/app/-/issues/256"
        ticket = _conversation_ticket(work_issue_url=recorded)
        ThreadBinding.bind(ticket=ticket, channel="D-owner", thread_ts="1.0")

        filed = file_work_item(_answering(ticket), {"title": "ignored"}, host=RecordingHost(), repo_for=_in_repo)

        assert filed is not None
        assert filed.url == recorded
        assert Ticket.objects.count() == 2
        assert ThreadBinding.objects.get(channel="D-owner", thread_ts="1.0").ticket_id == stored.pk


class TestAttachingToAnExistingBacklogIssue:
    """Reuse-before-file — the agent may name a host issue instead of minting a near-duplicate."""

    def test_an_existing_issue_is_attached_not_refiled(self) -> None:
        host = RecordingHost()

        filed = file_work_item(
            _answering(_conversation_ticket()),
            {"existing_issue_url": "https://github.com/souliane/teatree/issues/4526"},
            host=host,
            repo_for=_in_repo,
        )

        assert filed is not None
        assert filed.url == "https://github.com/souliane/teatree/issues/4526"
        assert host.created == []
        assert Ticket.objects.filter(issue_url=filed.url).exists()

    def test_a_non_forge_reference_is_refused_rather_than_recorded(self) -> None:
        """A bare number or a made-up ref would record a promise nothing can resolve."""
        with pytest.raises(WorkItemFilingError):
            file_work_item(
                _answering(_conversation_ticket()),
                {"existing_issue_url": "4526"},
                host=RecordingHost(),
                repo_for=_in_repo,
            )


class TestSiblingSpellingsOfOneIssue:
    @pytest.mark.parametrize(("stored_kind", "given_kind"), [("issues", "work_items"), ("work_items", "issues")])
    def test_attach_reuses_the_ticket_and_rebinds_the_thread(self, stored_kind: str, given_kind: str) -> None:
        stored = Ticket.objects.create(issue_url=f"https://gitlab.com/acme/app/-/{stored_kind}/256")
        ticket = _conversation_ticket()
        ThreadBinding.bind(ticket=ticket, channel="D-owner", thread_ts="1.0")
        given = f"https://gitlab.com/acme/app/-/{given_kind}/256"

        filed = file_work_item(
            _answering(ticket), {"existing_issue_url": given}, host=RecordingHost(), repo_for=_in_repo
        )

        assert filed is not None
        assert filed.url == given
        assert Ticket.objects.count() == 2
        assert ThreadBinding.objects.get(channel="D-owner", thread_ts="1.0").ticket_id == stored.pk

    def test_a_new_work_item_in_another_repo_creates_one_ticket(self) -> None:
        Ticket.objects.create(issue_url="https://gitlab.com/acme/app/-/issues/256")
        ticket = _conversation_ticket()
        given = "https://gitlab.com/acme/other/-/work_items/256"

        filed = file_work_item(
            _answering(ticket), {"existing_issue_url": given}, host=RecordingHost(), repo_for=_in_repo
        )

        assert filed is not None
        assert filed.url == given
        assert Ticket.objects.count() == 3
        created = Ticket.objects.get(issue_url=given)
        assert (created.overlay, created.role, created.short_description) == (
            ticket.overlay,
            Ticket.Role.AUTHOR,
            ticket.short_description,
        )


class TestNothingLeaksAndNothingFailsQuietly:
    """The safety half — the leak gate holds, and a failure is never a silent empty."""

    def test_a_refused_body_withholds_the_issue_instead_of_filing_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.answering.work_item_filing.route_forge_write", _blocked_write)
        host = RecordingHost()

        filed = file_work_item(
            _answering(_conversation_ticket()), {"title": "t", "body": "b"}, host=host, repo_for=_in_repo
        )

        assert filed is not None
        assert filed.withheld
        assert filed.url == ""
        assert filed.withheld_reason
        assert host.created == [], "a body the leak gate refused was filed anyway"

    def test_a_declared_non_work_reply_files_nothing_and_says_so(self) -> None:
        host = RecordingHost()

        filed = file_work_item(
            _answering(_conversation_ticket()),
            {"no_work_reason": "answered from recorded state; nothing to build"},
            host=host,
            repo_for=_in_repo,
        )

        assert filed is None
        assert host.created == []

    def test_an_empty_envelope_raises_rather_than_returning_nothing(self) -> None:
        """A quiet ``None`` here is indistinguishable from "no work needed" — the exact silent drop."""
        with pytest.raises(WorkItemFilingError):
            file_work_item(_answering(_conversation_ticket()), {}, host=RecordingHost(), repo_for=_in_repo)
