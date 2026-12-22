"""Path-based substrate classifier — label-independent substrate detection.

``blast_class`` is the orchestrator's (or a human's) judgment and defaults to
``logic``. Under ``autonomy = full`` a substrate diff mislabeled ``logic`` would
otherwise auto-merge silently. The path classifier makes the substrate guarantee
reliable: a diff touching a substrate path (``BLUEPRINT.md``, governance docs,
anything under ``src/teatree/core/merge/``) is substrate regardless of the label.

Pure-logic unit tests for :func:`diff_paths_are_substrate`; the model-method
integration (``is_substrate()`` consulting ``touched_paths``) is a thin DB test.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import MergeClear, merge_clear
from teatree.core.models.merge_clear import (
    _SUBSTRATE_PATH_PREFIXES,
    _SUBSTRATE_ROOT_ONLY_PREFIXES,
    diff_paths_are_substrate,
)
from teatree.deploy_layout import ENTRYPOINT, IMAGE_DIR
from teatree.loop.scanners.pr_sweep_substrate import pr_diff_is_substrate
from teatree.loop.scanners.pr_sweep_types import PrSummary
from tests._git_repo import run_git

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


class TestDiffPathsAreSubstrate:
    """The pure path classifier — no DB, no model instance."""

    def test_blueprint_root_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["BLUEPRINT.md"]) is True

    @pytest.mark.parametrize(
        "path",
        [
            "src/teatree/hooks/completion_claim_scanner.py",
            "scripts/hooks/check_quality_gates.py",
            "src/teatree/agents/runner.py",
            ENTRYPOINT,
        ],
    )
    def test_protected_execution_path_is_substrate(self, path: str) -> None:
        root = Path(__file__).resolve().parents[3]
        assert run_git(root, "ls-files", "--error-unmatch", path, check=False) == path
        assert diff_paths_are_substrate([path]) is True

    @pytest.mark.parametrize("path", [".github/workflows/ci.yml", ".github/actions/setup/action.yml"])
    def test_ci_workflow_and_action_paths_are_substrate(self, path: str) -> None:
        assert diff_paths_are_substrate([path]) is True

    @pytest.mark.parametrize(
        "path", ["deployment/deploy.sh", "src/teatree/agents/renderer.py", "scripts/hooksmith/check.py"]
    )
    def test_protected_execution_lookalike_is_not_substrate(self, path: str) -> None:
        assert diff_paths_are_substrate([path]) is False

    @pytest.mark.parametrize(
        "prefix",
        [
            "src/teatree/hooks/",
            "scripts/hooks/",
            "src/teatree/agents/runner.py",
            "src/teatree/agents/runner_",
            "src/teatree/agents/_runner",
            "deploy/",
        ],
    )
    def test_added_protected_family_has_tracked_paths(self, prefix: str) -> None:
        root = Path(__file__).resolve().parents[3]
        tracked = run_git(root, "ls-files").splitlines()
        paths = [path for path in tracked if path.startswith(prefix)]
        assert paths, prefix
        assert diff_paths_are_substrate(paths[:1]), prefix

    def test_blueprint_appendix_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["docs/blueprint/17-merge.md"]) is True

    def test_core_merge_dir_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["src/teatree/core/merge/authorization.py"]) is True

    def test_nested_under_core_merge_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["src/teatree/core/merge/sub/deep.py"]) is True

    def test_governance_claude_md_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["CLAUDE.md"]) is True

    def test_governance_agents_md_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["AGENTS.md"]) is True

    @pytest.mark.parametrize("path", ["skills/rules/RULES.md", "vendor/teatree/skills/rules/RULES.md"])
    def test_rules_file_is_substrate(self, path: str) -> None:
        assert diff_paths_are_substrate([path]) is True

    @pytest.mark.parametrize("path", ["skills/rules/RULES.md.bak", "skills/rules/references/asking-questions.md"])
    def test_rules_lookalikes_are_not_substrate(self, path: str) -> None:
        assert diff_paths_are_substrate([path]) is False

    def test_nested_governance_doc_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["src/teatree/core/CLAUDE.md"]) is True

    def test_trust_seam_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["src/teatree/core/review/head_provenance.py"]) is True

    @pytest.mark.parametrize(
        "path",
        [
            "src/teatree/merge_gates/own_mr_merge.py",
            "src/teatree/approvals/colleague_approval.py",
            "src/teatree/agent_sandbox/t3_routes.toml",
            "src/teatree/session_guard/deny_list.py",
            "src/teatree/merge_critic/critic_rounds.py",
            "src/teatree/forge_writer/guard.py",
            "src/teatree/forge_identity/ladder.py",
            "src/teatree/operators/first_admin.py",
            "src/teatree/mcp/access.py",
            "src/teatree/utils/git_containment/control_plane.py",
        ],
    )
    def test_what_decides_a_merge_an_approval_or_a_runs_reach_is_substrate(self, path: str) -> None:
        assert diff_paths_are_substrate([path]) is True

    @pytest.mark.parametrize("path", ["src/teatree/mcp/search.py", "src/teatree/utils/git_forge.py"])
    def test_a_neighbour_of_a_held_file_is_not(self, path: str) -> None:
        assert diff_paths_are_substrate([path]) is False

    def test_intake_decision_seam_is_substrate(self) -> None:
        # The ONE decision function that answers "who may the factory work for".
        assert diff_paths_are_substrate(["src/teatree/core/intake/factory_admission.py"]) is True

    def test_intake_scanner_seam_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["src/teatree/loop/scanners/issue_intake.py"]) is True

    def test_intake_wiring_seam_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["src/teatree/loop/scanner_factories.py"]) is True

    def test_every_intake_seam_is_named_in_the_prefix_list(self) -> None:
        """Anti-vacuity: each seam is substrate BECAUSE the prefix list names it.

        Dropping any one entry turns its assertion above RED — the guard cannot
        pass on a path that is no longer classified.
        """
        seams = (
            "src/teatree/core/intake/factory_admission.py",
            "src/teatree/loop/scanners/issue_intake.py",
            "src/teatree/core/review/head_provenance.py",
            "src/teatree/loop/scanner_factories.py",
        )
        assert set(seams) <= set(_SUBSTRATE_PATH_PREFIXES)

    def test_a_seam_dropped_from_the_prefix_list_is_no_longer_substrate(self) -> None:
        """The classifier has no fallback that would keep a dropped seam substrate."""
        without_intake = tuple(
            p for p in _SUBSTRATE_PATH_PREFIXES if p != "src/teatree/core/intake/factory_admission.py"
        )
        with patch.object(merge_clear, "_SUBSTRATE_PATH_PREFIXES", without_intake):
            assert diff_paths_are_substrate(["src/teatree/core/intake/factory_admission.py"]) is False

    def test_the_retired_intake_scanner_path_is_not_classified(self) -> None:
        """The deleted module must not linger in the prefix list as a dead assertion."""
        assert diff_paths_are_substrate(["src/teatree/loop/scanners/issue_implementer.py"]) is False

    def test_merge_classifier_module_is_substrate(self) -> None:
        # The module that DEFINES the trust boundary must class itself substrate:
        # a PR loosening this very classifier can no longer auto-merge as logic.
        assert diff_paths_are_substrate(["src/teatree/core/models/merge_clear.py"]) is True

    def test_review_verdict_record_is_substrate(self) -> None:
        # The cold-review record + maker!=checker guard is a trust seam.
        assert diff_paths_are_substrate(["src/teatree/core/models/review_verdict.py"]) is True

    def test_merge_safety_gate_is_substrate(self) -> None:
        # Every gate under core/gates/ enforces a merge/safety invariant.
        assert diff_paths_are_substrate(["src/teatree/core/gates/merge_guard.py"]) is True

    def test_schema_migration_is_substrate(self) -> None:
        # A schema change (incl. destructive DROP / data-rewrite) mutates the
        # durable governance store -> substrate, never a silent logic auto-merge
        # (a migration must never auto-merge).
        assert diff_paths_are_substrate(["src/teatree/core/migrations/0001_initial.py"]) is True

    def test_autonomy_config_is_substrate(self) -> None:
        # config/ holds the settings the factory governs itself with -> editing it changes how it does.
        assert diff_paths_are_substrate(["src/teatree/config/settings.py"]) is True

    def test_on_behalf_gate_is_substrate(self) -> None:
        assert diff_paths_are_substrate(["src/teatree/on_behalf_gate.py"]) is True

    def test_ordinary_cli_check_is_not_substrate(self) -> None:
        # A clearly-logic path (a doctor check) stays logic after the widening.
        assert diff_paths_are_substrate(["src/teatree/cli/doctor/checks.py"]) is False

    def test_ordinary_test_file_is_not_substrate(self) -> None:
        assert diff_paths_are_substrate(["tests/teatree_core/models/test_merge_clear_substrate_paths.py"]) is False

    def test_models_sibling_is_not_substrate(self) -> None:
        # The widening pins merge_clear.py / review_verdict.py exactly — an
        # unrelated model in core/models/ must NOT become substrate.
        assert diff_paths_are_substrate(["src/teatree/core/models/ticket.py"]) is False

    def test_config_lookalike_is_not_substrate(self) -> None:
        # config/ has a trailing slash -> a sibling like configuration.py or the
        # cli/config.py helper is not the autonomy-config package.
        assert diff_paths_are_substrate(["src/teatree/cli/config.py"]) is False
        assert diff_paths_are_substrate(["src/teatree/core/migrationsx/x.py"]) is False

    def test_safety_hooks_are_substrate(self) -> None:
        assert diff_paths_are_substrate(["hooks/scripts/question_gates.py"]) is True

    def test_trust_seam_lookalike_is_not_substrate(self) -> None:
        # ``head_provenance.py`` is pinned exactly — a sibling helper is not the seam.
        assert diff_paths_are_substrate(["src/teatree/core/review/head_provenance_helpers.py"]) is False
        assert diff_paths_are_substrate(["hooksmith/x.py"]) is False

    def test_ordinary_logic_path_is_not_substrate(self) -> None:
        assert diff_paths_are_substrate(["src/teatree/loop/scanners/pr_sweep.py"]) is False

    def test_ordinary_doc_path_is_not_substrate(self) -> None:
        assert diff_paths_are_substrate(["README.md", "docs/usage.md"]) is False

    def test_empty_paths_is_not_substrate(self) -> None:
        assert diff_paths_are_substrate([]) is False

    def test_mixed_diff_with_one_substrate_path_is_substrate(self) -> None:
        # A single substrate path in an otherwise-logic diff still classifies
        # the whole change as substrate — the guarantee is "touches substrate".
        assert diff_paths_are_substrate(["src/teatree/cli/x.py", "src/teatree/core/merge/x.py"]) is True

    def test_leading_slash_and_dotslash_are_normalized(self) -> None:
        assert diff_paths_are_substrate(["./src/teatree/core/merge/x.py"]) is True
        assert diff_paths_are_substrate(["/BLUEPRINT.md"]) is True

    def test_substring_lookalike_is_not_substrate(self) -> None:
        # ``BLUEPRINT.md.bak`` and a sibling dir that merely starts with the
        # same prefix must not be misclassified — match on path components.
        assert diff_paths_are_substrate(["docs/BLUEPRINT.md.bak"]) is False
        assert diff_paths_are_substrate(["src/teatree/core/merger/x.py"]) is False


class TestIsSubstrateConsultsTouchedPaths(TestCase):
    """``MergeClear.is_substrate()`` returns true on a substrate diff regardless of the label."""

    def _logic_clear(self) -> MergeClear:
        return MergeClear.objects.create(
            pr_id=4242,
            slug="souliane/teatree",
            reviewed_sha="a" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )

    def test_logic_clear_with_substrate_path_is_substrate(self) -> None:
        # The anti-vacuity test (c): blast_class left at the 'logic' default,
        # but the diff touches src/teatree/core/merge/ -> is_substrate() True.
        clear = self._logic_clear()
        assert clear.is_substrate() is False  # no paths attached yet
        clear.touched_paths = ("src/teatree/core/merge/authorization.py",)
        assert clear.is_substrate() is True

    def test_logic_clear_with_rules_file_is_substrate(self) -> None:
        clear = self._logic_clear()
        clear.touched_paths = ("skills/rules/RULES.md",)
        assert clear.is_substrate() is True

    def test_root_workflows_are_substrate_only_for_the_repo_that_owns_them(self) -> None:
        own = self._logic_clear()
        foreign = MergeClear.objects.create(
            pr_id=4245,
            slug="acme/shop",
            reviewed_sha="b" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )
        own.touched_paths = foreign.touched_paths = (".github/workflows/ci.yml",)

        assert own.is_substrate() is True
        assert foreign.is_substrate() is False

    def test_logic_clear_with_only_logic_paths_is_not_substrate(self) -> None:
        clear = self._logic_clear()
        clear.touched_paths = ("src/teatree/loop/scanners/pr_sweep.py",)
        assert clear.is_substrate() is False

    def test_self_governance_seam_holds_even_with_logic_label(self) -> None:
        # An autonomous PR that touches the trust seam is substrate
        # regardless of the 'logic' default — the factory cannot loosen its own
        # guardrails unattended; the CLEAR ping-and-holds for the owner.
        clear = self._logic_clear()
        clear.touched_paths = ("src/teatree/core/review/head_provenance.py",)
        assert clear.is_substrate() is True

    def test_substrate_label_is_substrate_even_with_logic_paths(self) -> None:
        clear = MergeClear.objects.create(
            pr_id=4243,
            slug="souliane/teatree",
            reviewed_sha="a" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.SUBSTRATE,
        )
        clear.touched_paths = ("src/teatree/loop/scanners/pr_sweep.py",)
        assert clear.is_substrate() is True

    def test_touched_paths_defaults_empty(self) -> None:
        clear = self._logic_clear()
        assert clear.touched_paths == ()

    def test_indeterminate_paths_fail_closed_to_substrate(self) -> None:
        # A logic-labelled CLEAR whose changed-path list could not be read to
        # completion (truncated/paginated/errored) can no longer be PROVEN
        # non-substrate — it holds as substrate rather than silently auto-merging.
        clear = self._logic_clear()
        assert clear.is_substrate() is False
        clear.substrate_paths_indeterminate = True
        assert clear.is_substrate() is True

    def test_substrate_paths_indeterminate_defaults_false(self) -> None:
        clear = self._logic_clear()
        assert clear.substrate_paths_indeterminate is False


# The literal is spelled out here rather than imported from ``teatree.paths`` so the
# test pins the shape a forge actually reports for this fork, and a wrong constant
# turns these RED instead of agreeing with itself.
_VENDORED = "vendor/teatree/"


def _concrete_path(prefix: str) -> str:
    """A changed-file path under *prefix* — the prefix itself when it already names a file."""
    return f"{prefix}x.py" if prefix.endswith("/") else prefix


class TestVendoredCorePathsAreSubstrate:
    """A forge reports paths relative to the WORKING-TREE root, so a fork's core arrives vendored."""

    @pytest.mark.parametrize("prefix", _SUBSTRATE_PATH_PREFIXES)
    def test_vendored_form_of_every_prefix_is_substrate(self, prefix: str) -> None:
        assert diff_paths_are_substrate([_VENDORED + _concrete_path(prefix)]) is True

    @pytest.mark.parametrize("prefix", _SUBSTRATE_PATH_PREFIXES)
    def test_unvendored_form_of_every_prefix_stays_substrate(self, prefix: str) -> None:
        # A vendoring fork's own repo root carries its OWN hooks/ and docs/blueprint/,
        # so widening to the stripped form must not cost the as-reported form.
        assert diff_paths_are_substrate([_concrete_path(prefix)]) is True

    def test_a_gate_under_vendored_core_is_substrate(self) -> None:
        assert diff_paths_are_substrate([f"{_VENDORED}src/teatree/core/gates/design_critic_gate.py"]) is True

    def test_a_vendor_dir_that_is_not_the_core_root_is_not_stripped(self) -> None:
        assert diff_paths_are_substrate(["some/other/vendor/src/teatree/core/gates/x.py"]) is False

    def test_a_sibling_vendored_checkout_is_not_stripped(self) -> None:
        assert diff_paths_are_substrate(["vendor/teatree-fork/src/teatree/core/gates/x.py"]) is False

    def test_stripping_does_not_promote_an_ordinary_vendored_path(self) -> None:
        assert diff_paths_are_substrate([f"{_VENDORED}src/teatree/cli/doctor/checks.py"]) is False

    def test_stripping_does_not_promote_a_vendored_test_file(self) -> None:
        assert diff_paths_are_substrate([f"{_VENDORED}tests/teatree_core/test_x.py"]) is False


