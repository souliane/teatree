"""A test login the site refused is never signed in with again until a new value is stored, and is asked for once."""

import ast
import tempfile
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agent_sandbox import bridge, dispatch, e2e_login, e2e_login_refusal
from teatree.agent_sandbox.e2e_login import E2E_LOGIN_ENTRY
from teatree.agent_sandbox.run_grants import run_grants_for
from teatree.agents.harness import ClaudeSdkHarness
from teatree.agents.landing_verification import E2E_TEST_LOGIN_REFUSED_ERROR
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.forge_writer.fingerprint import fingerprint
from teatree.ops.models import E2eLoginRefusal
from teatree.secret_store import secret_registry
from tests._e2e_suite_kit import LEGACY_USER, suite_forge
from tests.teatree_agent_sandbox.test_agent_sandbox_dispatch import (
    TRACKER_ISSUE,
    _issue_url,
    _sandbox_environment,
    _task,
)

REFUSED_VALUE = "dummy-refused-login-value"
NEW_VALUE = "dummy-new-login-value"
COOLDOWN = timedelta(minutes=30)
HARNESS_REFUSAL = "test_login_refused: the setup's sign-in was answered 401 for the handed login"
TEXT_REFUSAL = "the e2e stopped: test login refused by the site"
LABEL = {"acme": "Shop: Acme", "starkoutlet": "Shop: Stark Outlet"}
SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"


@pytest.fixture
def sandbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="dsp") as scratch:
        root = Path(scratch)
        for name, value in _sandbox_environment(root, root / "slots").items():
            monkeypatch.setenv(name, value)
        yield root
    bridge.stop_serving()


