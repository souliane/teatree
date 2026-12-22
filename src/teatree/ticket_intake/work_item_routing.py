import re
from collections.abc import Collection, Mapping

from teatree.core.answering.work_item_filing import WorkItemFilingError
from teatree.core.overlay_loader import infer_overlay_for_url
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import RepoSpec, declared_repos

_FACTORY_WORDS = re.compile(r"(?<![\w-])(?:teatree|t3-teatree|t3|factory)(?![\w-])", re.IGNORECASE)

ABOUT_FACTORY = "about_factory"
ABOUT_FACTORY_LINES = (
    "If the request is about how the factory itself behaves (its alerts, questions, repairs or loops)",
    f'and names no other repo, add `"{ABOUT_FACTORY}": true` to the `work_item`: it is filed in the factory repo.',
)


class UndecidableFilingRepoError(WorkItemFilingError):
    def __init__(self, targets: Collection[str]) -> None:
        named = f"it concerns {', '.join(sorted(targets))}" if targets else "it names neither the factory nor a repo"
        super().__init__(f"I cannot tell which repo this belongs in ({named}); name the repo and ask again")


def _names(spec: RepoSpec) -> tuple[str, ...]:
    # A one-word repo name (skills, docs) is also an ordinary word, so only its path counts.
    return (spec.project_path, spec.name) if "-" in spec.name else (spec.project_path,)


def _mentions(text: str, spec: RepoSpec) -> bool:
    return any(re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text) for name in _names(spec))


def _target_repo(text: str, *, about_factory: bool) -> str:
    table = declared_repos()
    targets = {table.factory_project} if about_factory or _FACTORY_WORDS.search(text) else set()
    targets |= {spec.project_path for spec in table.specs if _mentions(text, spec)}
    if len(targets) == 1:
        return targets.pop()
    raise UndecidableFilingRepoError(targets)


def choose_filing_repo(title: str, body: str) -> str:
    return _target_repo(f"{title}\n{body}", about_factory=False)


def flagged_filing_repo(overlay: str, envelope: Mapping[str, object]) -> str | None:
    if overlay != FACTORY_OVERLAY or envelope.get(ABOUT_FACTORY) is not True:
        return None
    return _target_repo(f"{envelope.get('title') or ''}\n{envelope.get('body') or ''}", about_factory=True)


def factory_overlay(scope: str = "") -> str:
    return scope or infer_overlay_for_url(declared_repos().factory_project)