class TestVendoredCoreReachesBothMergeRoutes(TestCase):
    """The CLEAR path and the solo sweep read one rule, so they cannot diverge on one diff."""

    def test_logic_clear_touching_vendored_core_is_substrate(self) -> None:
        clear = MergeClear.objects.create(
            pr_id=4244,
            slug="a-fork/vendors-teatree",
            reviewed_sha="a" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )
        clear.touched_paths = (f"{_VENDORED}src/teatree/core/models/merge_clear.py",)
        assert clear.is_substrate() is True

    def test_solo_sweep_agrees_the_same_diff_is_substrate(self) -> None:
        pr = PrSummary(
            slug="a-fork/vendors-teatree",
            number=4244,
            head_sha="b" * 40,
            is_draft=False,
            has_changes_requested=False,
        )
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths",
            return_value=[f"{_VENDORED}src/teatree/core/models/merge_clear.py"],
        ):
            assert pr_diff_is_substrate(pr) is True

    def test_solo_sweep_holds_rules_file(self) -> None:
        pr = PrSummary(
            slug="a-fork/vendors-teatree", number=4244, head_sha="b" * 40, is_draft=False, has_changes_requested=False
        )
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths",
            return_value=["skills/rules/RULES.md"],
        ):
            assert pr_diff_is_substrate(pr) is True


