"""The GitLab assigned-issue sync intake — ``fetch_assigned_issues``.

Covers the two obligations of the intake: it classifies ``Ticket.kind`` at create
time, and it reconciles an already-tracked issue against upstream truth so a
row created before a field existed still ends up carrying it.

``fetch_assigned_issues`` is the primary real-defect intake — a board issue
carrying a ``bug`` label (or a ``fix …`` title) must be created as FIX, not
FEATURE. Classification is create-only, so a mis-classified sync ticket can never
be reclassified: S2 would stay blind and the fix-record DoD gate would never fire.
"""

from unittest.mock import MagicMock

import httpx
from django.test import TestCase

from teatree.agents.decision import Kind
from teatree.backends.gitlab.api import ProjectInfo
from teatree.backends.gitlab.sync_issues import fetch_assigned_issues, fetch_issue_labels
from teatree.core.admission_priority import admission_claim_order
from teatree.core.intake.label_admission import LabelPolicy
from teatree.core.models import Session, Task, Ticket
from teatree.dash.ticket_detail import build_ticket_detail
from teatree.types import SyncResult
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows, trusted
from tests._owner_aliases import register_owner_aliases

ASSIGNMENT = {"assignees": [{"username": "factory"}]}


def _host(server: str = "https://gitlab.com") -> MagicMock:
    host = MagicMock()
    host.client.base_url = f"{server}/api/v4"
    host.client.list_assigned_board_issues.side_effect = lambda _project: host.list_assigned_issues.return_value
    return host


def _overlay(*projects: str) -> MagicMock:
    overlay = MagicMock()
    overlay.intake_assignee_scope.return_value = (("factory",), projects)
    return overlay


class TestGitLabIssueRequester(TestCase):
    URL = "https://gitlab.com/o/r/-/issues/710"

    def _sync(self, author: str) -> None:
        host = _host()
        host.list_assigned_issues.return_value = [
            {**ASSIGNMENT, "web_url": self.URL, "title": "Request", "labels": [], "author": {"username": author}}
        ]
        fetch_assigned_issues(host, SyncResult(), overlay=_overlay("o/r"))

    def test_new_issue_records_its_author(self) -> None:
        self._sync("ALIce")
        assert Ticket.objects.get(issue_url=self.URL).requested_by == "gitlab:alice"

    def test_existing_ticket_gets_missing_requester_without_overwriting_one(self) -> None:
        ticket = Ticket.objects.create(issue_url=self.URL)
        self._sync("ALIce")
        ticket.refresh_from_db()
        assert ticket.requested_by == "gitlab:alice"
        self._sync("Bob")
        ticket.refresh_from_db()
        assert ticket.requested_by == "gitlab:alice"


class TestGitLabAssignedIssueSyncClassifiesKind(TestCase):
    def _synced_ticket(self, *, url: str, title: str, labels: list[str]) -> Ticket:
        host = _host()
        host.list_assigned_issues.return_value = [{**ASSIGNMENT, "web_url": url, "title": title, "labels": labels}]
        fetch_assigned_issues(host, SyncResult(), overlay=_overlay("o/r"))
        return Ticket.objects.get(issue_url=url)

    def test_bug_labeled_issue_is_fix(self) -> None:
        ticket = self._synced_ticket(
            url="https://gitlab.com/o/r/-/issues/711",
            title="Login button unresponsive",
            labels=["bug"],
        )
        assert ticket.kind == Ticket.Kind.FIX

    def test_fix_titled_issue_is_fix(self) -> None:
        ticket = self._synced_ticket(
            url="https://gitlab.com/o/r/-/issues/712",
            title="fix: crash on empty export",
            labels=[],
        )
        assert ticket.kind == Ticket.Kind.FIX

    def test_plain_feature_issue_is_feature(self) -> None:
        ticket = self._synced_ticket(
            url="https://gitlab.com/o/r/-/issues/713",
            title="Add dark mode toggle",
            labels=["enhancement"],
        )
        assert ticket.kind == Ticket.Kind.FEATURE

    def test_substring_lookalike_label_stays_feature(self) -> None:
        # A "debug" label must NOT flip a feature to FIX (token-boundary matching).
        ticket = self._synced_ticket(
            url="https://gitlab.com/o/r/-/issues/714",
            title="Improve the debug console",
            labels=["debug"],
        )
        assert ticket.kind == Ticket.Kind.FEATURE


