"""An e2e run is owed exactly where the merge needs e2e evidence, so no run that cannot pass is ever queued.

The merge judges each merge request on its own repository: one the instance leaves outside mandatory e2e merges
with no run. A run for such a change would test a deployed environment that does not hold it yet, so it can only
fail and raise repair cards.
"""

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.core.management.commands._ship.gates import run_e2e_mandatory_gate
from teatree.core.merge.ticket_gates import merge_e2e_refusal
from teatree.core.modelkit.e2e_lane import E2eLane
from teatree.core.models import PullRequest, ReviewVerdict, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.e2e_task_target import E2eTaskTarget
from teatree.core.models.task_checkout import task_checkout_path
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.loop.scanners.pr_sweep import PrSummary, PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import NullMergeNotifier
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING, RiskyAction
from teatree.seam_default.overlay import DefaultOverlay
from teatree.started_tickets.phases import implied_phase
from teatree.utils.pr_ref import PrRef
from tests._control_store import ControlStore
from tests._dispatched_verdicts import dispatched_review_task
from tests._fake_gitlab_merge_request import approved_by_a_listed_colleague
from tests._git_forge_fixtures import GitForge
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import publish_e2e_checkout, published_e2e_requests
from tests.factories import waive_rubric
from tests.teatree_core.conftest import record_merge_prerequisites_for_test
from tests.teatree_loop.test_pr_sweep_records_merged_row import _RefusingKeystone, _SweepApi

pytestmark = pytest.mark.usefixtures("e2e_scene", published_e2e_requests.__name__)

CLIENT = "example-group/example-client"
PRODUCT = "example-group/example-product"
SPEC = "e2e/specs/specs/page.spec.ts"
SCREEN = {"libs/feature/src/lib/page.ts": "changed", SPEC: "spec"}
CLIENT_PROSE = {"docs/notes.md": "changed"}
BACKEND = {"app/orders/views.py": "changed"}
BACKEND_PROSE = {"docs/api-notes.md": "changed"}
ISSUES = {
    "client": f"https://gitlab.com/{CLIENT}/-/work_items/86",
    "product": f"https://gitlab.com/{PRODUCT}/-/work_items/77",
    "none": "https://example.invalid/work_items/5",
}
#: The owner's factory lists the actions it takes and merge without e2e is not one, so its merge checks e2e.
CHECKS_E2E = {PERSONAL_ACTIONS_SETTING: "own_mr_merge"}
#: Every action but merging without e2e: the merge's own e2e gate is what decides.
EVERY_ACTION_BUT_E2E = {
    PERSONAL_ACTIONS_SETTING: ",".join(action for action in RiskyAction if action is not RiskyAction.MERGE_WITHOUT_E2E)
}
PASSED_TESTS = {"tests_run": [{"name": "suite", "passed": True}], "tests_passed": 1}

type Opened = tuple[str, int, str, list[str]]
#: A repository the ticket has a checkout and an open merge request in: its name, its project and the request.
type Repo = tuple[str, str, int]
CLIENT_REPO: Repo = ("example-client", CLIENT, 9001)
PRODUCT_REPO: Repo = ("example-product", PRODUCT, 4001)


def _ticket(issue: str, state: str = Ticket.State.CODED) -> Ticket:
    ticket = planned_ticket(state)
    ticket.issue_url = ISSUES[issue]
    ticket.save()
    return ticket


def _open(tmp_path: Path, ticket: Ticket, repo: Repo, files: dict[str, str]) -> Opened:
    name, slug, iid = repo
    forge = GitForge(tmp_path / name)
    forge.commit({"README.txt": "base"})
    forge.checkout("feature", new=True)
    forge.commit(files)
    forge._git("config", "teatree.targetBranch", "refs/heads/main")
    Worktree.objects.create(
        overlay="t3-teatree", ticket=ticket, repo_path=name, branch="feature", extra={"worktree_path": str(forge.root)}
    )
    request = PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url=f"https://gitlab.com/{slug}/-/merge_requests/{iid}",
        repo=slug,
        iid=str(iid),
    )
    publish_e2e_checkout(request.url, str(forge.root))
    return slug, iid, forge.head, sorted(files)