class TestARefusedTestLogin(TestCase):
    @pytest.fixture(autouse=True)
    def _sandbox(self, sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = sandbox
        self.monkeypatch = monkeypatch
        self.stored = REFUSED_VALUE
        monkeypatch.setattr(e2e_login, "pass_required", lambda _entry: self.stored)
        monkeypatch.setattr(
            "teatree.agent_sandbox.e2e_login_refusal.pass_or_default", lambda _entry, _default="": self.stored
        )
        self.forge = self.enterContext(suite_forge())

    def _product_task(self) -> Task:
        issue_number = _issue_url().rsplit("/", 1)[1]
        task = _task("e2e", self.root, issue_url=f"{TRACKER_ISSUE.rsplit('/', 1)[0]}/{issue_number}")
        task.ticket.repos = ["example-client"]
        task.ticket.save(update_fields=["repos"])
        task.ticket.worktrees.update(repo_path="example-client")
        return task

    def _run_refused_by_the_site(self, customer: str = "acme", error: str = E2E_TEST_LOGIN_REFUSED_ERROR) -> Task:
        task = self._product_task()
        self.forge.issue = {"labels": [LABEL[customer]], "title": "a change", "description": ""}
        attempt = None
        with dispatch.sandbox_run(task, attempt_of_run=lambda: attempt):
            attempt = TaskAttempt.objects.create(
                task=task, exit_code=1, error=error, failure_kind=FailureKind.TEST_LOGIN_REFUSED
            )
        return task

    def _dispatch(self) -> TaskAttempt | None:
        task = self._product_task()
        attempt = None
        with dispatch.sandbox_run(task, attempt_of_run=lambda: attempt):
            attempt = dispatch.capacity_park(task, ClaudeSdkHarness())
        return attempt

    def _cards(self) -> list[DeferredQuestion]:
        return list(DeferredQuestion.objects.filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION))

    def _recorded_row(self, ticket_pk: int) -> E2eLoginRefusal:
        row, _created = E2eLoginRefusal.objects.refuse(
            entry=E2E_LOGIN_ENTRY,
            customer="acme",
            account=LEGACY_USER,
            value_fingerprint=fingerprint(REFUSED_VALUE),
            ticket_pk=ticket_pk,
        )
        return row

    def _waits(self, task: Task) -> bool:
        return e2e_login_refusal.ticket_waits(Ticket.objects.get(pk=task.ticket_id), cooldown=COOLDOWN)

    def test_a_noted_refusal_asks_once_for_a_new_password_naming_the_suites_user(self) -> None:
        self._run_refused_by_the_site()
        self._run_refused_by_the_site()

        [card] = self._cards()
        assert f"Login refused on {e2e_login_refusal.UNKNOWN_CUSTOMER}," in card.question
        assert e2e_login_refusal.UNKNOWN_ACCOUNT in card.question
        assert E2E_LOGIN_ENTRY in str(card.evidence)
        assert REFUSED_VALUE not in str(card.evidence) + card.question

    def test_nothing_the_card_shows_or_stores_carries_the_refused_values_fingerprint(self) -> None:
        self._run_refused_by_the_site()

        [card] = self._cards()
        needle = fingerprint(REFUSED_VALUE)
        shown = {field.name: str(getattr(card, field.name)) for field in card._meta.concrete_fields}
        assert E2eLoginRefusal.objects.get().value_fingerprint == needle
        assert [name for name, text in shown.items() if needle in text] == []

    def test_customers_sharing_one_entry_get_one_card(self) -> None:
        self._run_refused_by_the_site("acme")
        self._run_refused_by_the_site("starkoutlet")

        assert len(self._cards()) == 1

    def test_a_login_refusal_the_run_states_leaves_the_login_out_of_every_later_run(self) -> None:
        noted = self._run_refused_by_the_site()

        later = run_grants_for(self._product_task())

        assert self._waits(noted)
        assert E2eLoginRefusal.objects.get().tickets == [noted.ticket_id]
        assert (later.login, later.left_out) == ("", (E2E_LOGIN_ENTRY,))
        assert self._dispatch() is None
        assert len(self._cards()) == 1

    def test_a_refusal_no_row_records_waits_on_its_own_ticket_and_writes_no_shared_refusal(self) -> None:
        task = self._product_task()
        TaskAttempt.objects.create(
            task=task, exit_code=1, error=E2E_TEST_LOGIN_REFUSED_ERROR, failure_kind=FailureKind.TEST_LOGIN_REFUSED
        )

        assert self._waits(task)
        assert not E2eLoginRefusal.objects.exists()
        assert len(self._cards()) == 1
        assert self._dispatch() is None

    def test_a_refusal_with_no_record_and_no_grant_ends_its_wait_once_the_stored_value_changes(self) -> None:
        task = self._product_task()
        TaskAttempt.objects.create(
            task=task, exit_code=1, error=E2E_TEST_LOGIN_REFUSED_ERROR, failure_kind=FailureKind.TEST_LOGIN_REFUSED
        )

        first = self._waits(task)
        self.stored = NEW_VALUE

        assert first
        assert not self._waits(task)

    def test_a_store_that_reads_empty_ends_no_wait(self) -> None:
        noted = self._run_refused_by_the_site()
        self.stored = ""

        assert self._waits(noted)

    def test_a_refusal_named_only_by_failure_text_waits_on_the_value_stored_when_first_seen(self) -> None:
        task = self._product_task()
        TaskAttempt.objects.create(task=task, exit_code=1, error=TEXT_REFUSAL)
        assert not TaskAttempt.objects.filter(failure_kind=FailureKind.TEST_LOGIN_REFUSED).exists()
        writes = self.enterContext(patch.object(Ticket, "merge_extra", autospec=True, side_effect=Ticket.merge_extra))

        first, second = self._waits(task), self._waits(task)
        self.stored = NEW_VALUE

        assert (first, second, self._waits(task)) == (True, True, False)
        assert writes.call_count == 1

    def test_a_later_refusal_named_only_by_failure_text_waits_on_the_value_refused_then(self) -> None:
        task = self._product_task()
        TaskAttempt.objects.create(task=task, exit_code=1, error=TEXT_REFUSAL)
        first = self._waits(task)
        self.stored = NEW_VALUE
        retried = not self._waits(task)
        TaskAttempt.objects.create(task=task, exit_code=0)
        later = TaskAttempt.objects.create(task=task, exit_code=1, error=TEXT_REFUSAL)

        assert (first, retried, self._waits(task)) == (True, True, True)
        kept = Ticket.objects.get(pk=task.ticket_id).extra[e2e_login_refusal.REFUSED_LOGIN_KEY]
        assert (kept["attempt"], kept["fingerprint"]) == (str(later.pk), fingerprint(NEW_VALUE))

    def test_a_text_refusal_after_a_classified_one_waits_on_the_value_refused_then(self) -> None:
        task = self._product_task()
        TaskAttempt.objects.create(
            task=task, exit_code=1, error=E2E_TEST_LOGIN_REFUSED_ERROR, failure_kind=FailureKind.TEST_LOGIN_REFUSED
        )
        first = self._waits(task)
        self.stored = NEW_VALUE
        retried = not self._waits(task)
        TaskAttempt.objects.create(task=task, exit_code=1, error=TEXT_REFUSAL)

        assert (first, retried, self._waits(task)) == (True, True, True)

    def test_an_unrelated_attempt_after_a_text_refusal_leaves_its_wait_on_the_value_refused(self) -> None:
        task = self._product_task()
        TaskAttempt.objects.create(task=task, exit_code=1, error=TEXT_REFUSAL)
        first = self._waits(task)
        self.stored = NEW_VALUE
        TaskAttempt.objects.create(
            task=task, exit_code=1, error="limit_parked: rotating", failure_kind=FailureKind.USAGE_LIMIT_PARKED
        )

        assert (first, self._waits(task)) == (True, False)

    def test_the_wait_of_a_noted_refusal_reads_neither_the_issue_nor_the_suite(self) -> None:
        noted = self._run_refused_by_the_site()
        self.forge.asked.clear()

        assert self._waits(noted)
        assert self.forge.asked == []

    def test_a_noted_refusal_is_retried_once_the_stored_value_changes(self) -> None:
        noted = self._run_refused_by_the_site()
        self.stored = NEW_VALUE

        assert not self._waits(noted)

    def test_a_recorded_refusal_row_leaves_the_login_out_of_every_run_until_its_value_changes(self) -> None:
        self._recorded_row(ticket_pk=0)

        refused = run_grants_for(self._product_task())
        self.stored = NEW_VALUE
        after = run_grants_for(self._product_task())

        assert (refused.login, refused.left_out) == ("", (E2E_LOGIN_ENTRY,))
        assert (after.login, after.left_out) == (NEW_VALUE, ())

    def test_the_card_names_where_the_value_is_updated_and_that_the_factory_retries_by_itself(self) -> None:
        self._run_refused_by_the_site()

        [card] = self._cards()
        text = str(card.evidence)
        assert f"Secret Manager secret {secret_registry.E2E_LOGINS_ID}" in text
        assert "t3 teatree factory_secrets set" not in text
        assert "keeps no copy" in text
        assert "again by itself" in text

    def _settle(self, card: DeferredQuestion, *, ago: timedelta) -> None:
        DeferredQuestion.objects.filter(pk=card.pk).update(answered_at=timezone.now() - ago, answer_text="done")

    def test_a_card_settled_with_the_value_unchanged_is_asked_again_once_after_the_cooldown(self) -> None:
        task = self._run_refused_by_the_site()
        [card] = self._cards()

        self._settle(card, ago=COOLDOWN / 2)
        assert self._waits(task)
        assert len(self._cards()) == 1

        self._settle(card, ago=COOLDOWN * 2)
        assert self._waits(task)
        assert self._waits(task)
        [again] = [question for question in self._cards() if question.pk != card.pk]
        assert (again.answered_at, again.dismissed_at) == (None, None)

    def _refused_after_its_row_was_cleared(self) -> Task:
        task = self._run_refused_by_the_site()
        self._recorded_row(task.ticket_id).clear("a new value is stored under the entry")
        E2eLoginRefusal.objects.update(cleared_at=timezone.now() - timedelta(hours=1))
        TaskAttempt.objects.create(task=task, exit_code=1, error=E2E_TEST_LOGIN_REFUSED_ERROR, ended_at=timezone.now())
        TaskAttempt.objects.filter(task=task).update(failure_kind=FailureKind.TEST_LOGIN_REFUSED)
        return task

    def test_a_refusal_after_its_earlier_row_was_cleared_waits_and_asks(self) -> None:
        task = self._refused_after_its_row_was_cleared()

        assert self._waits(task)
        assert not E2eLoginRefusal.objects.filter(cleared_at=None).exists()
        assert len(self._cards()) == 1

    def test_a_refusal_whose_handed_value_was_since_replaced_is_retried_and_never_marks_the_new_value(self) -> None:
        task = self._refused_after_its_row_was_cleared()
        self.stored = NEW_VALUE

        assert not self._waits(task)
        assert not E2eLoginRefusal.objects.filter(cleared_at=None).exists()

    def test_a_debugging_run_the_site_refused_refuses_the_login_for_every_later_run(self) -> None:
        refused = _task("debugging", self.root, issue_url=_issue_url())
        attempt = None
        with dispatch.sandbox_run(refused, attempt_of_run=lambda: attempt):
            attempt = TaskAttempt.objects.create(
                task=refused, exit_code=1, error=HARNESS_REFUSAL, failure_kind=FailureKind.TEST_LOGIN_REFUSED
            )

        row = E2eLoginRefusal.objects.get()
        later = run_grants_for(_task("debugging", self.root, issue_url=_issue_url()))

        assert (row.entry, row.customer, row.account) == (
            E2E_LOGIN_ENTRY,
            e2e_login_refusal.UNKNOWN_CUSTOMER,
            e2e_login_refusal.UNKNOWN_ACCOUNT,
        )
        assert (row.value_fingerprint, row.tickets) == (fingerprint(REFUSED_VALUE), [refused.ticket_id])
        assert (later.login, later.left_out) == ("", (E2E_LOGIN_ENTRY,))
        assert self._waits(refused)
        assert len(self._cards()) == 1

    def test_a_refusal_row_of_an_unknown_site_never_stops_another_customers_e2e_run(self) -> None:
        E2eLoginRefusal.objects.refuse(
            entry=E2E_LOGIN_ENTRY,
            customer=e2e_login_refusal.UNKNOWN_CUSTOMER,
            account=e2e_login_refusal.UNKNOWN_ACCOUNT,
            value_fingerprint=fingerprint(REFUSED_VALUE),
            ticket_pk=0,
        )

        assert self._dispatch() is None

    def test_a_run_that_ended_for_another_cause_records_nothing(self) -> None:
        task = self._product_task()
        attempt = None
        with dispatch.sandbox_run(task, attempt_of_run=lambda: attempt):
            attempt = TaskAttempt.objects.create(task=task, exit_code=1, error="result_error: no spec ran")

        assert not E2eLoginRefusal.objects.exists()
        assert self._dispatch() is None


