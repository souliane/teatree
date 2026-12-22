"""Which django-fsm models become generated Mermaid diagrams: the one list the generator and the drift check read.

A new lifecycle diagram is one :class:`DiagramSpec` here; its markers, canonical page and title derive from its
``slug``. Only models whose transitions are ``@transition`` decorators belong here: ``render_fsm_mermaid`` reads
``get_all_transitions``, so a model that moves its state field by hand (``Task``) would render without edges.
"""

from dataclasses import dataclass
from pathlib import Path

from django.db.models import Model

from teatree.utils.django_bootstrap import ensure_django

DIAGRAMS_DIR = Path("docs/generated/diagrams")


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class DiagramSpec:
    slug: str
    model: type[Model]
    title: str
    consumers: tuple[Path, ...] = ()
    field: str = "state"

    @property
    def begin(self) -> str:
        return f"<!-- BEGIN GENERATED: {self.slug}-fsm -->"

    @property
    def end(self) -> str:
        return f"<!-- END GENERATED: {self.slug}-fsm -->"

    @property
    def canonical(self) -> Path:
        return DIAGRAMS_DIR / f"{self.slug}-lifecycle.md"

    def block(self) -> str:
        from teatree.core.diagrams import fenced_mermaid, render_fsm_mermaid

        return fenced_mermaid(render_fsm_mermaid(self.model, field=self.field))

    def canonical_document(self, block: str) -> str:
        return f"# {self.title}\n\n{self.begin}\n{block}\n{self.end}\n"


def specs() -> list[DiagramSpec]:
    ensure_django()
    from teatree.core.models import PullRequest, Ticket, Worktree

    return [
        DiagramSpec("worktree", Worktree, "Worktree lifecycle", (Path("skills/workspace/SKILL.md"),)),
        DiagramSpec("pull-request", PullRequest, "PullRequest lifecycle"),
        DiagramSpec("ticket", Ticket, "Ticket lifecycle"),
    ]