def _client(tmp_path: Path, ticket: Ticket, files: dict[str, str]) -> Opened:
    return _open(tmp_path, ticket, CLIENT_REPO, files)


def _product(tmp_path: Path, ticket: Ticket, files: dict[str, str]) -> Opened:
    return _open(tmp_path, ticket, PRODUCT_REPO, files)


def _on_its_forge(tmp_path: Path, repo: Repo) -> Worktree:
    """The checkout of *repo*, its origin the forge project its merge request is opened in."""
    name, slug, _iid = repo
    GitForge(tmp_path / name)._git("remote", "add", "origin", f"https://gitlab.com/{slug}.git")
    return Worktree.objects.get(repo_path=name)


def _merge_refuses(ticket: Ticket, opened: list[Opened]) -> bool:
    return any(
        merge_e2e_refusal(ticket, PrRef(slug, iid), head, lambda changed=changed: changed)
        for slug, iid, head, changed in opened
    )


def _finish_testing(ticket: Ticket) -> None:
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="testing"), phase="testing"
    )
    task.claim(claimed_by="loop")
    TaskAttempt.objects.create(task=task, exit_code=0, result=PASSED_TESTS)
    task.complete()
    ticket.refresh_from_db()


def _pending(ticket: Ticket) -> list[str]:
    return sorted(ticket.tasks.filter(status=Task.Status.PENDING).values_list("phase", flat=True))