class TestTheDecisionModelReadsANewTicketsKindBesideTheRule(TestCase):
    def _sync(self, project: str, number: int) -> Ticket:
        url = f"https://gitlab.com/{project}/-/issues/{number}"
        host = _host()
        host.list_assigned_issues.return_value = [
            {**ASSIGNMENT, "web_url": url, "title": "Login button unresponsive", "labels": ["bug", "ui"]}
        ]
        fetch_assigned_issues(host, SyncResult(), overlay=_overlay(project))
        return Ticket.objects.get(issue_url=url)

    def test_the_rule_keeps_the_kind_and_the_model_reads_his_own_issue_on_record(self) -> None:
        register_owner_aliases("owner")
        with (
            trusted(Kind.TICKET_KIND),
            DecisionModelStub(choosing("2", {"1": 0.1, "2": 0.9})).serving("yes") as model,
        ):
            ticket = self._sync("owner/tools", 5)

        assert ticket.kind == Ticket.Kind.FIX
        (body,) = model.bodies
        assert body["state"] == "The ticket's title and labels:\nLogin button unresponsive\nLabels: bug, ui"
        (row,) = recorded_rows()
        assert (row["kind"], row["used"], row["llm_choice"], row["model_choice"]) == ("ticket_kind", "rule", 1, 2)

    def test_an_issue_someone_else_wrote_in_another_repository_never_reaches_the_model(self) -> None:
        register_owner_aliases("owner")
        with DecisionModelStub(choosing("2", {"2": 0.9})).serving("assess") as model:
            ticket = self._sync("company/app", 9)

        assert ticket.kind == Ticket.Kind.FIX
        assert model.bodies == []
        assert recorded_rows() == []


class TestGitLabAssignedIssueSyncHonoursTheLabelGate(TestCase):
    """The second intake answers to the same allowlist as the ``assigned_issues`` scanner.

    Assignment alone is not a nomination — an issue the operator never labelled
    ready must not become a Ticket row here just because it is assigned.
    """

    URL = "https://gitlab.com/o/r/-/issues/720"

    def _sync(self, *, labels: list[str], ready: tuple[str, ...], exclude: tuple[str, ...] = ()) -> None:
        host = _host()
        host.list_assigned_issues.return_value = [
            {**ASSIGNMENT, "web_url": self.URL, "title": "Some issue", "labels": labels}
        ]
        fetch_assigned_issues(
            host,
            SyncResult(),
            overlay=_overlay("o/r"),
            label_policy=LabelPolicy(ready_labels=ready, exclude_labels=exclude),
        )

    def test_issue_without_a_ready_label_creates_no_ticket(self) -> None:
        self._sync(labels=["backend"], ready=("ready-for-dev",))

        assert not Ticket.objects.filter(issue_url=self.URL).exists()

    def test_issue_with_a_ready_label_creates_a_ticket(self) -> None:
        self._sync(labels=["ready-for-dev"], ready=("ready-for-dev",))

        assert Ticket.objects.filter(issue_url=self.URL).exists()

    def test_excluded_issue_creates_no_ticket(self) -> None:
        self._sync(labels=["ready-for-dev", "blocked"], ready=("ready-for-dev",), exclude=("blocked",))

        assert not Ticket.objects.filter(issue_url=self.URL).exists()

    def test_empty_allowlist_still_admits_everything(self) -> None:
        self._sync(labels=["backend"], ready=())

        assert Ticket.objects.filter(issue_url=self.URL).exists()


