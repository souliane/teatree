"""A withheld answer to the owner is paged to them with its draft and the reason, never dropped."""

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.shorthand_repair import without_internal_shorthand
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_payload import mention_of
from teatree.core.notify_targets import resolve_user_id
from teatree.core.notify_types import NotifyOptions, NotifyOutcome

KEY_PREFIX = "answer-withheld:page:"


def page_withheld_answer(reasons: str, draft: str, digest: str) -> NotifyOutcome:
    text = f"An answer to your message was withheld ({reasons}). The draft: {draft}"
    return notify_user_outcome(
        f"{mention_of(resolve_user_id())} {without_internal_shorthand(text)}".strip(),
        kind=NotifyKind.INFO,
        idempotency_key=f"{KEY_PREFIX}{digest}",
        audience=NotifyAudience.ADMIN_ESCALATION,
        options=NotifyOptions(factory_wide=True, linkify=False),
    )
