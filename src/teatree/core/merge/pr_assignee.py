"""The people and labels a merge request opens with: the assignee, the reviewers and the labels.

Both PR-creation chokepoints (``ShipExecutor.build_pr_spec`` and the
orphan-branch ``create_or_defer_pr``) resolved the assignee as the raw
host-token login, unvalidated. A pull-only PAT resolves to a login that is
NOT assignable on the target repo, and ``gh pr create --assignee <login>``
then fails the whole create.

The resolver consults the admins' registered handles on the host's own forge first, then
falls back to the host-token login, and
returns the first candidate that is actually assignable on the repo. When
none is assignable it degrades to an unassigned PR (``""``) instead of a
failed create.
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING

from django.apps import apps
from django.db import OperationalError, ProgrammingError

from teatree.core.backend_protocols import CodeHostBackend

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase


def resolve_pr_assignee(host: CodeHostBackend, *, repo: str) -> str:
    for candidate in _assignee_candidates(host):
        if host.is_assignable(repo=repo, login=candidate):
            return candidate
    return ""


def _assignee_candidates(host: CodeHostBackend) -> list[str]:
    seen: set[str] = set()
    candidates: list[str] = []
    for handle in (*_registry_handles(host.forge), host.current_user()):
        cleaned = handle.strip()
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            candidates.append(cleaned)
    return candidates


def _registry_handles(forge: str) -> list[str]:
    try:
        return apps.get_model("core", "OperatorIdentity").objects.admins().filter(platform=forge).forge_handles()
    except (OperationalError, ProgrammingError, RuntimeError):
        # Pre-migration / DB-unreachable window: the registry is a preference layer,
        # never load-bearing for opening the PR, so fall through to the host-token
        # login.
        return []


def _config_str_list(raw: object) -> list[str]:
    if isinstance(raw, str):
        values: Iterable[str] = raw.split(",")
    elif isinstance(raw, Iterable):
        values = [str(value) for value in raw]
    else:
        return []
    return [value.strip() for value in values if value.strip()]


def overlay_pr_labels(overlay: "OverlayBase") -> list[str]:
    return _config_str_list(overlay.config.pr_auto_labels)


def overlay_pr_reviewers(overlay: "OverlayBase") -> list[str]:
    """The overlay's standing reviewer policy, unscoped — the raw config read."""
    return _config_str_list(overlay.config.pr_auto_reviewers)


def pr_reviewers_for_remote(overlay: "OverlayBase", remote: str) -> list[str]:
    """The reviewer policy as it applies to *remote* — empty where the owner is the AUTHOR.

    ``pr_auto_reviewers`` exists to make the owner an independent CHECKER of an MR a bot
    opened. A repo written under the overlay-wide credential is authored by the owner
    themselves, so applying the policy there would set them as reviewer of their own MR, which
    is colleague-visible. Every PR-create path resolves its reviewers through here.
    """
    return overlay_pr_reviewers(overlay) if overlay.config.acts_as_distinct_identity_on(remote) else []
