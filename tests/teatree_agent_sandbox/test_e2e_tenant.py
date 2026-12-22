"""From a ticket's labels, text and diff to the ``E2E_TENANT`` and ``E2E_APP`` its e2e run starts with.

The worker reads the issue and the suite's customers file with its own forge read (only the HTTP answers are faked),
reads the diff from a real clone, and hands the tenant through the real dispatch to the run's scoped environment.
"""

import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from datetime import timedelta
from itertools import count
from pathlib import Path
from unittest.mock import patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from django.utils import timezone

from teatree.agent_sandbox import bridge, dispatch, e2e_login
from teatree.agent_sandbox.e2e_tenant import CUSTOMER_CHOICE_KEY, customer_waits, e2e_tenant_for
from teatree.agent_sandbox.e2e_tenant_rules import CUSTOMER_UNCERTAIN, CUSTOMER_UNREAD
from teatree.agent_sandbox.env_scope import E2E_TENANT_SETTING, scoped_env
from teatree.agents.harness import ClaudeSdkHarness
from teatree.core.models import DeferredQuestion, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.started_tickets.recovery import E2E_CUSTOMER, operational_cause
from tests._control_store import ControlStore
from tests._declared_repos import declare, entry
from tests._e2e_suite_kit import (
    SHOPS_PATH,
    SHOPS_TS,
    SUITE,
    SUITE_BRANCH,
    SUITE_PROJECT,
    TENANT_TABLE,
    FakeForge,
    issue,
)
from tests._forge_identity_kit import IdentityCase
from tests.teatree_agent_sandbox.test_agent_sandbox_dispatch import _sandbox_environment

OVERLAY = "t3-teatree"
TRACKER_PROJECT = "example-group/tracker"
FACTORY_REPO = "example-factory"
FACTORY_PROJECT = "example-group/tooling/example-factory"
LOGIN = "tenant-login-canary-value"
COOLDOWN = timedelta(minutes=30)
_NUMBERS = count(10)
GIT = shutil.which("git") or "/usr/bin/git"