@pytest.mark.django_db
class TestTheSchedulerAndTheMergeAskTheSameQuestion:
    def test_after_testing_reuses_an_active_task_bound_to_its_request(self, tmp_path: Path) -> None:
        ticket = _ticket("client", Ticket.State.TESTED)
        _client(tmp_path, ticket, SCREEN)
        with patch.dict(os.environ, CHECKS_E2E):
            task = ticket.schedule_after_testing()
            assert task is not None
            target = E2eTaskTarget.read(task.phase, task.execution_reason)
            assert target is not None
            assert target.request_id == ticket.pull_requests.get().pk

            assert ticket.schedule_after_testing() == task
            task.claim(claimed_by="loop")
            task.refresh_from_db()
            assert task.status == Task.Status.CLAIMED
            assert ticket.schedule_after_testing() == task

        assert list(ticket.tasks.filter(phase="e2e")) == [task]

    def test_a_matching_head_on_another_forge_does_not_bind_the_browser(self, tmp_path: Path) -> None:
        ticket = _ticket("client", Ticket.State.PR_OPENED)
        _, _, head, _ = _client(tmp_path, ticket, SCREEN)
        checkout = GitForge(tmp_path / CLIENT_REPO[0])
        checkout._git("remote", "add", "origin", f"https://gitlab.example.test/{CLIENT}.git")

        with patch.dict(os.environ, CHECKS_E2E):
            assert ticket.owed_e2e_head() == head
            assert ticket.schedule_e2e_after_ship() is None
            assert not ticket.tasks.filter(phase="e2e").exists()

            checkout._git("remote", "set-url", "origin", f"https://gitlab.com/{CLIENT}.git")
            task = ticket.schedule_e2e_after_ship()

        assert task is not None
        assert task.phase == "e2e"
        target = E2eTaskTarget.read(task.phase, task.execution_reason)
        assert target is not None
        assert target.request_id == ticket.pull_requests.get().pk
        assert target.names_head(head)
        assert task_checkout_path(task) == str(checkout.root)

    def test_a_legacy_unbound_run_does_not_count_for_a_request(self, tmp_path: Path) -> None:
        ticket = _ticket("client", Ticket.State.PR_OPENED)
        _, _, head, _ = _client(tmp_path, ticket, SCREEN)
        old = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="e2e"),
            phase="e2e",
            status=Task.Status.COMPLETED,
            execution_reason=f"Run the browser (head {head})",
        )

        with patch.dict(os.environ, CHECKS_E2E):
            task = ticket.schedule_e2e_after_ship()

            assert task is not None
            assert task.pk != old.pk
            assert ticket.schedule_e2e_after_ship() is None

        target = E2eTaskTarget.read(task.phase, task.execution_reason)
        assert target is not None
        assert target.request_id == ticket.pull_requests.get().pk
        assert task_checkout_path(task) == str(tmp_path / CLIENT_REPO[0])

    @pytest.mark.parametrize(
        ("source", "expected_phase"),
        [
            pytest.param("// @runs-on dev\n", "coding", id="wrong-required-mode"),
            pytest.param("// @runs-on qa\n", "e2e", id="required-mode"),
            pytest.param("const help = `\n// @runs-on dev\n`;\n", "e2e", id="template-text-is-not-a-declaration"),
            pytest.param(" " * (1_024 * 1_024 + 1), "e2e", id="source-exceeds-inspection-limit"),
        ],
    )
    def test_a_repair_requires_a_confirmed_mismatch_with_the_required_leg(
        self, tmp_path: Path, control_store: ControlStore, source: str, expected_phase: str
    ) -> None:
        control_store.set_setting(
            "e2e_repos",
            {
                "example-client": {
                    "url": f"https://gitlab.com/{CLIENT}.git",
                    "modes": {"marker": "@runs-on", "served": ["dev", "qa"]},
                }
            },
        )
        ticket = _ticket("client", Ticket.State.PR_OPENED)
        _client(tmp_path, ticket, {SPEC: source})
        qa = E2eLane(targets=frozenset({"qa"}))

        with (
            patch.dict(os.environ, CHECKS_E2E),
            patch.object(DefaultOverlay, "spec_paths", return_value=(SPEC,)),
            patch.object(DefaultOverlay, "run_provenance", return_value="checkout"),
            patch.object(DefaultOverlay, "e2e_lanes", return_value={"checkout": qa}),
        ):
            task = ticket.schedule_e2e_after_ship()

        assert task is not None
        assert task.phase == expected_phase
        if expected_phase == "coding":
            assert f"{SPEC} [checkout] on any tenant qa" in task.execution_reason

    def test_an_existing_browser_task_does_not_count_as_the_coding_repair(
        self, tmp_path: Path, control_store: ControlStore
    ) -> None:
        ticket = _ticket("client", Ticket.State.PR_OPENED)
        client = _client(tmp_path, ticket, {SPEC: "// @runs-on local\n"})

        with patch.dict(os.environ, CHECKS_E2E):
            run = ticket.schedule_e2e_after_ship()
            assert run is not None
            assert run.phase == "e2e"
            run.status = Task.Status.COMPLETED
            run.save(update_fields=["status"])
            control_store.set_setting(
                "e2e_repos",
                {
                    "example-client": {
                        "url": f"https://gitlab.com/{CLIENT}.git",
                        "modes": {"marker": "@runs-on", "served": ["dev"]},
                    }
                },
            )

            repair = ticket.schedule_e2e_after_ship()

            assert repair is not None
            assert repair.phase == "coding"
            assert client[2] in repair.execution_reason
            assert ticket.schedule_e2e_after_ship() is None

    @pytest.mark.parametrize(
        ("state", "with_other_repo"),
        [(Ticket.State.TESTED, True), (Ticket.State.PR_OPENED, True), (Ticket.State.PR_OPENED, False)],
        ids=["after-testing", "after-shipping", "merge-hold"],
    )
    def test_local_only_spec_gets_one_coding_task_bound_to_its_own_request(
        self, tmp_path: Path, control_store: ControlStore, state: str, *, with_other_repo: bool
    ) -> None:
        control_store.set_setting(
            "e2e_repos",
            {
                "example-client": {
                    "url": f"https://gitlab.com/{CLIENT}.git",
                    "modes": {"marker": "@runs-on", "served": ["dev"]},
                },
            },
        )
        ticket = _ticket("client", state)
        if with_other_repo:
            _product(tmp_path, ticket, BACKEND)
        client = _client(tmp_path, ticket, {SPEC: "// @runs-on local\n"})
        checkout = tmp_path / CLIENT_REPO[0]
        forge = GitForge(checkout)
        forge._git("update-ref", "refs/remotes/origin/feature", client[2])
        (checkout / SPEC).write_text("// @runs-on dev\n", encoding="utf-8")

        with patch.dict(os.environ, CHECKS_E2E):
            task = ticket.schedule_after_testing() if state == Ticket.State.TESTED else ticket.schedule_e2e_after_ship()

            assert task is not None
            assert task.phase == "coding"
            assert task_checkout_path(task) == str(checkout)
            assert client[2] in task.execution_reason
            assert SPEC in task.execution_reason
            assert ticket.schedule_e2e_after_ship() is None
            ticket.schedule_e2e_held_at_merge(client[2], reason="The published change still needs browser evidence")
            assert not ticket.tasks.filter(phase="e2e").exists()

            task.status = Task.Status.FAILED
            task.save(update_fields=["status"])
            retry = ticket.schedule_e2e_after_ship(failed_counts=False)

            assert retry is not None
            assert retry.pk != task.pk
            assert retry.phase == "coding"
            assert task_checkout_path(retry) == str(checkout)

            retry.status = Task.Status.COMPLETED
            retry.save(update_fields=["status"])
            forge.commit({SPEC: "// @runs-on dev\n"})
            assert ticket.schedule_e2e_after_ship() is None

            publish_e2e_checkout(f"https://gitlab.com/{CLIENT}/-/merge_requests/{client[1]}", str(checkout))
            run = ticket.schedule_e2e_after_ship()

            assert run is not None
            assert run.phase == "e2e"
            assert task_checkout_path(run) == str(checkout)
            assert ticket.e2e_task_at(forge.head) == run

    def test_a_blocked_local_spec_leaves_one_note_on_its_own_request(self, tmp_path: Path) -> None:
        ticket = _ticket("client", Ticket.State.PR_OPENED)
        client = _client(tmp_path, ticket, {SPEC: "// @runs-on local\n"})
        product = _product(tmp_path, ticket, BACKEND)
        client_url = f"https://gitlab.com/{CLIENT}/-/merge_requests/{client[1]}"
        statement = "teatree.core.evidence.e2e_block_statement"
        args = (
            "--head-sha",
            client[2],
            "--cause",
            "environment",
            "--spec",
            SPEC,
            "--detail",
            "the shared environment lacks the API",
        )

        with (
            patch(f"{statement}.publish_text") as publish,
            patch(f"{statement}.build_publish_host"),
            patch.dict(os.environ, CHECKS_E2E),
        ):
            call_command("ticket", "e2e-blocked", str(ticket.pk), *args)
            call_command("ticket", "e2e-blocked", str(ticket.pk), *args)

            publish.assert_called_once()
            note = publish.call_args.args[0]
            assert note.target == client_url
            assert "merge stays refused" in note.text
            assert _merge_refuses(ticket, [client, product])

    def test_empty_scope_queues_e2e_at_the_impacting_checkouts_own_head(self, tmp_path: Path) -> None:
        ticket = _ticket("client", Ticket.State.PR_OPENED)
        clean = _product(tmp_path, ticket, BACKEND_PROSE)
        impacting = _client(tmp_path, ticket, SCREEN)
        assert clean[2] != impacting[2]
        with (
            patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", return_value=()),
            patch.dict(os.environ, CHECKS_E2E),
        ):
            task = ticket.schedule_e2e_after_ship()

        assert task is not None
        assert ticket.e2e_task_at(impacting[2]) == task
        assert ticket.e2e_task_at(clean[2]) is None

    def test_a_case_folded_worktree_alias_schedules_the_covered_projects_diff(self, tmp_path: Path) -> None:
        ticket = _ticket("product", Ticket.State.PR_OPENED)
        _, _, head, _ = _open(tmp_path, ticket, (CLIENT_REPO[0].upper(), CLIENT, CLIENT_REPO[2]), SCREEN)
        with patch.dict(os.environ, CHECKS_E2E):
            task = ticket.schedule_e2e_after_ship()

        assert task is not None
        assert ticket.e2e_task_at(head) == task

    def test_a_case_folded_worktree_alias_keeps_the_projects_exemption(self, tmp_path: Path) -> None:
        ticket = _ticket("client", Ticket.State.PR_OPENED)
        _open(tmp_path, ticket, (PRODUCT_REPO[0].upper(), PRODUCT, PRODUCT_REPO[2]), SCREEN)
        with patch.dict(os.environ, CHECKS_E2E):
            assert ticket.schedule_e2e_after_ship() is None

    def test_an_owned_request_needing_a_run_is_scheduled_with_a_readable_empty_scope(self, tmp_path: Path) -> None:
        ticket = _ticket("client", Ticket.State.PR_OPENED)
        opened = _client(tmp_path, ticket, SCREEN)
        overlay = DefaultOverlay()
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value={"t3-teatree": overlay}),
            patch.object(type(overlay), "mandatory_e2e_repo_slugs", return_value=()),
            patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: ""}),
        ):
            assert _merge_refuses(ticket, [opened])
            task = ticket.schedule_e2e_after_ship()
            assert task is not None
            assert ticket.e2e_task_at(opened[2]) == task

    @pytest.mark.parametrize("issue", sorted(ISSUES))
    @pytest.mark.parametrize(
        ("client", "product"),
        [
            (SCREEN, None),
            (CLIENT_PROSE, None),
            (None, BACKEND),
            (None, BACKEND_PROSE),
            (CLIENT_PROSE, BACKEND),
            (SCREEN, BACKEND),
        ],
        ids=["screen", "client-prose", "backend", "backend-prose", "client-prose+backend", "screen+backend"],
    )
    def test_an_e2e_run_is_owed_exactly_when_a_merge_needs_its_evidence(
        self, tmp_path: Path, issue: str, client: dict[str, str] | None, product: dict[str, str] | None
    ) -> None:
        ticket = _ticket(issue)
        opened = [
            *([_client(tmp_path, ticket, client)] if client else []),
            *([_product(tmp_path, ticket, product)] if product else []),
        ]

        with patch.dict(os.environ, CHECKS_E2E):
            refused = _merge_refuses(ticket, opened)
            owed = ticket.owed_e2e_head()

        assert bool(owed) is refused
        assert refused is (client is SCREEN)


