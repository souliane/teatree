"""PR creation refuses a RULES.md diff that drops an unnamed clause and owes a rubric row for any RULES.md edit."""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import PullRequestSpec
from teatree.core.gates.pr_creation_refusal import pr_publication_refusal, pr_text_refusal, seed_rules_rubric_row
from teatree.core.management.commands import _ensure_pr as ensure_pr_mod
from teatree.core.management.commands._ensure_pr import create_or_defer_pr, defer_unpushed_pr
from teatree.core.management.commands._ensure_pr_result import EnsurePrResult
from teatree.core.modelkit import gate_registry
from teatree.core.models import Rubric, Ticket
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.models.pending_pull_request import PendingPullRequest
from teatree.quality.rule_clauses import RUBRIC_ROW, RULES_PATH
from teatree.utils.run import run_checked
from tests.conformance._src_tree import calls, every_src_module
from tests.teatree_core.pr_command._shared import _MOCK_OVERLAY
from tests.teatree_core.test_ensure_pr import NonAssignableHost

BRANCH = "docs/9-rules"
REMOTE = "git@github.com:souliane/teatree.git"
OLD_RULES = "# Rules\n\n0. **Alpha rule:** First clause one. Second clause two.\n"
DROPPED = "# Rules\n\n0. **Alpha rule:** First clause one.\n"
GROWN = "# Rules\n\n0. **Alpha rule:** First clause one. Second clause two. Third clause three.\n"
PR_URL = "https://github.com/souliane/teatree/pull/9999"
RECORDED = "every summary written about a request must use the author's own words and never copy the message"


def _rules_repo(tmp_path: Path, *, edited: str | None, message: str = "docs(rules): edit") -> Path:
    origin = tmp_path / "origin.git"
    run_checked(["git", "init", "--bare", "-b", "main", str(origin)])
    work = tmp_path / "work"
    run_checked(["git", "init", "-b", "main", str(work)])
    run_checked(["git", "config", "user.email", "t@example.com"], cwd=work)
    run_checked(["git", "config", "user.name", "agent"], cwd=work)
    run_checked(["git", "remote", "add", "origin", str(origin)], cwd=work)
    rules = work / RULES_PATH
    rules.parent.mkdir(parents=True)
    rules.write_text(OLD_RULES)
    run_checked(["git", "add", "-A"], cwd=work)
    run_checked(["git", "commit", "-m", "seed"], cwd=work)
    run_checked(["git", "push", "-u", "origin", "main"], cwd=work)
    run_checked(["git", "checkout", "-b", BRANCH], cwd=work)
    if edited is None:
        (work / "other.py").write_text("x = 1\n")
    else:
        rules.write_text(edited)
    run_checked(["git", "add", "-A"], cwd=work)
    run_checked(["git", "commit", "-m", message], cwd=work)
    return work


def _spec(repo: Path) -> PullRequestSpec:
    return PullRequestSpec(
        repo=str(repo), branch=BRANCH, title="docs(rules): edit", description="Body.", target_branch="main"
    )


class TestAPlaceholderLinkIsRefusedAtCreation(TestCase):
    def test_a_title_citing_the_internal_placeholder_link_is_refused(self) -> None:
        refusal = pr_text_refusal(
            title="feat(brief): rules (https://t3.invalid/factory/loop/issues/1#directive-impl=4)",
            description="Body.",
        )
        assert refusal is not None
        assert "placeholder link" in refusal

    def test_a_title_without_a_link_opens(self) -> None:
        assert pr_text_refusal(title="feat(brief): rules reach every brief", description="Body.") is None


