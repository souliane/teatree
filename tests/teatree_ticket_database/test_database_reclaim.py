"""The database rung of the disk reclaim ladder: what may go, what never does, and the verb that lists and drops."""

from datetime import UTC, datetime, timedelta
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.utils import timezone

from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.ops.management.commands import db_reclaim
from teatree.ticket_database import database_reclaim
from teatree.ticket_database.database_reclaim import (
    BUILD_STAMP,
    TEMPLATE_STAMP,
    Connection,
    Database,
    Decision,
    Owner,
    decide,
    drop_all,
    list_databases,
    owners_by_database,
    plan,
)
from teatree.utils.run import CommandFailedError

NOW = 1_800_000_000.0
NOW_DATETIME = datetime.fromtimestamp(NOW, tz=UTC)
MB = 2**20
CONNECTION = Connection("db", "postgres", {"PGPASSWORD": "stand-in"})
ACTIVE = Owner(terminal=False, kept=True)
IDLE = Owner(terminal=False, kept=False)
DONE = Owner(terminal=True, kept=False)


def database(name: str, *, sessions: int = 0, age_days: float | None = 30, comment: str = "") -> Database:
    created = None if age_days is None else int(NOW - age_days * 86400)
    return Database(name, 50 * MB, sessions, created, comment)


class TestWhatNeverGoes:
    @pytest.mark.parametrize(
        "name",
        [
            "postgres",
            "dev-tenantc",
            "dslr_tenantc_2026",
            "template_1",
            "someone_elses",
            "t3test_manual",
            "t3test_1234",
            "t3test_0123456789abcdef0",
        ],
    )
    def test_a_database_that_is_no_ticket_or_template_database_stays_whatever_its_age(self, name: str) -> None:
        decision = decide(database(name, age_days=400), {}, now=NOW, idle_days=0)

        assert not decision.drop

    @pytest.mark.parametrize("name", ["wt_7", "test_wt_7", "test_wt_7_gw1", "test_t3_review_abc"])
    def test_a_database_with_a_session_connected_stays_even_when_its_ticket_is_done(self, name: str) -> None:
        decision = decide(database(name, sessions=1), {"wt_7": [DONE]}, now=NOW, idle_days=0)

        assert not decision.drop
        assert "session" in decision.reason

    def test_a_template_is_never_dropped_for_its_age(self) -> None:
        decision = decide(database("t3tmpl_abc", age_days=400, comment=f"{TEMPLATE_STAMP}1"), {}, now=NOW, idle_days=0)

        assert not decision.drop

    def test_a_template_build_in_progress_stays(self) -> None:
        building = database("t3build_abc", comment=f"{BUILD_STAMP}{int(NOW) - 3600}")

        assert not decide(building, {}, now=NOW, idle_days=0).drop

    def test_a_template_build_that_has_not_stamped_yet_stays(self) -> None:
        assert not decide(database("t3build_abc", comment=""), {}, now=NOW, idle_days=0).drop

    def test_a_test_reference_being_built_stays(self) -> None:
        assert not decide(database("t3test_0123456789abcdef", age_days=0.01), {}, now=NOW, idle_days=0).drop

    def test_a_test_reference_whose_build_stopped_hours_ago_goes(self) -> None:
        assert decide(database("t3test_0123456789abcdef", age_days=1), {}, now=NOW, idle_days=0).drop

    def test_a_reference_name_in_use_by_a_ticket_is_never_an_abandoned_build(self) -> None:
        name = "t3test_0123456789abcdef"
        assert not decide(database(name), {name: [ACTIVE]}, now=NOW, idle_days=0).drop

    def test_a_template_build_that_stopped_hours_ago_goes(self) -> None:
        stopped = database("t3build_abc", comment=f"{BUILD_STAMP}{int(NOW) - 7 * 3600}")

        assert decide(stopped, {}, now=NOW, idle_days=2).drop