@pytest.mark.django_db
class TestNoRunThatCannotPassIsQueued:
    def test_a_backend_change_whose_issue_lives_in_the_client_repo_goes_on_to_review_with_no_e2e(
        self, tmp_path: Path
    ) -> None:
        ticket = _ticket("client")
        _product(tmp_path, ticket, BACKEND)

        with patch.dict(os.environ, CHECKS_E2E):
            _finish_testing(ticket)

        assert _pending(ticket) == ["reviewing"]

    def test_a_backend_change_beside_client_prose_opens_its_merge_request_with_no_e2e(self, tmp_path: Path) -> None:
        ticket = _ticket("client", Ticket.State.PR_OPENED)
        _client(tmp_path, ticket, CLIENT_PROSE)
        _product(tmp_path, ticket, BACKEND)

        with patch.dict(os.environ, CHECKS_E2E):
            assert ticket.schedule_e2e_after_ship() is None

        assert not ticket.tasks.filter(phase="e2e").exists()

    def test_a_screen_change_still_gets_its_e2e_run_at_the_client_head(self, tmp_path: Path) -> None:
        ticket = _ticket("client")
        _slug, _iid, head, _files = _client(tmp_path, ticket, SCREEN)
        _product(tmp_path, ticket, BACKEND)

        with patch.dict(os.environ, CHECKS_E2E):
            _finish_testing(ticket)
            owed = ticket.owed_e2e_head()

        assert _pending(ticket) == ["e2e"]
        assert owed == head

    def test_a_checkout_git_cannot_read_beside_it_leaves_the_opened_ticket_owing_the_run(self, tmp_path: Path) -> None:
        ticket = _ticket("client", Ticket.State.PR_OPENED)
        _slug, _iid, head, _files = _client(tmp_path, ticket, SCREEN)
        not_a_checkout = tmp_path / "example-product"
        not_a_checkout.mkdir()
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=ticket,
            repo_path="example-product",
            branch="feature",
            extra={"worktree_path": str(not_a_checkout)},
        )

        with patch.dict(os.environ, CHECKS_E2E):
            assert implied_phase(ticket) == "e2e"
            assert ticket.owed_e2e_head() == head