class TestRuleClauseRefusalAtCreation(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._tmp_path = tmp_path
        monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_a, **_k: False)

    def test_a_dropped_unnamed_clause_is_refused_before_the_forge_create(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=DROPPED)
        host = NonAssignableHost()

        result = ensure_pr_mod._open_pr(host, _spec(repo), remote=REMOTE, owning_ticket=None)

        assert "Second clause two." in result.get("error", "")
        assert host.created_specs == []

    def test_the_refusal_stands_end_to_end_through_create_or_defer_pr(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=DROPPED)
        host = NonAssignableHost()
        with (
            patch.object(ensure_pr_mod, "code_host_for_repo_from_overlay", return_value=host),
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
        ):
            result = create_or_defer_pr(str(repo), BRANCH)

        assert "Second clause two." in result.get("error", "")
        assert host.created_specs == []

    def test_a_trailer_naming_the_dropped_clause_lets_the_pr_open(self) -> None:
        repo = _rules_repo(
            self._tmp_path, edited=DROPPED, message="docs(rules): trim\n\nRule-clause-removed: Second clause two."
        )
        host = NonAssignableHost()

        result = ensure_pr_mod._open_pr(host, _spec(repo), remote=REMOTE, owning_ticket=None)

        assert result.get("url") == PR_URL
        assert len(host.created_specs) == 1

    def test_keeping_every_clause_lets_the_pr_open(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=GROWN)
        host = NonAssignableHost()

        result = ensure_pr_mod._open_pr(host, _spec(repo), remote=REMOTE, owning_ticket=None)

        assert result.get("url") == PR_URL

    def test_a_path_that_is_not_a_repository_does_not_block_creation(self) -> None:
        host = NonAssignableHost()
        spec = PullRequestSpec(repo=str(self._tmp_path / "missing"), branch=BRANCH, title="t", description="d")

        result = ensure_pr_mod._open_pr(host, spec, remote=REMOTE, owning_ticket=None)

        assert result.get("url") == PR_URL


class TestOwnerWordsRefusalAtCreation(TestCase):
    """A PR whose title or description reproduces the owner's recorded words is refused on a private target too."""

    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._tmp_path = tmp_path
        monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_a, **_k: False)
        monkeypatch.setattr("teatree.core.publishing.owner_words.get_all_overlays", dict)
        OwnerGrant.objects.create(quote=RECORDED, source="slack:C1:1.1", recorded_by="t", quote_found=True)

    def _assert_refused_and_still_owed(self, result: dict, repo: Path) -> None:
        assert "own words" in result.get("error", "")
        assert RECORDED not in result.get("error", "")
        assert result.get("owed") is True
        owed = PendingPullRequest.objects.get(repo_path=str(repo.resolve()), branch=BRANCH)
        assert RECORDED not in f"{owed.reason}{owed.spec}"

    def test_a_description_that_reproduces_the_recorded_words_is_refused_and_the_pr_stays_owed(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=None)
        host = NonAssignableHost()
        spec = PullRequestSpec(
            repo=str(repo), branch=BRANCH, title="feat: x", description=f"> {RECORDED}", target_branch="main"
        )

        result = ensure_pr_mod._open_pr(host, spec, remote=REMOTE, owning_ticket=None)

        self._assert_refused_and_still_owed(dict(result), repo)
        assert host.created_specs == []
        owed = PendingPullRequest.objects.get(repo_path=str(repo.resolve()), branch=BRANCH)
        assert "own words" in owed.reason

    def test_a_first_push_whose_commit_reproduces_the_recorded_words_is_refused_and_the_pr_stays_owed(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=None, message=f"feat: x\n\n> {RECORDED}")
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            result = defer_unpushed_pr(str(repo), BRANCH)

        self._assert_refused_and_still_owed(dict(result), repo)

    def test_a_paraphrased_description_opens_the_pr(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=None)
        host = NonAssignableHost()
        spec = PullRequestSpec(
            repo=str(repo),
            branch=BRANCH,
            title="feat: x",
            description="Summaries are paraphrased.",
            target_branch="main",
        )

        result = ensure_pr_mod._open_pr(host, spec, remote=REMOTE, owning_ticket=None)

        assert result.get("url") == PR_URL