class TestGitLabAssignedIssueSyncBackfillsTheIssueTitle(TestCase):
    """An already-tracked issue is reconciled against upstream truth, not skipped.

    ``extra["issue_title"]`` was written on the create path only, so a row created
    before the key existed — or by any other intake — never acquired a title and
    every consumer that summarises from it (the board's card description) had
    nothing to render, forever. The title is upstream truth, refreshed on every
    sync the same way :func:`apply_issue_data` refreshes it; local decisions
    (``state``, ``kind``, and an already-written ``short_description``) are never
    touched here. Seeding a *blank* ``short_description`` from that title is
    covered by :class:`TestGitLabAssignedIssueSyncSeedsTheCardLabel`.
    """

    URL = "https://gitlab.com/o/r/-/issues/730"

    def _sync(self, *, title: str) -> SyncResult:
        host = _host()
        host.list_assigned_issues.return_value = [{**ASSIGNMENT, "web_url": self.URL, "title": title, "labels": []}]
        result = SyncResult()
        fetch_assigned_issues(host, result, overlay=_overlay("o/r"))
        return result

    def test_existing_ticket_without_a_title_gets_one(self) -> None:
        ticket = Ticket.objects.create(issue_url=self.URL, repos=["r"], extra={})

        result = self._sync(title="Login button unresponsive")

        ticket.refresh_from_db()
        assert ticket.extra["issue_title"] == "Login button unresponsive"
        assert result.tickets_updated == 1

    def test_existing_title_is_refreshed_from_upstream(self) -> None:
        ticket = Ticket.objects.create(issue_url=self.URL, repos=["r"], extra={"issue_title": "Old wording"})

        self._sync(title="New wording")

        ticket.refresh_from_db()
        assert ticket.extra["issue_title"] == "New wording"

    def test_other_extra_keys_survive_the_backfill(self) -> None:
        ticket = Ticket.objects.create(issue_url=self.URL, repos=["r"], extra={"tracker_status": "Status::doing"})

        self._sync(title="Login button unresponsive")

        ticket.refresh_from_db()
        assert ticket.extra["tracker_status"] == "Status::doing"
        assert ticket.extra["issue_title"] == "Login button unresponsive"

    def test_an_unchanged_title_is_not_counted_as_an_update(self) -> None:
        Ticket.objects.create(
            issue_url=self.URL,
            repos=["r"],
            short_description="Same wording",
            extra={"issue_title": "Same wording", "board_position": 0},
        )

        result = self._sync(title="Same wording")

        assert result.tickets_updated == 0

    def test_an_empty_upstream_title_does_not_erase_the_stored_one(self) -> None:
        ticket = Ticket.objects.create(issue_url=self.URL, repos=["r"], extra={"issue_title": "Known wording"})

        self._sync(title="")

        ticket.refresh_from_db()
        assert ticket.extra["issue_title"] == "Known wording"

    def test_the_project_of_the_issue_is_never_added_to_the_repositories_of_its_ticket(self) -> None:
        ticket = Ticket.objects.create(issue_url=self.URL, repos=["other"], extra={})

        result = self._sync(title="Login button unresponsive")

        ticket.refresh_from_db()
        assert ticket.repos == ["other"]
        assert ticket.extra["issue_title"] == "Login button unresponsive"
        assert result.tickets_updated == 1