@pytest.mark.django_db
class TestPrCreateOwesE2eWhereTheMergeNeedsIt:
    @pytest.mark.parametrize("issue", sorted(ISSUES))
    @pytest.mark.parametrize(
        ("client", "product"),
        [(SCREEN, BACKEND), (CLIENT_PROSE, BACKEND), (SCREEN, BACKEND_PROSE), (None, BACKEND)],
        ids=["screen+backend", "client-prose+backend", "screen+backend-prose", "backend"],
    )
    def test_each_merge_request_owes_e2e_at_pr_create_exactly_when_its_merge_needs_it(
        self, tmp_path: Path, issue: str, client: dict[str, str] | None, product: dict[str, str]
    ) -> None:
        ticket = _ticket(issue)
        opened = {
            repo: _open(tmp_path, ticket, repo, files)
            for repo, files in ((CLIENT_REPO, client), (PRODUCT_REPO, product))
            if files is not None
        }

        with patch.dict(os.environ, CHECKS_E2E):
            at_pr_create = {
                repo[1]: run_e2e_mandatory_gate(ticket, _on_its_forge(tmp_path, repo)) is not None for repo in opened
            }
            at_merge = {
                slug: bool(merge_e2e_refusal(ticket, PrRef(slug, iid), head, lambda changed=changed: changed))
                for slug, iid, head, changed in opened.values()
            }

        assert at_pr_create == at_merge
        assert at_pr_create[PRODUCT] is False


