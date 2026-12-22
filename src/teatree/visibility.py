"""What colleagues see of the factory: the one home of every factory name a forge shows, and of stealth.

Stealth is every mode but a readable ``company``: a personal instance acts as one person, and is its person's only
one. In stealth nothing a colleague sees names a factory: no instance label is written and an unlabelled item is this
instance's, the factory's branches take an ordinary prefix unless the instance declares its own, and hidden markers
carry bare names. Stealth hides the factory from other people only: a write that names its repository is exempt when
the forge shows that repository to the instance's person alone, and any doubt keeps stealth on.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass

from teatree.deployment_mode import holds

LABEL_SCOPE = "factory::"
SMOKE_LABEL = "factory-smoke"
#: The hidden markers named after the project; every other one is named after its tool.
_PROJECT_MARKERS = frozenset({"review-verdict", "self-review"})


@dataclass(frozen=True, slots=True)
class _ForgeNames:
    branch_prefix: str
    project_marker_prefix: str
    tool_marker_prefix: str
    not_planned_close: str

    def marker(self, name: str) -> str:
        prefix = self.project_marker_prefix if name in _PROJECT_MARKERS else self.tool_marker_prefix
        return f"{prefix}{name}"


NOT_PLANNED_CLOSE = "Closed by the owner; not planned."
STEALTH_NOT_PLANNED_CLOSE = "Not planned."
_COMPANY_NAMES = _ForgeNames("factory/", "teatree-", "t3-", NOT_PLANNED_CLOSE)
_PERSONAL_NAMES = _ForgeNames("dev/", "", "", STEALTH_NOT_PLANNED_CLOSE)


type AudienceReader = Callable[[str], bool]

_seen_alone: AudienceReader | None = None


def register_audience_reader(reader: AudienceReader | None) -> None:
    """Install the forge's answer to whether its person alone sees a repository; with none, nobody does."""
    global _seen_alone  # noqa: PLW0603 — one process-wide reader registered at app-ready
    _seen_alone = reader


def stealth(project: str = "") -> bool:
    """Stealth for a write in *project*: a path on the instance's forge, or a URL of the project or of one of its items.

    A write that names no project keeps the instance-wide answer.
    """
    return holds("no_factory_name") and not (project and _seen_alone is not None and _seen_alone(project))


def hidden_label(label: str, project: str = "") -> bool:
    """A label that names the factory, which a stealth instance never writes."""
    return label.casefold().startswith((LABEL_SCOPE, SMOKE_LABEL)) and stealth(project)


def _names(project: str = "") -> _ForgeNames:
    return _PERSONAL_NAMES if stealth(project) else _COMPANY_NAMES


def not_planned_close(project: str) -> str:
    return _names(project).not_planned_close


def mode_branch_prefix() -> str:
    """The deployment mode's branch namespace; the one in force is ``config.branch_namespace.branch_prefix``."""
    return _names().branch_prefix


def marker(name: str) -> str:
    """The name a hidden marker carries in a note: bare in stealth."""
    return _names().marker(name)


def marker_pattern(name: str) -> str:
    """A regex for a hidden marker as either mode writes it, so a note written before a mode change still reads."""
    return rf"(?:{re.escape(_COMPANY_NAMES.marker(name))}|{re.escape(_PERSONAL_NAMES.marker(name))})"


_NAMED_MARKER_RE = re.compile(
    rf"<!--\s*(?:{'|'.join(re.escape(_COMPANY_NAMES.marker(name)) for name in sorted(_PROJECT_MARKERS))})\b.*?-->",
    re.DOTALL,
)


def without_named_markers(text: str) -> str:
    """*text* without the hidden markers a readable company names after the project on purpose."""
    return _NAMED_MARKER_RE.sub(" ", text)
