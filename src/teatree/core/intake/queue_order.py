"""Board facts and the shared precedence for discovery and admission: board position, then due date.

Discovery puts an issue carrying the label an admin's standing yes covers (``standing_start_label``) after every other
one, so the owner's ordinary assigned issues come first. Among issues of equal place it reads the due date on every
pass, the forge's own or a ``due:YYYY-MM-DD`` label, earliest first and the older issue first on the same date. When
the read of an issue fails its due date is unknown: the date read before leaves the order and the ticket says so.
"""

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Final

from django.db.models import Case, F, Func, Q, TextField, When
from django.db.models.expressions import OrderBy
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Coalesce, Collate, Lower
from django.db.models.lookups import Exact, Regex

from teatree.core.intake.forge_payload import web_url_of
from teatree.core.intake.label_admission import payload_labels
from teatree.core.intake.standing_start import standing_start_label
from teatree.core.modelkit.due_date import DUE_DATE, DUE_DATE_UNREAD, due_by_today, stored_due_date
from teatree.label_match import normalize_labels
from teatree.types import BOARD_RANK_KEY, RawAPIDict
from teatree.utils.url_slug import repo_namespaced_key

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra
    from teatree.core.overlay import OverlayConfig

BOARD_POSITION: Final = "board_position"
BOARD_REVISION_KEY: Final = "_assignment_board_revision"
#: The claim order's due date of a task's ticket, annotated by :meth:`DueDate.of_tasks`.
TICKET_DUE: Final = "_ticket_due"
DUE_LABEL_PREFIX = "due:"


@dataclass(frozen=True, slots=True)
class ProjectBoard:
    owner: str
    number: int


def project_board(config: "OverlayConfig") -> ProjectBoard | None:
    """The GitHub board an overlay's intake follows; ``None`` when it names none, and its issues stay unranked."""
    owner, number = config.github_project_owner, config.github_project_number
    return ProjectBoard(owner, number) if owner and number > 0 else None


def issue_due_date_fields(issue: RawAPIDict) -> "TicketExtra":
    """The due date a ticket stores, as :class:`DueDate` reads it; a malformed forge field fails the read.

    A payload with the forge's field or the issue's labels is a whole read: no date there clears the stored one.
    """
    if DUE_DATE in issue:
        DueDate.check_field(issue[DUE_DATE])
    elif "labels" not in issue:
        return {}
    due = DueDate.of(issue)
    return {DUE_DATE: due.isoformat() if due is not None else None}


def issue_order_fields(issue: RawAPIDict, *, require_position: bool = False) -> "TicketExtra":
    fields = issue_due_date_fields(issue)
    fields.update(_board_position_fields(issue, require_position=require_position))
    return fields


def _board_position_fields(issue: RawAPIDict, *, require_position: bool = False) -> "TicketExtra":
    if not require_position and BOARD_RANK_KEY not in issue:
        return {}
    rank = issue.get(BOARD_RANK_KEY)
    if not isinstance(rank, int) or isinstance(rank, bool) or rank < 0:
        msg = "Issue board position must be a nonnegative integer"
        raise ValueError(msg)
    return {BOARD_POSITION: rank}


def _precedence[P, D, R](*, position: P, due: D, repository: R) -> tuple[P, D, R]:
    return position, due, repository


def _issue_key(issue: RawAPIDict) -> tuple[tuple[bool, int], tuple[bool, date, str], str]:
    rank = _board_position_fields(issue).get(BOARD_POSITION)
    due = DueDate.of(issue)
    filed = issue.get("created_at") if due is not None else ""
    return _precedence(
        position=(rank is None, rank or 0),
        due=(due is None, due or date.max, filed if isinstance(filed, str) else ""),
        repository=repo_namespaced_key(web_url_of(issue)).lower() if rank is not None else "",
    )


class DueDate:
    """The one reading of an issue's due date, and what a ticket says about it."""

    @staticmethod
    def of(issue: RawAPIDict) -> date | None:
        """The earliest of the forge's own due date and any ``due:YYYY-MM-DD`` label; ``None`` when none is a date."""
        texts = (issue.get(DUE_DATE), *DueDate.labelled(issue))
        return min((day for text in texts if (day := DueDate.day(text)) is not None), default=None)

    @staticmethod
    def labelled(issue: RawAPIDict) -> list[str]:
        return [
            label.removeprefix(DUE_LABEL_PREFIX)
            for label in payload_labels(issue)
            if label.startswith(DUE_LABEL_PREFIX)
        ]

    @staticmethod
    def check_field(raw: object) -> None:
        if raw is None or (isinstance(raw, str) and date.fromisoformat(raw).isoformat() == raw):
            return
        msg = "Issue due_date must be a calendar date in YYYY-MM-DD format"
        raise ValueError(msg)

    @staticmethod
    def day(text: object) -> date | None:
        if not isinstance(text, str):
            return None
        try:
            return date.fromisoformat(text.strip())
        except ValueError:
            return None

    @staticmethod
    def overdue_since(issue: RawAPIDict, *, today: date) -> date | None:
        due = DueDate.of(issue)
        return due if due is not None and due < today else None

    @staticmethod
    def of_tasks() -> dict[str, Coalesce]:
        return {TICKET_DUE: stored_due_date("ticket__")}

    @staticmethod
    def among_equals() -> OrderBy:
        """Started work of equal score, a review among them, goes earliest due date first."""
        return OrderBy(F(TICKET_DUE), nulls_last=True)

    @staticmethod
    def text(extra: object) -> str:
        """A failed read says the date is unknown and never shows the date read before it."""
        fields = extra if isinstance(extra, dict) else {}
        if fields.get(DUE_DATE_UNREAD):
            return "due date unknown: the last read of the issue failed"
        due = fields.get(DUE_DATE)
        return f"due {due}" if isinstance(due, str) else ""


def in_board_order(issues: list[RawAPIDict], *, overlay: str) -> list[RawAPIDict]:
    """The board order, an issue due by today first, as the admission ranks an expedited ticket first."""
    trial = normalize_labels((standing_start_label(overlay),))
    return sorted(
        issues,
        key=lambda issue: (
            bool(trial & normalize_labels(payload_labels(issue))),
            not due_by_today(DueDate.of(issue)),
            _issue_key(issue),
        ),
    )


def waiting_board_order(eligible: Q) -> tuple[OrderBy, ...]:
    extra = "ticket__extra"
    rank = KeyTransform(BOARD_POSITION, extra)
    number = Func(rank, function="jsonb_typeof", output_field=TextField())
    placed = eligible & Q(Exact(number, "number"), Regex(KeyTextTransform(BOARD_POSITION, extra), r"^[0-9]+$"))
    keys = _precedence(
        position=When(placed, then=rank),
        due=When(eligible, then=F(TICKET_DUE)),
        repository=When(placed, then=Collate(Lower(F("ticket__repo_namespaced_key")), "C")),
    )
    return tuple(OrderBy(Case(key), nulls_last=True) for key in keys)