class TestADatabaseTheWorktreeRowsName:
    def test_an_active_ticket_keeps_both_its_databases(self) -> None:
        owners = {"wt_7": [ACTIVE]}

        assert not decide(database("wt_7"), owners, now=NOW, idle_days=2).drop
        assert not decide(database("test_wt_7"), owners, now=NOW, idle_days=2).drop

    def test_a_ticket_with_one_active_row_among_idle_ones_is_active(self) -> None:
        assert not decide(database("test_wt_7"), {"wt_7": [IDLE, ACTIVE]}, now=NOW, idle_days=2).drop

    @pytest.mark.parametrize("name", ["wt_7", "test_wt_7", "test_wt_7_gw0", "test_wt_7_gw5"])
    def test_a_delivered_merged_or_closed_ticket_loses_every_database(self, name: str) -> None:
        decision = decide(database(name, age_days=0.1), {"wt_7": [DONE]}, now=NOW, idle_days=2)

        assert decision.drop
        assert "delivered, merged or closed" in decision.reason

    @pytest.mark.parametrize("name", ["test_wt_7", "test_wt_7_gw2", "test_wt_7_run_0123456789abcdef_gw2"])
    def test_an_idle_open_ticket_loses_its_test_database_which_a_template_makes_again(self, name: str) -> None:
        assert decide(database(name, age_days=0.1), {"wt_7": [IDLE]}, now=NOW, idle_days=2).drop

    def test_an_idle_open_ticket_keeps_its_app_database_which_only_a_tenant_dump_makes_again(self) -> None:
        decision = decide(database("wt_7"), {"wt_7": [IDLE]}, now=NOW, idle_days=2)

        assert not decision.drop
        assert "app database" in decision.reason


class TestADatabaseNoWorktreeRowNames:
    @pytest.mark.parametrize("name", ["wt_9", "test_wt_9", "test_t3_review_abc", "test_example_product_gw0"])
    def test_it_goes_once_it_has_sat_for_the_idle_window(self, name: str) -> None:
        assert decide(database(name, age_days=2.5), {}, now=NOW, idle_days=2).drop

    @pytest.mark.parametrize("name", ["wt_9", "test_wt_9", "test_t3_review_abc"])
    def test_it_stays_while_it_is_younger_than_the_window(self, name: str) -> None:
        decision = decide(database(name, age_days=0.5), {}, now=NOW, idle_days=2)

        assert not decision.drop
        assert "0.5 days" in decision.reason

    def test_it_stays_when_its_age_cannot_be_read(self) -> None:
        decision = decide(database("test_wt_9", age_days=None), {}, now=NOW, idle_days=2)

        assert not decision.drop
        assert "age is unknown" in decision.reason

    def test_under_disk_pressure_it_goes_at_any_age(self) -> None:
        assert decide(database("test_wt_9", age_days=0.01), {}, now=NOW, idle_days=None).drop

    def test_under_disk_pressure_a_connected_one_still_stays(self) -> None:
        assert not decide(database("test_wt_9", sessions=2), {}, now=NOW, idle_days=None).drop


class TestUnderDiskPressureTheTemplatesAreTrimmed:
    def templates(self, count: int) -> list[Database]:
        return [database(f"t3tmpl_{number}", comment=f"{TEMPLATE_STAMP}{number + 1}") for number in range(count)]

    def test_only_the_two_newest_stay(self) -> None:
        decisions = {d.name: d for d in plan(self.templates(5), {}, now=NOW, idle_days=None)}

        assert sorted(name for name, d in decisions.items() if not d.drop) == ["t3tmpl_3", "t3tmpl_4"]

    def test_without_pressure_they_all_stay(self) -> None:
        assert not any(d.drop for d in plan(self.templates(5), {}, now=NOW, idle_days=2))

    def test_a_template_with_a_session_is_never_trimmed(self) -> None:
        listed = [*self.templates(4), database("t3tmpl_busy", sessions=1, comment=f"{TEMPLATE_STAMP}0")]

        assert not {d.name: d for d in plan(listed, {}, now=NOW, idle_days=None)}["t3tmpl_busy"].drop


class TestDroppingNeverForces:
    def decisions(self) -> list[Decision]:
        return [
            Decision("test_wt_1", 40 * MB, drop=True, reason="idle"),
            Decision("test_wt_2", 40 * MB, drop=False, reason="active"),
            Decision("test_wt_3", 40 * MB, drop=True, reason="idle"),
        ]

    def test_only_the_databases_marked_to_drop_are_dropped(self) -> None:
        dropped: list[str] = []

        lines = drop_all(self.decisions(), CONNECTION, lambda name, **_kw: dropped.append(name))

        assert dropped == ["test_wt_1", "test_wt_3"]
        assert lines[0] == "DROPPED test_wt_1 (40 MB): idle"

    def test_a_drop_the_service_refuses_leaves_the_database_and_does_not_stop_the_rest(self) -> None:
        def refuse_the_first(name: str, **_kw: object) -> None:
            if name == "test_wt_1":
                raise CommandFailedError(["dropdb", name], 1, "", f'database "{name}" is being accessed by other users')

        lines = drop_all(self.decisions(), CONNECTION, refuse_the_first)

        assert lines[0].startswith("KEPT test_wt_1: the drop was refused")
        assert lines[1].startswith("DROPPED test_wt_3")

    def test_the_drop_goes_to_the_connection_it_was_given(self) -> None:
        seen: dict[str, object] = {}

        drop_all(self.decisions()[:1], CONNECTION, lambda name, **kw: seen.update(kw))

        assert (seen["host"], seen["user"]) == ("db", "postgres")