@pytest.mark.django_db
class TestABackendMergeRequestOfATwoRepoTicketShipsAndMerges:
    """Only the forge is faked: the ship's e2e judgement, the sweep, the merge chokepoint and its e2e gate are real."""

    def test_an_approved_green_own_backend_merge_request_owes_no_e2e_and_is_merged(self, tmp_path: Path) -> None:
        ticket = _ticket("client", Ticket.State.REVIEW_REQUESTED)
        _client(tmp_path, ticket, SCREEN)
        slug, iid, head, changed = _product(tmp_path, ticket, BACKEND)
        waive_rubric(ticket)
        record_merge_prerequisites_for_test(ticket, head)
        ReviewVerdict.record(
            pr_id=iid,
            slug=slug,
            reviewed_sha=head,
            verdict="merge_safe",
            reviewer_identity="cold",
            task=dispatched_review_task(slug=slug, pr_id=iid, sha=head),
        )
        url = f"https://gitlab.com/{slug}/-/merge_requests/{iid}"
        listed = PrSummary(
            slug=slug,
            number=iid,
            head_sha=head,
            is_draft=False,
            has_changes_requested=False,
            url=url,
            title="fix: retry the export upload",
            behind_main=False,
            author="souliane",
            same_repo=None,
        )
        api = _SweepApi(prs=(listed,))
        sweep = PrSweepScanner(
            repos=(slug,),
            api=api,
            keystone=_RefusingKeystone(),
            notifier=NullMergeNotifier(),
            overlay="t3-teatree",
            solo_overlay=True,
            self_identities=("souliane",),
        )
        forge = GitLabApiStub(
            sha=head,
            merge_sha="b" * 40,
            same_repo=True,
            changed_paths=tuple(changed),
            author="souliane",
            note_author="souliane",
        )

        with (
            patch.dict(os.environ, EVERY_ACTION_BUT_E2E),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths", return_value=changed),
            patch("teatree.core.review.head_provenance.repo_is_internal", return_value=True),
            patch("teatree.backends.gitlab.client.GitLabCodeHost.current_user", return_value="souliane"),
            patch.object(
                GitLabMergeRequest, "for_url", return_value=approved_by_a_listed_colleague(url, head, owner="souliane")
            ),
        ):
            owed_at_pr_create = run_e2e_mandatory_gate(ticket, _on_its_forge(tmp_path, PRODUCT_REPO))
            with patch_gitlab(forge):
                signals = sweep.scan()

        assert owed_at_pr_create is None
        assert [signal.kind for signal in signals] == ["pr_sweep.merged"], [signal.summary for signal in signals]
        assert PullRequest.objects.get(url=url).state == PullRequest.State.MERGED