def _module(name: str) -> ast.Module:
    return ast.parse((Path(__file__).resolve().parents[2] / f"src/teatree/agent_sandbox/{name}.py").read_text("utf-8"))


def _called(tree: ast.Module, name: str) -> int:
    return sum(
        isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == name
        for node in ast.walk(tree)
    )


def test_the_new_value_card_is_built_and_asked_in_one_place() -> None:
    tree = _module("e2e_login_refusal")

    assert (_called(tree, "BlockedStep"), _called(tree, "ask_in_turn"), _called(tree, "blocked")) == (1, 1, 0)


@pytest.mark.parametrize("name", ["e2e_login_refusal", "e2e_tenant"])
def test_asking_again_after_a_settled_card_is_left_to_the_one_shared_rule(name: str) -> None:
    tree = _module(name)
    settled_reads = [
        node.lineno for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == "dismissed_at"
    ]

    assert (_called(tree, "blocked"), settled_reads) == (0, [])


def test_only_the_refusal_module_writes_a_refusal_row() -> None:
    writers = {
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if "migrations" not in path.parts
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"refuse", "create", "get_or_create", "update_or_create", "bulk_create"}
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "objects"
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "E2eLoginRefusal"
    }

    assert writers == {"agent_sandbox/e2e_login_refusal.py"}
