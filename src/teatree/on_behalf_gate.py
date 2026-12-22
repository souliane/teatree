"""On-behalf posting pre-gate — the posture's verdict for one action.

Single source of truth for what teatree does *before* publishing a
colleague-**VISIBLE** post made under
the user's identity to a colleague/customer surface — a PR/MR comment, an
issue comment, a Slack channel/thread message, a Notion post, a PR/MR
approval, or a reaction on someone else's message.

The gate governs colleague-visible posts ONLY. One carve-out lets the agent proceed
without an approval under a forbidding posture: a *draft*-form action
(:data:`_DRAFT_FORM_ACTIONS`, e.g. ``post_draft_note``) is never visible to colleagues — only
the user can submit it — so it needs no approval under any posture and resolves to AUTO_DRAFT.
Every other action is decided by the active preset's allow-list alone.

An *author-side* action on an MR the OWNER AUTHORED (``own_mr``, which the CALLER must
PROVE from the forge) is decided by the preset under the one name ``own_mr_replies``
(:func:`teatree.core.colleague_actions.preset_action_name`); every other action by its own name.

That is the whole purpose of the gate: it keeps the user in control of their
colleague-visible voice while letting the agent draft freely.

The posture that decides is the active preset's ``Mode.allowed_actions``, selected by the
schedule or ``t3 loop preset use <name>``. This module
is intentionally a leaf with no first-party dependency — that lets the resolver be imported
from anywhere (including
``teatree.cli`` and ``teatree.core``) without creating circular
dependencies. The orchestration that actually *satisfies* the gate
(recorded-approval consume + audit, auto-draft DM) lives in
:mod:`teatree.core.on_behalf_gate_recorded`, which depends on this
module plus ``teatree.core.models``.

Modes and verdicts
==================

The resolver returns one of three :class:`OnBehalfVerdict` values:

*   :attr:`OnBehalfVerdict.PROCEED` — the post proceeds, no approval needed.
    Returned under a permitting posture for every colleague-visible action.
*   :attr:`OnBehalfVerdict.BLOCK` — no recorded approval matched, the
    caller must NOT publish; it surfaces the blocked post to the user (the
    user-notify path) so the user can record an approval in plain text.
    Returned for every colleague-**visible** action under a forbidding
    posture. A draft-form action NEVER yields BLOCK — it is exempt.
*   :attr:`OnBehalfVerdict.AUTO_DRAFT` — the action is a draft-form post
    (colleague-invisible, revocable) and the caller proceeds autonomously
    while recording a DM to the user with the publish/delete commands.
    Returned for actions in :data:`_DRAFT_FORM_ACTIONS` under BOTH
    postures — a draft is colleague-invisible, so none withholds it.
"""

from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True, slots=True)
class OnBehalfContext:
    """What the verdict knows about a post's DESTINATION, beyond its action.

    *overlay* is the overlay the post is addressed to and *target* the repo it addresses,
    ``""`` when the caller names none. The posture itself is box-global, so neither changes
    which preset decides.

    *own_mr* is the caller's PROVED owner-authorship of the target MR. Every field
    defaults to the value that changes nothing, so an unset one never widens the gate.
    """

    overlay: str | None = None
    own_mr: bool | None = False
    target: str = ""


class OnBehalfVerdict(StrEnum):
    """The three outcomes :func:`resolve_on_behalf_verdict` returns."""

    PROCEED = "proceed"
    BLOCK = "block"
    AUTO_DRAFT = "auto_draft"


# Actions that publish in a colleague-INVISIBLE, revocable draft form.
# These are EXEMPT from the on-behalf gate under *every* posture: a draft is
# never visible to colleagues (only the user can submit it), so it needs
# no approval — that is the whole point of the gate, which exists to keep
# the user in control of their colleague-VISIBLE voice. A draft-form
# action therefore never BLOCKs; it resolves to AUTO_DRAFT (post the draft
# autonomously + DM the user the publish/delete commands). Every action
# NOT in this set is a colleague-visible post and stays gated exactly as
# before. This set is the single source of truth for the draft carve-out.
_DRAFT_FORM_ACTIONS: frozenset[str] = frozenset({"post_draft_note"})


# The agent-driven review-request post action (mirrors ``_ACTION`` in
# ``teatree.core.management.commands.review_request_post``).
_REVIEW_REQUEST_POST_ACTION: str = "review_request_post"

_OWNER_AUTHORSHIP_REQUIRED_ACTIONS: frozenset[str] = frozenset(
    {"review_nag_post", "review_request_resume_post", _REVIEW_REQUEST_POST_ACTION}
)


def on_behalf_authorship_refusal(action: str, context: OnBehalfContext | None) -> bool:
    """Whether *action* intrinsically refuses without proved owner authorship."""
    effective = context or OnBehalfContext()
    return action in _OWNER_AUTHORSHIP_REQUIRED_ACTIONS and effective.own_mr is not True


def resolve_on_behalf_verdict(
    action: str, context: OnBehalfContext | None = None, *, action_held: bool
) -> OnBehalfVerdict:
    """Return the verdict for *action* under the active posture.

    *action_held* is the active preset's opinion on *action* (``Mode.allowed_actions``). It is
    passed IN rather than resolved here because this module is the config-only leaf every layer
    may import; the ORM-side resolution lives in
    :func:`teatree.core.on_behalf_gate_recorded.resolve_posture_verdict`, which is what
    every real caller asks. True BLOCKs every colleague-visible action except a draft, which
    is colleague-invisible. It carries no default: an omitted posture would answer PROCEED for a
    caller that never asked the posture at all.

    A draft-form action (one of :data:`_DRAFT_FORM_ACTIONS`) is colleague-invisible and
    revocable, so it is exempt under every posture and never BLOCKs →
    :attr:`OnBehalfVerdict.AUTO_DRAFT`: post the draft autonomously and DM the user the
    publish/delete commands. For every other colleague-visible action:

    *   ``action_held`` false → :attr:`OnBehalfVerdict.PROCEED`.
    *   ``action_held`` true → :attr:`OnBehalfVerdict.BLOCK`.

    The posture is box-global, so it needs no per-overlay resolution. *context* carries what
    the caller knows about the post's destination (see :class:`OnBehalfContext`); here it
    only decides the authorship refusal.

    No autonomy tier changes the posture: opening colleague egress is its own
    named opt-in. Review-request posts follow the same posture as other
    colleague-visible actions.
    """
    context = context or OnBehalfContext()
    carved = _carve_out_verdict(action, context)
    if carved is not None:
        return carved
    return OnBehalfVerdict.BLOCK if action_held else OnBehalfVerdict.PROCEED


def _carve_out_verdict(action: str, context: OnBehalfContext) -> OnBehalfVerdict | None:
    """The verdict for an action the posture table does not decide, else ``None``.

    Each arm is independent of the active posture, because each is about WHAT the action
    is rather than how loudly the owner wants to be asked.
    """
    if on_behalf_authorship_refusal(action, context):
        return OnBehalfVerdict.BLOCK
    # Colleague-invisible, so no posture refuses it — but AUTO_DRAFT is what earns the
    # owner the DM naming the publish/delete commands, which PROCEED would drop.
    if action in _DRAFT_FORM_ACTIONS:
        return OnBehalfVerdict.AUTO_DRAFT
    return None
