"""The composed overlay class.

It inherits from ``OverlayBase`` and the per-concern hook classes; each hook signature is declared once, on the
hook class that implements the core contract. The provisioning hooks that remain live here beside the composition.
"""

from pathlib import Path
from typing import TYPE_CHECKING, override

from django.utils import timezone

from teatree.colleague_review import broadcast_links
from teatree.core.overlay import OverlayBase, ProvisionStep
from teatree.incidents import handover_delivery
from teatree.paths import teatree_source_root
from teatree.seam_default.config import DefaultMetadataHooks, DefaultOverlayConfig
from teatree.seam_default.connectors_facet import _DefaultConnectorHooks
from teatree.seam_default.database_facet import DeclaredDatabaseHooks
from teatree.seam_default.repos import clone_url, declared_repos
from teatree.seam_default.review_facet import _DefaultReviewHooks
from teatree.seam_default.runtime_facet import _DefaultRuntimeHooks
from teatree.secret_store.secret_manager import MountedSecretStore
from teatree.ticket_intake import factory_instance

if TYPE_CHECKING:
    from teatree.agents.result_schema import AgentResult
    from teatree.cleanup_proof.removal_verdict import Verdict
    from teatree.core.cleanup.unshipped_work import UnshippedWork
    from teatree.core.factory.health_signal import HealthSignal
    from teatree.core.models import DeferredQuestion, Task, Worktree


class CleanupProof:
    @staticmethod
    def probe(checkout: Path) -> "UnshippedWork":
        from teatree.cleanup_proof.capture import probe_what_the_proof_judges

        return probe_what_the_proof_judges(checkout)

    @staticmethod
    def removal_refusal(clone: Path, checkout: Path, branch: str | None, row: "Worktree | None", *, sweep: bool) -> str:
        from teatree.cleanup_proof.removal_verdict import Removal, assess_removal

        return assess_removal(Removal(clone, checkout, branch, row), sweep=sweep).sentence()

    @staticmethod
    def working_files(checkout: Path) -> "Verdict":
        from teatree.cleanup_proof.removal_verdict import assess_working_files

        return assess_working_files(checkout)

    @staticmethod
    def row_refusal(worktree: "Worktree", workspace: Path) -> str:
        from teatree.cleanup_proof import call_sites

        return call_sites.row_refusal(worktree, workspace)

    @staticmethod
    def prune_refusal(clone: str, name: str, wt_path: str, *, dry_run: bool) -> str:
        from teatree.cleanup_proof import call_sites

        return call_sites.prune_refusal(clone, name, wt_path, dry_run=dry_run)

    @staticmethod
    def provisioning_refusal(clone: Path, checkout: Path, branch: str | None) -> str:
        from teatree.cleanup_proof import call_sites

        return call_sites.provisioning_refusal(clone, checkout, branch)

    @staticmethod
    def relocation_refusal(checkout: Path, branch: str) -> str:
        from teatree.cleanup_proof import call_sites

        return call_sites.relocation_refusal(checkout, branch)


class _DefaultProvisioningHooks(DeclaredDatabaseHooks):
    """Worktree setup and environment concern."""

    cleanup_proof = CleanupProof()
    secret_store = MountedSecretStore()


class DefaultOverlay(
    _DefaultProvisioningHooks,
    _DefaultRuntimeHooks,
    _DefaultReviewHooks,
    _DefaultConnectorHooks,
    DefaultMetadataHooks,
    OverlayBase,
):
    django_app: str | None = None

    @override
    def owner_question_problems(self, row: "DeferredQuestion") -> list[str]:
        from teatree.started_tickets import recovery

        return recovery.owner_question_problems(row)

    @override
    def owner_words(self) -> list[str | frozenset[str]]:
        from teatree.owner_asks import words

        return words.owner_words()

    @override
    def deterministic_phase_result(self, task: "Task") -> "AgentResult | None":
        from teatree.merge_gates.ci_testing_evidence import ci_testing_result

        return ci_testing_result(task)

    def __init__(self) -> None:
        self.config = DefaultOverlayConfig()

    # ── Provisioning hooks ───────────────────────────────────────────────

    @override
    def get_provision_steps(self, worktree: "Worktree") -> list[ProvisionStep]:
        return []

    # ── Repo + eval hooks ────────────────────────────────────────────────

    @override
    def get_repos(self) -> list[str]:
        return list(declared_repos().names)

    @override
    def repo_clone_url(self, repo_name: str) -> str:
        """The declared repository's https remote on its forge, with no credential; empty for a name not declared."""
        from teatree.core.forge_host_factory import ref_forge

        if not (project_path := declared_repos().project_path_by_name.get(repo_name, "")):
            return ""
        return clone_url(project_path, forge=ref_forge(project_path), gitlab_api=self.config.get_gitlab_url())

    @override
    def get_eval_scenarios_dir(self) -> Path | None:
        scenarios = teatree_source_root() / "evals" / "specs"
        return scenarios if scenarios.is_dir() else None

    @override
    def get_status_counts(self) -> dict[str, int]:
        from teatree.owner_asks.report import obligation_counts, obligation_fields

        return obligation_fields(obligation_counts(timezone.now()))

    @override
    def get_health_signals(self) -> list["HealthSignal"]:
        """One signal per aged unclaimed hand-off.

        One more while this box has no valid factory instance name, and one while review-request links
        sit in repositories the bot cannot read. The hand-off check is two local DB reads (`count()` and `first()`).
        One per review blocker the sweep reported and one per halt card the owner never received.
        """
        from teatree.owner_asks import health as owner_ask_health
        from teatree.started_tickets import health as ticket_health

        return [
            *handover_delivery.health_signals(),
            *owner_ask_health.health_signals(),
            *broadcast_links.health_signals(),
            *factory_instance.health_signals(self.config),
            *ticket_health.blocker_signals(),
            *ticket_health.undelivered_halt_signals(),
        ]
