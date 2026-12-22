"""Completion is checked against the live default trees of all work repositories."""

import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.ticket_wanted import decide
from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.factory.task_relevance import relevant_q
from teatree.core.intake import default_branch_delivery
from teatree.core.intake.default_branch_delivery import delivered_on_default_branch
from teatree.core.merge.post_hook import _consume_head_evidence
from teatree.core.models import AutoReviewDispatch, PlanArtifact, PullRequest, Rubric, Task, Ticket, Worktree
from teatree.core.models.rubric import criterion_text_hash
from teatree.core.models.ticket_wanted_record import wanted_refusal
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.utils.run import run_bounded_group
from tests._git_repo import make_git_repo, run_git
from tests._issue_forge import IssueForge, answering
from tests._ssh_forge import ssh_forge_env

pytestmark = [pytest.mark.django_db, pytest.mark.real_ticket_assessment]

_CRITERIA = ("Accept a valid email address", "Report an invalid address")
_BODY = "## Acceptance\n" + "\n".join(f"- {item}" for item in _CRITERIA)


def _ticket(repos: list[str]) -> Ticket:
    return Ticket.objects.create(
        overlay="t3-teatree", issue_url="https://gitlab.com/team/issues/-/issues/42", repos=repos
    )


@pytest.fixture
def origins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, value in ssh_forge_env(tmp_path).items():
        monkeypatch.setenv(name, value)
    return tmp_path


def _checkout(ticket: Ticket, origins: Path, repo: str, *, host: str = "gitlab.com") -> Path:
    origin = make_git_repo(origins / f"{repo}.git", bare=True)
    checkout = make_git_repo(origins / "work" / repo)
    run_git(checkout, "remote", "add", "origin", f"git@{host}:{repo}.git")
    (checkout / "form").write_text(repo)
    run_git(checkout, "add", "form")
    run_git(checkout, "commit", "-m", "validate the form")
    run_git(checkout, "push", str(origin), "HEAD:main")
    Worktree.objects.create(ticket=ticket, repo_path=repo, branch="main", extra={"worktree_path": str(checkout)})
    return checkout


def _grade(rubric: Rubric, checkout: Path, paths: tuple[str, ...] = ("form", "form")) -> str:
    reviewed = run_git(checkout, "rev-parse", "HEAD")
    repo = run_git(checkout, "remote", "get-url", "origin").replace("git@", "https://").replace(".com:", ".com/")
    grades = rubric.normalize_grades(
        [
            {
                "ordinal": row.ordinal,
                "status": "pass",
                "rationale": "integration: form validation",
                "repository": repo.removesuffix(".git"),
                "dependencies": [paths[row.ordinal]],
            }
            for row in rubric.criteria
        ]
    )
    rubric.apply_grades(grades, grader_identity="cold-reviewer", reviewed_sha=reviewed)
    return reviewed


def _decision(ticket: Ticket, forge: IssueForge | None = None) -> tuple[bool, tuple[str, ...]]:
    ticket.refresh_from_db()
    with (
        answering(forge or IssueForge(description=_BODY)),
        patch.object(
            type(get_overlay_for_ticket(ticket)),
            "repo_clone_url",
            side_effect=lambda repo: f"https://gitlab.com/{repo}.git",
        ),
    ):
        verdict = decide(ticket, ask=lambda *_: '{"verdict":"ALREADY_DONE","evidence":[]}')
    return verdict.confirmed, verdict.evidence


