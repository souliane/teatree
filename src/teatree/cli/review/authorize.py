r"""``t3 review authorize`` and the one reading of whether a live post on a merge request is authorized.

:func:`resolve_live_authorization` proceeds when EITHER the active posture permits the owner voice, OR a
recorded, unconsumed :class:`~teatree.core.models.on_behalf_approval.OnBehalfApproval` for ``(<scope>, <action>)``
exists: the durable human authorization, recorded by this command or by an admin's own order on Slack
(:mod:`teatree.core.answering.on_behalf_order`). A recorded approval is the whole authorization and needs no second
token. With neither, the refusal names the admin's Slack order that records it, and this command.
"""

from dataclasses import dataclass
from pkgutil import resolve_name
from typing import TYPE_CHECKING

import typer

from teatree.utils.django_bootstrap import ensure_django

if TYPE_CHECKING:
    from collections.abc import Callable

# The live, colleague-visible comment is a ``post_comment`` on-behalf
# action, so a recorded authorization for it IS the authorization the
# live-post chokepoint needs.
_POST_ACTION = "post_comment"
#: A review going on at the head is held only by the active preset; there is no approval to ask for.
_HELD_REVIEW = (
    "the live post on {scope!r} waits: the active preset holds colleague reviews, and the review posts once it "
    "lets them out. Nobody is asked for an approval."
)


@dataclass(frozen=True, slots=True)
class LiveAuthorization:
    """Whether a live post may proceed, and whether it must still burn a live-post token.

    ONE resolution answers both, because they are the same verdict read twice: the
    token asserted independently of it refused posts this helper had just
    declared authorized. ``refusal`` is ``""`` to proceed,
    else the actionable message.

    ``token_required`` is ``False`` under a permitting posture (the owner's global opt-in to
    autonomous posting) and for a recorded approval, which is itself the human authorization.
    A preset that names ``post_comment`` without allowing every action (``*``) lets the post
    out and still burns the token.
    """

    refusal: str
    token_required: bool


def resolve_live_authorization(*, scope: str, action: str = _POST_ACTION) -> LiveAuthorization:
    """Whether a live post on ``scope`` is authorized, and whether it still needs the token.

    Consults, in order:

    * the active posture — under a permitting one no token is needed (the
        user opted into autonomous posting globally), and
        :attr:`LiveAuthorization.token_required` carries that to the
        publish chokepoint so the two gates cannot disagree. The waiver is
        the POSTURE's, not the verdict's: a PROCEED a named action of a narrower
        preset produced authorizes the post and still burns the token, except on a
        colleague's merge request whose review goes on at the forge's current head
        (:func:`~teatree.core.review.started_review.continuing_colleague_review`), which
        needs none;
    * a recorded, unconsumed
        :class:`~teatree.core.models.on_behalf_approval.OnBehalfApproval`
        for ``(<scope>, <action>)`` — the durable human authorization a
        single ``t3 review authorize`` or an admin's Slack order records. It is
        the whole authorization, so no token is required beside it, under a hold too;
    * else a colleague review the preset holds is refused naming no approval to ask for, and any
        other post with the order or the command that records one.

    The posture is box-global; the carve-out allowlist is read for the overlay that
    OWNS the scope's repo
    (:func:`~teatree.cli.review.on_behalf.target_overlay`), so a multi-overlay
    install judges a live post by the target's own data rather than the invoking
    cwd's. Only an MR scope carries a repo — a ticket compound or a Slack ref
    names none, and resolves ambiently exactly as before.

    The approval is matched but NOT consumed here — the chokepoints in
    the post path (``publish_on_behalf`` + ``publish_live_post``) own the
    single-use consume, each atomically with the post it guards. This helper
    is the read-only decision used to produce the user-facing refusal message.
    """
    from teatree.cli.review.on_behalf import target_overlay
    from teatree.core.answering.on_behalf_order import consents
    from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
    from teatree.core.on_behalf_gate_recorded import owner_voice_permitted, resolve_posture_verdict
    from teatree.on_behalf_gate import OnBehalfContext, OnBehalfVerdict

    clean_scope = canonical_on_behalf_target(scope)
    repo, _, number = clean_scope.partition("!")
    continuing_review: Callable[[str, int], bool] = resolve_name(
        "teatree.core.review.started_review.continuing_colleague_review"
    )
    continuing = number.isdecimal() and continuing_review(repo, int(number))
    repo = repo if number else ""
    context = OnBehalfContext(overlay=target_overlay(repo) if repo else None, target=repo)
    if resolve_posture_verdict(action, context) is OnBehalfVerdict.PROCEED:
        return LiveAuthorization(refusal="", token_required=not (continuing or owner_voice_permitted()))
    if consents(clean_scope, action).exists():
        return LiveAuthorization(refusal="", token_required=False)
    if continuing:
        return LiveAuthorization(refusal=_HELD_REVIEW.format(scope=clean_scope), token_required=True)
    return LiveAuthorization(
        refusal=(
            f"live post on {clean_scope!r} is not authorized: no admin order or recorded authorization covers it. "
            f"An admin's Slack message ordering the post on this merge request records it, or run:\n"
            f"    t3 review authorize {clean_scope} --approver <platform:handle>\n"
            f"then re-run the live post."
        ),
        token_required=True,
    )


def register(review_app: typer.Typer) -> None:
    """Register the ``authorize`` command on the review typer app.

    Wired by :mod:`teatree.cli.review` at import-time so the command is
    part of ``t3 review`` exactly like the rest of the family, while the
    OOP/LOC ceiling stays satisfied.
    """

    @review_app.command(name="authorize")
    def authorize(
        scope: str = typer.Argument(
            help=(
                "MR reference the authorization is scoped to — accepts the "
                "GitLab URL (e.g. ``https://gitlab.com/org/proj/-/merge_requests/42``) "
                "or the canonical ``<org/proj>!<iid>`` token. Records ONE durable "
                "authorization that lets the next ``t3 review post-comment <mr> ... "
                "--live`` publish — no separate ``approve-live-post`` step."
            )
        ),
        *,
        approver: str = typer.Option(
            ...,
            "--approver",
            help=(
                "Identifier of the human user recording the authorization. Refused "
                "if it names a maker/coding-agent/loop role — the executing agent "
                "can never self-authorize the post (mirrors DbApproval / "
                "MergeClear section 17.8)."
            ),
        ),
    ) -> None:
        """Record the authorization that lets the next ``post-comment --live`` on the merge request publish."""
        ensure_django()

        from teatree.core.answering.on_behalf_order import authorize_on_behalf
        from teatree.core.models.live_post_approval import canonical_mr_scope
        from teatree.core.models.on_behalf_approval import OnBehalfApprovalError

        clean_scope = canonical_mr_scope(scope)
        try:
            [approval] = authorize_on_behalf(clean_scope, [_POST_ACTION], approver)
        except OnBehalfApprovalError as err:
            typer.echo(f"Refused: {err}")
            raise typer.Exit(code=1) from None

        typer.echo(
            f"OK authorized live post on {clean_scope!r} (on-behalf approval id={approval.pk}). "
            f"Run `t3 review post-comment {clean_scope} <note> --live` to publish."
        )