class TestListingTheService:
    def listing(self, monkeypatch: pytest.MonkeyPatch, *, returncode: int = 0, stdout: str = "") -> None:
        monkeypatch.setattr(
            database_reclaim,
            "run_allowed_to_fail",
            lambda *_a, **_kw: SimpleNamespace(returncode=returncode, stdout=stdout),
        )

    def test_it_reads_name_size_sessions_creation_and_comment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.listing(
            monkeypatch, stdout="test_wt_7\t52428800\t0\t1790000000\tt3-migrations:abc\nwt_7\t8000000\t2\t\t\n"
        )

        assert list_databases(CONNECTION) == [
            Database("test_wt_7", 52428800, 0, 1790000000, "t3-migrations:abc"),
            Database("wt_7", 8000000, 2, None, ""),
        ]

    def test_a_service_that_cannot_be_listed_is_none_so_that_nothing_is_dropped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.listing(monkeypatch, returncode=2)

        assert list_databases(CONNECTION) is None

    def test_a_line_it_cannot_read_is_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.listing(monkeypatch, stdout="garbage\ntest_wt_7\t100\t0\t1790000000\t\n")

        assert [d.name for d in list_databases(CONNECTION) or []] == ["test_wt_7"]


@pytest.mark.django_db
class TestTheTicketsThatNameTheDatabases:
    def worktree(self, number: int, state: str) -> Worktree:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=f"https://example.test/work_items/{number}")
        Ticket.objects.filter(pk=ticket.pk).update(state=state)
        return Worktree.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            repo_path="example-product",
            branch=f"{number}-x",
            db_name=f"wt_{number}",
        )

    def task(self, worktree: Worktree, *, status: str, hours_ago: float) -> None:
        task = Task.objects.create(
            ticket=worktree.ticket, session=Session.objects.create(ticket=worktree.ticket), phase="coding"
        )
        Task.objects.filter(pk=task.pk).update(
            status=status, created_at=timezone.now() - timedelta(hours=hours_ago), heartbeat_at=None, claimed_at=None
        )

    def test_a_merged_ticket_is_terminal(self) -> None:
        self.worktree(1, Ticket.State.MERGED)

        assert owners_by_database(timezone.now(), timedelta(days=2))["wt_1"] == [Owner(terminal=True, kept=False)]

    def test_an_open_ticket_with_a_pending_task_is_kept_however_old_the_task(self) -> None:
        worktree = self.worktree(2, Ticket.State.CODED)
        self.task(worktree, status=Task.Status.PENDING, hours_ago=500)

        assert owners_by_database(timezone.now(), timedelta(days=2))["wt_2"] == [Owner(terminal=False, kept=True)]

    def test_an_open_ticket_whose_last_task_is_inside_the_window_is_kept(self) -> None:
        worktree = self.worktree(3, Ticket.State.CODED)
        self.task(worktree, status=Task.Status.COMPLETED, hours_ago=10)

        assert owners_by_database(timezone.now(), timedelta(days=2))["wt_3"][0].kept

    def test_an_open_ticket_whose_last_task_is_older_than_the_window_is_idle(self) -> None:
        worktree = self.worktree(4, Ticket.State.CODED)
        self.task(worktree, status=Task.Status.COMPLETED, hours_ago=100)

        assert owners_by_database(timezone.now(), timedelta(days=2))["wt_4"] == [Owner(terminal=False, kept=False)]

    def test_a_slot_that_occupies_the_checkout_keeps_it(self) -> None:
        worktree = self.worktree(5, Ticket.State.CODED)
        Worktree.objects.filter(pk=worktree.pk).update(occupied_by="slot-3")

        assert owners_by_database(timezone.now(), timedelta(days=2))["wt_5"][0].kept

    def test_a_row_without_a_database_name_names_nothing(self) -> None:
        worktree = self.worktree(6, Ticket.State.CODED)
        Worktree.objects.filter(pk=worktree.pk).update(db_name="")

        assert owners_by_database(timezone.now(), timedelta(days=2)) == {}