class TestDefaultBranchDelivery:
    def test_a_partial_delivery_at_the_exact_tip_leaves_the_ticket_open(self, origins: Path) -> None:
        ticket = _ticket(["team/client"])
        checkout = _checkout(ticket, origins, "team/client")
        head = _grade(Rubric.populate(ticket, [_CRITERIA[0]]), checkout)
        ticket.record_anti_vacuity_attestation(head, "Only the first criterion is covered.", [], no_new_tests=True)
        assert not _decision(ticket)[0]

    def test_an_attested_mirror_of_the_same_project_cannot_confirm_delivery(self, origins: Path) -> None:
        ticket = _ticket(["team/client"])
        checkout = _checkout(ticket, origins, "team/client", host="github.com")
        head = _grade(Rubric.populate(ticket, list(_CRITERIA)), checkout)
        ticket.record_anti_vacuity_attestation(head, "The form accepts valid addresses.", ["test_form"])
        assert not _decision(ticket)[0]

    def test_an_unrelated_commit_preserves_delivery_but_a_revert_removes_it(self, origins: Path) -> None:
        ticket = _ticket(["team/client"])
        checkout = _checkout(ticket, origins, "team/client")
        reviewed = _grade(Rubric.populate(ticket, list(_CRITERIA)), checkout)
        (checkout / "manual").write_text("new chapter")
        run_git(checkout, "add", "manual")
        run_git(checkout, "commit", "-m", "extend the manual")
        remote = str(origins / "team/client.git")
        run_git(checkout, "push", remote, "HEAD:main")
        confirmed, evidence = _decision(ticket)
        assert confirmed
        assert any(run_git(checkout, "rev-parse", "HEAD") in entry for entry in evidence)
        run_git(checkout, "revert", "--no-edit", reviewed)
        run_git(checkout, "push", remote, "HEAD:main")
        assert not _decision(ticket)[0]

    def test_all_repositories_must_have_a_readable_and_verified_default_branch(self, origins: Path) -> None:
        repos = ["team/client", "team/server"]
        ticket = _ticket(repos)
        rubric = Rubric.populate(ticket, list(_CRITERIA))
        client = _grade(rubric, _checkout(ticket, origins, repos[0]))
        assert not _decision(ticket)[0]
        server = _grade(rubric, _checkout(ticket, origins, repos[1]))
        confirmed, evidence = _decision(ticket)
        assert confirmed
        for repo, head in zip(repos, [client, server], strict=True):
            assert any(repo in entry and head in entry for entry in evidence)
        (origins / "team/server.git").rename(origins / "team/offline.git")
        assert not _decision(ticket)[0]

    def test_consuming_the_merge_clear_keeps_each_repositorys_delivery(self, origins: Path) -> None:
        ticket = _ticket(["team/client", "team/server"])
        rubric = Rubric.populate(ticket, list(_CRITERIA))
        for repo in ticket.repos:
            head = _grade(rubric, _checkout(ticket, origins, repo))
            _consume_head_evidence(ticket, head)
        assert _decision(ticket)[0]

    def test_a_dependency_already_present_at_the_plan_base_is_still_required(self, origins: Path) -> None:
        ticket = _ticket(["team/client"])
        checkout = _checkout(ticket, origins, "team/client")
        base = run_git(checkout, "rev-parse", "HEAD")
        PlanArtifact.objects.create(ticket=ticket, plan_text="add remaining message", base_sha=base)
        (checkout / "message").write_text("Invalid address")
        run_git(checkout, "add", "message")
        run_git(checkout, "commit", "-m", "finish the second criterion")
        _grade(Rubric.populate(ticket, list(_CRITERIA)), checkout, ("form", "message"))
        remote = str(origins / "team/client.git")
        run_git(checkout, "push", remote, "HEAD:main")
        assert _decision(ticket)[0]
        run_git(checkout, "revert", "--no-edit", base)
        run_git(checkout, "push", remote, "HEAD:main")
        assert not _decision(ticket)[0]

    def test_an_existing_manual_can_change_after_review_without_a_plan_base(self, origins: Path) -> None:
        ticket = _ticket(["team/client"])
        checkout = _checkout(ticket, origins, "team/client")
        (checkout / "manual").write_text("intro")
        run_git(checkout, "add", "manual")
        run_git(checkout, "commit", "-m", "write the manual")
        (checkout / "form").write_text("Validate addresses")
        run_git(checkout, "commit", "-am", "implement validation")
        _grade(Rubric.populate(ticket, list(_CRITERIA)), checkout)
        (checkout / "manual").write_text("another chapter")
        run_git(checkout, "commit", "-am", "extend the manual")
        run_git(checkout, "push", str(origins / "team/client.git"), "HEAD:main")
        assert _decision(ticket)[0]

    @pytest.mark.parametrize("change", ["repo", "revert", "issue"])
    def test_both_verdict_readers_recheck_delivery_before_reassessment(self, origins: Path, change: str) -> None:
        ticket = _ticket(["team/client"])
        ticket.state = Ticket.State.WORK_STARTED
        ticket.save(update_fields=["state"])
        task = create_phase_task(ticket, phase="planning", agent_id="t", reason="plan it")
        checkout = _checkout(ticket, origins, "team/client")
        head = _grade(Rubric.populate(ticket, list(_CRITERIA)), checkout)
        forge = IssueForge(description=_BODY)
        assert _decision(ticket, forge)[0]
        with (
            answering(forge),
            patch.object(
                type(get_overlay_for_ticket(ticket)),
                "repo_clone_url",
                side_effect=lambda repo: f"https://gitlab.com/{repo}.git",
            ),
        ):
            assert wanted_refusal(ticket)
            assert not Task.objects.filter(relevant_q(), pk=task.pk).exists()
            if change == "repo":
                ticket.repos.append("team/server")
                ticket.save(update_fields=["repos"])
            elif change == "revert":
                run_git(checkout, "revert", "--no-edit", head)
                run_git(checkout, "push", str(origins / "team/client.git"), "HEAD:main")
            else:
                forge.description += "\n- Accept addresses with an international domain"
            admission = wanted_refusal(ticket) is None
            dispatch = Task.objects.filter(relevant_q(), pk=task.pk).exists()
            assert (admission, dispatch) == (True, True)

    def test_a_git_timeout_keeps_tasks_for_the_unverified_ticket_relevant(self, origins: Path) -> None:
        ticket = _ticket(["team/client"])
        ticket.state = Ticket.State.WORK_STARTED
        ticket.save(update_fields=["state"])
        task = create_phase_task(ticket, phase="planning", agent_id="t", reason="plan it")
        _grade(Rubric.populate(ticket, list(_CRITERIA)), _checkout(ticket, origins, "team/client"))
        forge = IssueForge(description=_BODY)
        assert _decision(ticket, forge)[0]

        def time_out_listing(
            argv: Sequence[str], *, timeout: float, env: dict[str, str] | None, expected_codes: Iterable[int] | None
        ) -> subprocess.CompletedProcess[str]:
            if "ls-remote" in argv:
                raise subprocess.TimeoutExpired(argv, timeout)
            return run_bounded_group(argv, timeout=timeout, env=env, expected_codes=expected_codes)

        with (
            answering(forge),
            patch.object(
                type(get_overlay_for_ticket(ticket)),
                "repo_clone_url",
                return_value="https://gitlab.com/team/client.git",
            ),
            patch("teatree.utils.git_forge.run_bounded_group", side_effect=time_out_listing),
        ):
            assert Task.objects.filter(relevant_q(), pk=task.pk).exists()
            assert wanted_refusal(ticket) is None

    def test_a_timed_out_default_tree_read_is_a_failed_read_not_a_missing_delivery(self, origins: Path) -> None:
        ticket = _ticket(["team/client"])
        _grade(Rubric.populate(ticket, list(_CRITERIA)), _checkout(ticket, origins, "team/client"))
        issue = {"state": "opened", "description": _BODY}

        def time_out_listing(
            argv: Sequence[str], *, timeout: float, env: dict[str, str] | None, expected_codes: Iterable[int] | None
        ) -> subprocess.CompletedProcess[str]:
            if "ls-remote" in argv:
                raise subprocess.TimeoutExpired(argv, timeout)
            return run_bounded_group(argv, timeout=timeout, env=env, expected_codes=expected_codes)

        with patch.object(
            type(get_overlay_for_ticket(ticket)), "repo_clone_url", return_value="https://gitlab.com/team/client.git"
        ):
            assert delivered_on_default_branch(ticket, issue) is True
            with (
                patch("teatree.utils.git_forge.run_bounded_group", side_effect=time_out_listing),
                pytest.raises((subprocess.TimeoutExpired, ValueError)),
            ):
                delivered_on_default_branch(ticket, issue)

    def test_a_repository_with_no_checkout_is_a_configuration_fault_not_a_failed_read(self, origins: Path) -> None:
        ticket = _ticket(["team/client"])
        _grade(Rubric.populate(ticket, list(_CRITERIA)), _checkout(ticket, origins, "team/client"))
        ticket.worktrees.all().delete()

        with (
            patch.object(
                type(get_overlay_for_ticket(ticket)),
                "repo_clone_url",
                return_value="https://gitlab.com/team/client.git",
            ),
            pytest.raises(default_branch_delivery.DeliveryConfigurationError, match="team/client"),
        ):
            delivered_on_default_branch(ticket, {"state": "opened", "description": _BODY})

    def test_reviewed_delivery_survives_consuming_the_merge_evidence(self, origins: Path) -> None:
        repo = "team/client"
        url = f"https://gitlab.com/{repo}/-/merge_requests/8"
        ticket = _ticket([repo])
        checkout = _checkout(ticket, origins, repo)
        head = run_git(checkout, "rev-parse", "HEAD")
        Rubric.populate(ticket, list(_CRITERIA))
        PullRequest.objects.create(ticket=ticket, url=url, repo=repo, iid="8")
        dispatch = AutoReviewDispatch.enqueue(slug=repo, pr_id=8, head_sha=head, pr_url=url, overlay=ticket.overlay)
        assert dispatch is not None
        task = dispatch.task
        assert task is not None
        task.claim(claimed_by="cold-reviewer")
        attempt = record_result_envelope(
            task,
            {
                "summary": "Reviewed both form requirements",
                "review_verdict": {
                    "verdict": "merge_safe",
                    "reviewed_sha": head,
                    "reviewer_identity": "cold-reviewer",
                    "gh_verify_result": "green",
                    "blast_class": "logic",
                    "findings": [],
                    "rubric_grades": [
                        {
                            "ordinal": ordinal,
                            "status": "pass",
                            "rationale": "unit: form",
                            "dependencies": ["form"],
                            "text_hash": criterion_text_hash(text),
                        }
                        for ordinal, text in enumerate(_CRITERIA)
                    ],
                },
                "anti_vacuity": {"ac_coverage": "Form validation", "proven_tests": ["test_form"]},
                "review_context": {
                    "work_item": url,
                    "documents": ["form requirements"],
                    "analysis": "Compared the validation and error reporting to the issue criteria.",
                },
            },
            phase="reviewing",
        )
        assert attempt.error == ""
        _consume_head_evidence(ticket, head)

        confirmed, evidence = _decision(ticket)
        assert confirmed
        assert f"{repo} default branch at {head}" in evidence

    def test_a_commit_shared_by_two_repositories_still_needs_two_reviews(self, origins: Path) -> None:
        ticket = _ticket(["team/client", "team/server"])
        client = _checkout(ticket, origins, "team/client")
        rubric = Rubric.populate(ticket, list(_CRITERIA))
        reviewed = _grade(rubric, client)
        server = _checkout(ticket, origins, "team/server")
        run_git(server, "fetch", str(client), reviewed)
        run_git(server, "push", "--force", str(origins / "team/server.git"), f"{reviewed}:main")
        assert not _decision(ticket)[0]

    def test_a_dependency_absent_at_review_cannot_confirm_the_exact_tip(self, origins: Path) -> None:
        ticket = _ticket(["team/client"])
        checkout = _checkout(ticket, origins, "team/client")
        _grade(Rubric.populate(ticket, list(_CRITERIA)), checkout, ("form", "message"))
        assert not _decision(ticket)[0]

    def test_delivery_survives_removal_of_the_merged_worktree(
        self, origins: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ticket = _ticket(["team/client"])
        checkout = _checkout(ticket, origins, "team/client")
        head = _grade(Rubric.populate(ticket, list(_CRITERIA)), checkout)
        _consume_head_evidence(ticket, head)
        clones = origins / "clones"
        monkeypatch.setenv("T3_WORKSPACE_DIR", str(clones))
        clone = clones / "team/client"
        clone.parent.mkdir(parents=True)
        checkout.rename(clone)
        assert _decision(ticket)[0]
