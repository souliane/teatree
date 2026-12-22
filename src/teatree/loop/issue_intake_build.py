"""The one builder of an overlay's issue-intake scanner, and the read-only preview of what it would take."""

from django.db import transaction

from teatree.backends.gitlab import GitLabCodeHost
from teatree.core.backend_factory import OverlayBackends, iter_overlay_backends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.intake import factory_admission
from teatree.core.intake.github_intake_host import intake_github_host
from teatree.core.overlay_repos import default_intake_scope
from teatree.loop.scanners.issue_intake import IntakeDecision, IssueIntakeScanner
from teatree.utils.forge import FORGE_HOSTS


def build_intake_scanner(
    backend: OverlayBackends, code_host: CodeHostBackend, *, can_claim: bool, max_concurrent: int
) -> IssueIntakeScanner:
    forge_url = (
        code_host.client.base_url
        if isinstance(code_host, GitLabCodeHost)
        else f"https://{FORGE_HOSTS.get(getattr(code_host, 'forge', ''), '')}"
    )
    identities, projects = default_intake_scope(backend.overlay, forge_url)
    return IssueIntakeScanner(
        host=code_host,
        overlay_name=backend.name,
        umbrella_labels=factory_admission.resolve_umbrella_labels(backend.name),
        identities=backend.identities,
        factory_identities=identities,
        exclude_labels=backend.exclude_labels,
        repo_slugs=projects,
        can_claim=can_claim,
        max_concurrent=max_concurrent,
    )


def preview_intake() -> list[tuple[str, IntakeDecision]]:
    """Every overlay's assigned issues with the decision a tick would take, read from the forge and written nowhere."""
    decisions: list[tuple[str, IntakeDecision]] = []
    # An overlay's refusal records its notice as it decides; the preview keeps none of it.
    with transaction.atomic():
        for backend in iter_overlay_backends():
            if (code_host := backend.host or intake_github_host(backend.overlay)) is None:
                continue
            scanner = build_intake_scanner(backend, code_host, can_claim=False, max_concurrent=0)
            decisions.extend((backend.name, decision) for decision in scanner.preview())
        transaction.set_rollback(True)
    return decisions