class TestRulesRubricRow(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._tmp_path = tmp_path
        monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_a, **_k: False)

    def _criteria(self, ticket: Ticket) -> list[str]:
        rubric = Rubric.objects.active_for_ticket(ticket)
        return [] if rubric is None else list(rubric.criteria.values_list("text", flat=True))

    def test_a_pr_touching_the_rules_file_owes_the_clause_row(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=GROWN)
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/souliane/teatree/issues/9")

        seed_rules_rubric_row(ticket, _spec(repo))

        assert self._criteria(ticket) == [RUBRIC_ROW]

    def test_the_clause_row_is_owed_before_the_pr_defers_for_its_self_review(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=GROWN)
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/souliane/teatree/issues/9")
        host = NonAssignableHost()
        with (
            patch.object(ensure_pr_mod, "code_host_for_repo_from_overlay", return_value=host),
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch.object(ensure_pr_mod, "_ticket_for_branch", return_value=ticket),
            patch.object(ensure_pr_mod, "_owning_ticket_pre_create_gate", return_value=None),
            patch.object(ensure_pr_mod, "_self_review_deferral", return_value=EnsurePrResult(error="self-review owed")),
        ):
            result = create_or_defer_pr(str(repo), BRANCH)

        assert result.get("error") == "self-review owed"
        assert host.created_specs == []
        assert self._criteria(ticket) == [RUBRIC_ROW]

    def test_a_pr_not_touching_the_rules_file_owes_no_row(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=None)
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/souliane/teatree/issues/9")

        seed_rules_rubric_row(ticket, _spec(repo))

        assert self._criteria(ticket) == []


class TestDeferralRefusalAtCreation(TestCase):
    OPEN = 12

    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._tmp_path = tmp_path
        monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_a, **_k: False)
        monkeypatch.setattr("teatree.core.publishing.owner_words.get_all_overlays", dict)

    def setUp(self) -> None:
        registry = patch.dict(gate_registry._REGISTRY)
        registry.start()
        self.addCleanup(registry.stop)
        gate_registry.register_resolver(gate_registry.OPEN_OBLIGATION, lambda pk: pk == self.OPEN)

    def test_a_description_that_defers_work_is_refused_and_owed_for_its_own_cause_not_the_owners_words(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=None)
        host = NonAssignableHost()
        spec = PullRequestSpec(
            repo=str(repo),
            branch=BRANCH,
            title="feat: x",
            description="The retry budget is a follow-up.",
            target_branch="main",
        )

        result = dict(ensure_pr_mod._open_pr(host, spec, remote=REMOTE, owning_ticket=None))

        owed = PendingPullRequest.objects.get(repo_path=str(repo.resolve()), branch=BRANCH)
        assert result["owed"] is True
        assert "defers work" in str(result["error"])
        assert "obligation" in owed.reason
        assert "owner" not in owed.reason
        assert host.created_specs == []

    def test_the_same_description_citing_an_open_obligation_opens_the_pr(self) -> None:
        repo = _rules_repo(self._tmp_path, edited=None)
        host = NonAssignableHost()
        spec = PullRequestSpec(
            repo=str(repo),
            branch=BRANCH,
            title="feat: x",
            description=f"The retry budget is a follow-up (obligation:{self.OPEN}).",
            target_branch="main",
        )

        result = ensure_pr_mod._open_pr(host, spec, remote=REMOTE, owning_ticket=None)

        assert result.get("url") == PR_URL


def test_the_findings_of_a_pr_text_are_judged_in_the_gate_home_only() -> None:
    judging = {path for path, tree in every_src_module() if calls(tree, "refusal_for_pr_generic_findings")}

    assert judging == {"teatree/core/gates/pr_creation_refusal.py"}


class TestThePublicationCheck(TestCase):
    def test_a_text_whose_words_pass_is_judged_by_the_findings_of_its_target(self) -> None:
        with patch(
            "teatree.core.gates.pr_creation_refusal.refusal_for_pr_generic_findings", return_value="generic:email"
        ) as findings:
            refused = pr_publication_refusal(
                title="feat: x", description="body", remote="https://gitlab.com/acme/w.git"
            )

        assert refused == "generic:email"
        assert findings.call_args.kwargs == {
            "title": "feat: x",
            "description": "body",
            "target_repo": "https://gitlab.com/acme/w.git",
            "forge": "gitlab",
        }