class TestGitLabAssignedIssueSyncSeedsTheCardLabel(TestCase):
    """Backfilling the title must also give the card something to render.

    The board renders ``Ticket.short_description``, not ``extra["issue_title"]``
    — a row with a title and a blank ``short_description`` still shows
    ``(no description)``. The create path never has that gap
    (:meth:`Ticket.stamp_issue_title` writes both), so a sync that reconciles an
    already-tracked issue by writing ``extra`` alone leaves the very cards the
    backfill exists to fix exactly as blank as it found them.

    A blank ``short_description`` is an absence, not an operator decision, so it
    is seeded from the forge title; a value the operator (or the summariser)
    already wrote is never overwritten.
    """

    URL = "https://gitlab.com/o/r/-/issues/731"

    def _sync(self, *, title: str) -> SyncResult:
        host = _host()
        host.list_assigned_issues.return_value = [{**ASSIGNMENT, "web_url": self.URL, "title": title, "labels": []}]
        result = SyncResult()
        fetch_assigned_issues(host, result, overlay=_overlay("o/r"))
        return result

    def test_a_backfilled_title_also_seeds_the_card_label(self) -> None:
        ticket = Ticket.objects.create(issue_url=self.URL, repos=["r"], extra={})

        self._sync(title="Login button unresponsive")

        ticket.refresh_from_db()
        assert ticket.short_description == "Login button unresponsive"

    def test_a_blank_card_label_is_seeded_even_when_the_title_is_unchanged(self) -> None:
        # The rows the earlier title-only backfill already touched: they carry a
        # title, so the title write is a no-op, yet the card is still blank.
        ticket = Ticket.objects.create(
            issue_url=self.URL,
            repos=["r"],
            extra={"issue_title": "Login button unresponsive"},
        )

        result = self._sync(title="Login button unresponsive")

        ticket.refresh_from_db()
        assert ticket.short_description == "Login button unresponsive"
        assert result.tickets_updated == 1

    def test_an_operator_edited_card_label_survives_the_sync(self) -> None:
        ticket = Ticket.objects.create(
            issue_url=self.URL,
            repos=["r"],
            short_description="my own words",
            extra={},
        )

        self._sync(title="Login button unresponsive")

        ticket.refresh_from_db()
        assert ticket.short_description == "my own words"
        assert ticket.extra["issue_title"] == "Login button unresponsive"

    def test_a_long_title_is_truncated_to_the_column_width(self) -> None:
        ticket = Ticket.objects.create(issue_url=self.URL, repos=["r"], extra={})
        max_len = Ticket._meta.get_field("short_description").max_length or 80

        self._sync(title="x" * (max_len + 50))

        ticket.refresh_from_db()
        assert len(ticket.short_description) == max_len
        assert ticket.extra["issue_title"] == "x" * (max_len + 50)

    def test_an_empty_upstream_title_seeds_nothing(self) -> None:
        ticket = Ticket.objects.create(issue_url=self.URL, repos=["r"], extra={})

        self._sync(title="")

        ticket.refresh_from_db()
        assert ticket.short_description == ""


class TestSyncedBoardPosition(TestCase):
    def test_creation_and_a_later_board_move_both_record_the_position(self) -> None:
        url = "https://gitlab.example/org/widgets/-/issues/7"
        host = _host("https://gitlab.example")
        issue = {**ASSIGNMENT, "web_url": url, "title": "Widget"}
        host.list_assigned_issues.return_value = [issue]
        earlier = [
            {"web_url": f"https://gitlab.example/org/widgets/-/issues/{iid}", "assignees": [{"username": "person"}]}
            for iid in range(10, 22)
        ]
        host.client.list_assigned_board_issues.side_effect = None
        host.client.list_assigned_board_issues.return_value = [*earlier, issue]
        fetch_assigned_issues(host, SyncResult(), overlay=_overlay("org/widgets"))
        ticket = Ticket.objects.get(issue_url=url)
        assert ticket.extra["board_position"] == 12

        host.client.list_assigned_board_issues.return_value = [issue, *earlier]
        result = SyncResult()
        fetch_assigned_issues(host, result, overlay=_overlay("org/widgets"))
        ticket.refresh_from_db()
        assert ticket.extra["board_position"] == 0
        assert result.tickets_updated == 1

    def test_leaving_the_list_clears_only_the_position_in_the_synced_project(self) -> None:
        host = _host("https://gitlab.example")
        overlay = _overlay("org/widgets")
        url = "https://gitlab.example/org/widgets/-/work_items/7"
        tracked = Ticket.objects.create(issue_url=url, extra={"board_position": 1})
        sibling = Ticket.objects.create(
            issue_url="https://gitlab.example/org/other/-/issues/7", extra={"board_position": 2}
        )
        host.list_assigned_issues.return_value = [{**ASSIGNMENT, "web_url": url.replace("work_items", "issues")}]

        fetch_assigned_issues(host, SyncResult(), overlay=overlay)
        tracked.refresh_from_db()
        assert tracked.extra["board_position"] == 0

        host.list_assigned_issues.return_value = []
        fetch_assigned_issues(host, SyncResult(), overlay=overlay)
        tracked.refresh_from_db()
        sibling.refresh_from_db()
        assert "board_position" not in tracked.extra
        assert sibling.extra["board_position"] == 2


def _waiting() -> list[int]:
    order = admission_claim_order()
    return list(
        Task.objects.filter(status=Task.Status.PENDING)
        .annotate(**order.annotations)
        .order_by(*order.order_by)
        .values_list("ticket_id", flat=True)
    )