AMBIGUOUS = issue(("Shop: Globex",), description="Initech needs it too")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run([GIT, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True)


def _clone_changing(root: Path, changed: str) -> Path:
    """A clone of a bare origin on ``master`` whose branch commits *changed*, as a ticket's checkout is."""
    origin, seed, clone = root / "origin.git", root / "seed", root / "checkout"
    subprocess.run([GIT, "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    subprocess.run([GIT, "clone", "-q", str(origin), str(seed)], check=True)
    (seed / "README.md").write_text("suite\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "start")
    _git(seed, "push", "-q", "origin", "HEAD:master")
    subprocess.run([GIT, "clone", "-q", str(origin), str(clone)], check=True)
    _git(clone, "checkout", "-q", "-b", "feature")
    (clone / changed).parent.mkdir(parents=True, exist_ok=True)
    (clone / changed).write_text("change\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "change")
    return clone


@pytest.fixture
def sandbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="dsp") as scratch:
        root = Path(scratch)
        for name, value in _sandbox_environment(root, root / "slots").items():
            monkeypatch.setenv(name, value)
        yield root
    bridge.stop_serving()


class TenantCase(IdentityCase):
    issue: dict[str, object] | None = None

    @pytest.fixture(autouse=True)
    def _instance(self, sandbox: Path, monkeypatch: pytest.MonkeyPatch, cold_config_store: ControlStore) -> None:
        self.root, self.store = sandbox, cold_config_store
        monkeypatch.setattr(e2e_login, "pass_required", lambda _entry: LOGIN)
        declare(
            monkeypatch,
            [entry(SUITE, SUITE_PROJECT, default_branch=SUITE_BRANCH), entry(FACTORY_REPO, FACTORY_PROJECT)],
            factory_repo=FACTORY_REPO,
        )
        suite = {"url": f"https://gitlab.com/{SUITE_PROJECT}.git", "branch": SUITE_BRANCH, "e2e_dir": "e2e"}
        cold_config_store.set_setting("e2e_repos", {SUITE: {**suite, "tenant": TENANT_TABLE}})
        self.forge = FakeForge(issue())
        # Whether the change needs an e2e run at all is decided before the tenant, by its own tested check.
        self.enterContext(patch("teatree.agent_sandbox.dispatch.e2e_exemption_of", return_value=""))
        self.enterContext(self.forge.served())

    def _task(
        self,
        *,
        changed: str = "packages/common/util.ts",
        project: str = SUITE_PROJECT,
        repos: tuple[str, ...] = (SUITE,),
    ) -> Task:
        number = next(_NUMBERS)
        ticket = Ticket.objects.create(
            overlay=OVERLAY, issue_url=f"https://gitlab.com/{project}/-/work_items/{number}", repos=list(repos)
        )
        checkout = _clone_changing(self.root / str(number), changed)
        Worktree.objects.create(
            ticket=ticket, overlay=OVERLAY, repo_path=SUITE, branch="feature", extra={"worktree_path": str(checkout)}
        )
        session = Session.objects.create(ticket=ticket, agent_id="e2e")
        return Task.objects.create(ticket=ticket, session=session, phase="e2e")

    def run_env(self, task: Task) -> dict[str, str]:
        """The environment the run's pod starts with, or the reason its dispatch was stopped."""
        options = ClaudeAgentOptions(env={"ANTHROPIC_API_KEY": "k"})
        with dispatch.sandbox_run(task):
            if (withheld := dispatch.GrantWithheld.current()) is not None:
                return {"withheld": withheld.reason}
            return scoped_env(dict(dispatch.sandboxed_options(options).env))

    def cards(self) -> list[DeferredQuestion]:
        return list(DeferredQuestion.objects.filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION))

    def declare_runs_as(self, runs_as: dict[str, str]) -> None:
        tenant = {**TENANT_TABLE, "runs_as": runs_as}
        self.store.set_setting("e2e_repos", {SUITE: {"url": "u", "branch": SUITE_BRANCH, "tenant": tenant}})


class TestATicketGivesItsRunACustomerAndAnApp(TenantCase):
    def test_a_customer_label_on_the_issue_is_the_runs_customer(self) -> None:
        self.forge.issue = issue(("ui", "Shop: Stark Outlet"))
        task = self._task(changed="packages/backoffice/orders/page.ts")

        env = self.run_env(task)

        assert (env["E2E_TENANT"], env["E2E_APP"]) == ("starkoutlet", "backoffice")
        assert f"projects/{SUITE_PROJECT}/issues/{task.ticket.issue_url.rsplit('/', 1)[1]}" in self.forge.asked
        assert f"projects/{SUITE_PROJECT}/repository/files/{SHOPS_PATH}?ref=master" in self.forge.asked

    def test_a_customer_the_text_names_is_the_runs_customer(self) -> None:
        self.forge.issue = issue(title="Initech: the order page", description="only initech asks for it")

        env = self.run_env(self._task(changed="apps/storefront/main.ts"))

        assert (env["E2E_TENANT"], env["E2E_APP"]) == ("initech", "storefront")

    def test_an_issue_of_a_tracker_project_is_read_where_it_lives(self) -> None:
        self.forge.issue = issue(("Shop: Hooli",))
        task = self._task(project=TRACKER_PROJECT)

        assert self.run_env(task)["E2E_TENANT"] == "hooli"
        assert any(path.startswith(f"projects/{TRACKER_PROJECT}/issues/") for path in self.forge.asked)

    def test_a_ticket_naming_no_customer_runs_on_the_default_and_asks_nothing(self) -> None:
        env = self.run_env(self._task())

        assert (env["E2E_TENANT"], env["E2E_APP"]) == ("acme", "storefront")
        assert self.cards() == []

    def test_the_run_gets_the_login_with_its_customer(self) -> None:
        env = self.run_env(self._task())

        assert env["E2E_LOGIN_PASSWORD"] == LOGIN

    def test_a_diff_changing_two_apps_stops_the_run_naming_them(self) -> None:
        task = self._task(changed="apps/storefront/main.ts")
        checkout = Path(task.ticket.worktrees.get().checkout_path)
        (checkout / "apps/backoffice").mkdir(parents=True)
        (checkout / "apps/backoffice/main.ts").write_text("change\n")
        _git(checkout, "add", ".")
        _git(checkout, "commit", "-q", "-m", "second app")

        assert "backoffice and storefront" in self.run_env(task)["withheld"]
        assert self.cards() == []

    def test_a_checkout_that_is_gone_stops_the_run(self) -> None:
        task = self._task()
        task.ticket.worktrees.update(extra={"worktree_path": str(self.root / "removed")})

        assert "removed" in self.run_env(task)["withheld"]

    def test_an_unreadable_issue_stops_the_run_and_asks_nothing(self) -> None:
        self.forge.issue = None
        task = self._task()

        assert self.run_env(task)["withheld"].startswith(CUSTOMER_UNREAD)
        assert self.cards() == []

    def test_a_factory_only_ticket_gets_no_customer_and_reads_nothing(self) -> None:
        task = self._task(project=FACTORY_PROJECT, repos=(FACTORY_REPO,))

        assert "E2E_TENANT" not in self.run_env(task)
        assert self.forge.asked == []

    def test_an_instance_without_tenant_rules_hands_no_tenant(self) -> None:
        self.store.set_setting("e2e_repos", {SUITE: {"url": "u", "branch": SUITE_BRANCH}})

        assert "E2E_TENANT" not in self.run_env(self._task())

    def test_another_phase_is_handed_no_tenant(self) -> None:
        task = self._task()
        task.phase = "coding"

        assert e2e_tenant_for(task) == ""


class TestAnUnclearCustomerIsAskedOnceAndTheAnswerReachesTheNextRun(TenantCase):
    def _stopped(self, task: Task) -> TaskAttempt:
        with dispatch.sandbox_run(task):
            attempt = dispatch.capacity_park(task, ClaudeSdkHarness())
        assert attempt is not None
        return attempt

    def test_the_run_stops_one_card_asks_and_the_reply_is_the_next_runs_customer(self) -> None:
        self.forge.issue = AMBIGUOUS
        task = self._task(changed="packages/backoffice/x.ts")

        first, second = self._stopped(task), self._stopped(task)

        assert CUSTOMER_UNCERTAIN in first.error
        assert operational_cause(second.error) == E2E_CUSTOMER
        [card] = self.cards()
        assert task.ticket.issue_url in card.question
        assert "globex and initech" in str(card.evidence)
        assert customer_waits(task.ticket, cooldown=COOLDOWN)

        DeferredQuestion.objects.filter(pk=card.pk).update(answered_at=timezone.now(), answer_text="Initech")

        assert not customer_waits(Ticket.objects.get(pk=task.ticket_id), cooldown=COOLDOWN)
        env = self.run_env(Task.objects.get(pk=task.pk))
        assert (env["E2E_TENANT"], env["E2E_APP"]) == ("initech", "backoffice")
        assert Ticket.objects.get(pk=task.ticket_id).extra[CUSTOMER_CHOICE_KEY]["customer"] == "initech"

    def test_the_stored_answer_holds_once_the_card_is_gone_and_a_later_label_wins(self) -> None:
        self.forge.issue = AMBIGUOUS
        task = self._task()
        self._stopped(task)
        [card] = self.cards()
        DeferredQuestion.objects.filter(pk=card.pk).update(answered_at=timezone.now(), answer_text="any will do")
        assert self.run_env(task)["E2E_TENANT"] == "acme"

        DeferredQuestion.objects.all().delete()
        assert self.run_env(Task.objects.get(pk=task.pk))["E2E_TENANT"] == "acme"

        self.forge.issue = issue(("Shop: Stark Outlet",))
        assert self.run_env(Task.objects.get(pk=task.pk))["E2E_TENANT"] == "starkoutlet"

    def test_a_brand_and_its_owner_named_together_are_asked_not_guessed(self) -> None:
        self.forge.issue = issue(description="Stark wants it")

        assert self.run_env(self._task())["withheld"].startswith(CUSTOMER_UNCERTAIN)
        assert "brand starkoutlet" in str(self.cards()[0].evidence)

    def test_an_owner_the_rules_run_as_its_brand_runs_there_and_nothing_is_asked(self) -> None:
        self.declare_runs_as({"stark": "starkoutlet"})
        self.forge.issue = issue(description="Stark wants it")

        assert self.run_env(self._task())["E2E_TENANT"] == "starkoutlet"
        assert self.cards() == []

    def test_a_name_run_as_a_customer_the_suite_does_not_know_stops_the_run_and_asks_nothing(self) -> None:
        self.declare_runs_as({"stark": "omegashop"})
        self.forge.issue = issue(description="Stark wants it")

        withheld = self.run_env(self._task())["withheld"]

        assert "omegashop" in withheld
        assert not withheld.startswith(CUSTOMER_UNCERTAIN)
        assert self.cards() == []


class TestTheSlotsEnvironmentCarriesTheTenant:
    def test_the_tenant_becomes_customer_and_app_name(self) -> None:
        env = scoped_env({E2E_TENANT_SETTING: "stark storefront"})

        assert (env["E2E_TENANT"], env["E2E_APP"]) == ("stark", "storefront")

    def test_no_tenant_setting_adds_nothing(self) -> None:
        assert "E2E_TENANT" not in scoped_env({})


def test_the_fake_suite_declares_the_customers_the_tests_name() -> None:
    names = {line.split(":", 1)[0].strip() for line in SHOPS_TS.splitlines() if "shopLogin(" in line}

    assert {"acme", "globex", "initech", "hooli", "stark", "starkoutlet"} <= names