@pytest.mark.django_db
class TestTheVerb:
    @pytest.fixture(autouse=True)
    def _service(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dropped: list[list[str]] = []
        self.listings = [
            [database("test_wt_11", age_days=5), database("test_wt_12", age_days=0.2), database("postgres")],
            [database("test_wt_12", age_days=0.2), database("postgres")],
        ]
        monkeypatch.setattr(db_reclaim, "shared_connection", lambda: CONNECTION)
        monkeypatch.setattr(db_reclaim, "list_databases", lambda _connection: self.listings.pop(0))
        monkeypatch.setattr(
            db_reclaim,
            "drop_all",
            lambda decisions, _connection: self.dropped.append([d.name for d in decisions if d.drop]) or ["DROPPED x"],
        )
        monkeypatch.setattr(db_reclaim, "timezone", SimpleNamespace(now=lambda: NOW_DATETIME))

    def run(self, *args: str) -> str:
        out = StringIO()
        call_command("db_reclaim", *args, stdout=out)
        return out.getvalue()

    def test_list_shows_what_would_go_and_drops_nothing(self) -> None:
        said = self.run("list")

        assert "WOULD DROP test_wt_11" in said
        assert "KEEP test_wt_12" in said
        assert "KEEP postgres" in said
        assert self.dropped == []

    def test_list_says_how_much_there_is_and_how_much_would_go(self) -> None:
        assert "3 databases, 150 MB; 1 to drop, 50 MB, 2 kept, 100 MB" in self.run("list")

    def test_apply_drops_what_the_list_showed_and_reports_what_is_left(self) -> None:
        said = self.run("apply")

        assert self.dropped == [["test_wt_11"]]
        assert "DROPPED x" in said
        assert "after: 2 databases, 100 MB" in said

    def test_a_short_disk_removes_the_idle_window(self) -> None:
        said = self.run("list", "--free-gib", "1")

        assert "no wait (the disk is short)" in said
        assert "WOULD DROP test_wt_12" in said

    def test_an_unlistable_service_drops_nothing_and_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(db_reclaim, "list_databases", lambda _connection: None)

        with pytest.raises(SystemExit):
            self.run("apply")

        assert self.dropped == []

    def test_an_unreadable_db_login_drops_nothing_and_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def unreadable() -> Connection:
            message = "dev_db_password unreadable"
            raise RuntimeError(message)

        monkeypatch.setattr(db_reclaim, "shared_connection", unreadable)

        with pytest.raises(SystemExit):
            self.run("list")

        assert self.dropped == []


class TestADatabaseNoRowNamesIsOwnedByTheTicketInItsName:
    """A blank or stale ``db_name`` must not expose an open ticket's database: its name says whose it is."""

    @pytest.mark.parametrize("name", ["wt_7", "test_wt_7", "test_wt_7_gw1", "wt_7_tenantc", "test_wt_7_tenantc"])
    def test_a_database_of_an_open_ticket_that_no_row_names_is_kept_under_pressure(self, name: str) -> None:
        decision = decide(database(name, age_days=400), {}, now=NOW, idle_days=None, tickets={7: False})

        assert not decision.drop
        assert "open" in decision.reason

    def test_a_stale_db_name_does_not_expose_the_tickets_real_database(self) -> None:
        owners = {"wt_7_old": [IDLE]}

        assert not decide(database("wt_7", age_days=400), owners, now=NOW, idle_days=None, tickets={7: False}).drop

    def test_a_database_of_a_terminal_ticket_that_no_row_names_goes(self) -> None:
        decision = decide(database("test_wt_7", age_days=0.1), {}, now=NOW, idle_days=2, tickets={7: True})

        assert decision.drop
        assert "delivered" in decision.reason

    def test_a_database_of_a_ticket_that_does_not_exist_waits_for_the_idle_window(self) -> None:
        assert not decide(database("wt_8", age_days=0.5), {}, now=NOW, idle_days=2, tickets={7: False}).drop
        assert decide(database("wt_8", age_days=2.5), {}, now=NOW, idle_days=2, tickets={7: False}).drop

    def test_a_connected_database_of_a_terminal_ticket_is_kept(self) -> None:
        assert not decide(database("wt_7", sessions=1), {}, now=NOW, idle_days=None, tickets={7: True}).drop


class TestDatabaseReclaim:
    @pytest.mark.django_db
    def test_the_verb_keeps_an_open_tickets_database_whose_row_has_a_blank_db_name(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="https://gitlab.com/acme/app/-/issues/77")
        Worktree.objects.create(ticket=ticket, repo_path="example-factory", branch="77-x", extra={})
        Worktree.objects.filter(ticket=ticket).update(db_name="")
        listed = [database(f"wt_{ticket.pk}", age_days=400), database("wt_999999", age_days=400)]
        monkeypatch.setattr(db_reclaim, "shared_connection", lambda: CONNECTION)
        monkeypatch.setattr(db_reclaim, "list_databases", lambda _connection: listed)
        out = StringIO()

        call_command("db_reclaim", "list", stdout=out)

        assert f"KEEP wt_{ticket.pk}" in out.getvalue()
        assert "WOULD DROP wt_999999" in out.getvalue()