class TestSyncedIssueDueDate(TestCase):
    def _synced(self, host: MagicMock, issues: dict[str, dict[str, object]]) -> list[Ticket]:
        host.client.list_assigned_board_issues.side_effect = lambda project: [issues[project]]
        host.list_assigned_issues.side_effect = lambda *, assignee, repo_slugs: [issues[repo_slugs[0]]]
        fetch_assigned_issues(host, SyncResult(), overlay=_overlay(*issues))
        tickets = list(Ticket.objects.order_by("pk"))
        for ticket in tickets:
            Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning")
        projects = list(issues)
        host.client.resolve_project.side_effect = lambda slug: ProjectInfo(projects.index(slug), slug, slug)
        host.client.get_issue.side_effect = lambda project_id, _iid: issues[projects[project_id]]
        return tickets

    def test_waiting_order_follows_due_dates_through_edits_and_removal(self) -> None:
        host = _host("https://gitlab.example")
        projects = ("org/widgets", "org/parts", "org/spares")
        issues = {
            project: {**ASSIGNMENT, "web_url": f"https://gitlab.example/{project}/-/issues/3", "due_date": due}
            for project, due in zip(projects, (None, "2027-01-30", "2026-12-24"), strict=True)
        }
        undated, later, earlier = self._synced(host, issues)
        waiting = _waiting
        assert waiting() == [earlier.pk, later.pk, undated.pk]

        issues[projects[0]]["due_date"] = "2026-12-15"
        fetch_assigned_issues(host, SyncResult(), overlay=_overlay(*projects))
        assert waiting() == [undated.pk, earlier.pk, later.pk]

        issues[projects[2]]["due_date"] = None
        result = SyncResult()
        fetch_issue_labels(host.client, result)
        assert not result.errors
        assert waiting() == [undated.pk, later.pk, earlier.pk]

    def test_a_due_label_earlier_than_the_forge_field_is_the_date_the_order_reads(self) -> None:
        host = _host("https://gitlab.example")
        issues = {
            "org/widgets": {
                **ASSIGNMENT,
                "web_url": "https://gitlab.example/org/widgets/-/issues/3",
                "due_date": "2027-01-30",
                "labels": ["due:2026-12-20"],
            },
            "org/parts": {
                **ASSIGNMENT,
                "web_url": "https://gitlab.example/org/parts/-/issues/3",
                "due_date": "2026-12-24",
            },
        }
        labelled, dated = self._synced(host, issues)

        assert _waiting() == [labelled.pk, dated.pk]
        assert build_ticket_detail(labelled.pk).due == "due 2026-12-20"

    def test_a_failed_read_takes_the_date_out_of_the_order_and_the_ticket_says_it_is_unknown(self) -> None:
        host = _host("https://gitlab.example")
        projects = ("org/widgets", "org/parts")
        issues = {
            project: {**ASSIGNMENT, "web_url": f"https://gitlab.example/{project}/-/issues/3", "due_date": due}
            for project, due in zip(projects, ("2027-01-30", "2026-12-24"), strict=True)
        }
        later, earlier = self._synced(host, issues)
        assert _waiting() == [earlier.pk, later.pk]
        read = host.client.get_issue.side_effect

        def failing(project_id: int, iid: int) -> dict[str, object]:
            if projects[project_id] == "org/parts":
                request = httpx.Request("GET", "https://gitlab.example/api/v4/projects/1/issues/3")
                httpx.Response(502, request=request).raise_for_status()
            return read(project_id, iid)

        host.client.get_issue.side_effect = failing
        fetch_issue_labels(host.client, SyncResult())

        assert _waiting() == [later.pk, earlier.pk]
        assert build_ticket_detail(earlier.pk).due == "due date unknown: the last read of the issue failed"
        assert build_ticket_detail(later.pk).due == "due 2027-01-30"

        host.client.get_issue.side_effect = read
        fetch_issue_labels(host.client, SyncResult())

        assert _waiting() == [earlier.pk, later.pk]
        assert build_ticket_detail(earlier.pk).due == "due 2026-12-24"