_WORKFLOW = ".github/workflows/ci.yml"


class TestRootOnlyExecutionPathsBindToTheOwningRepo:
    """Workflow, action, deploy and hook-script paths are governance only at the repository that owns them."""

    @pytest.mark.parametrize("prefix", _SUBSTRATE_ROOT_ONLY_PREFIXES)
    def test_the_owning_repo_holds_every_root_only_prefix(self, prefix: str) -> None:
        assert diff_paths_are_substrate([_concrete_path(prefix)], repo_slug="souliane/teatree") is True

    @pytest.mark.parametrize("prefix", _SUBSTRATE_ROOT_ONLY_PREFIXES)
    def test_a_foreign_repo_does_not_inherit_a_root_only_prefix(self, prefix: str) -> None:
        assert diff_paths_are_substrate([_concrete_path(prefix)], repo_slug="acme/shop") is False

    def test_the_owning_slug_matches_whatever_its_case(self) -> None:
        assert diff_paths_are_substrate([_WORKFLOW], repo_slug="Souliane/Teatree") is True

    @pytest.mark.parametrize("slug", ["", "local-checkout"])
    def test_a_slug_without_an_owner_is_the_local_root(self, slug: str) -> None:
        assert diff_paths_are_substrate([_WORKFLOW], repo_slug=slug) is True

    def test_a_workflow_under_vendored_core_counts_for_the_vendoring_repo(self) -> None:
        assert diff_paths_are_substrate([f"{_VENDORED}{_WORKFLOW}"], repo_slug="a-fork/vendors-teatree") is True

    def test_the_vendoring_repos_own_workflow_stays_its_own(self) -> None:
        assert diff_paths_are_substrate([_WORKFLOW], repo_slug="a-fork/vendors-teatree") is False

    @pytest.mark.parametrize(
        "path",
        [
            "scripts/hooks/check_gate_relaxation.py",
            "scripts/hooks/refuse-push-to-foreign-mr.sh",
            f"{IMAGE_DIR}/base-tag.sh",
        ],
    )
    def test_the_repo_that_holds_core_at_its_root_owns_the_hook_and_deploy_scripts(self, path: str) -> None:
        assert diff_paths_are_substrate([path], repo_slug="souliane/teatree") is True

    def test_the_solo_sweep_scopes_root_only_paths_by_the_pr_repo(self) -> None:
        def pr_in(slug: str) -> PrSummary:
            return PrSummary(slug=slug, number=4245, head_sha="b" * 40, is_draft=False, has_changes_requested=False)

        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths", return_value=[_WORKFLOW]):
            assert pr_diff_is_substrate(pr_in("souliane/teatree")) is True
            assert pr_diff_is_substrate(pr_in("acme/shop")) is False
