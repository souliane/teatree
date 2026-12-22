"""``t3 review-request`` — batch review request commands."""

from pathlib import Path

import typer

from teatree.cli.overlay import managepy_core
from teatree.utils.django_bootstrap import ensure_django
from teatree.utils.overlay_pin import pinned_overlay_name

review_request_app = typer.Typer(no_args_is_help=True, help="Batch review requests.")


def _active_project() -> tuple[Path, str]:
    """Resolve the (project_path, overlay_name) for review-request dispatch.

    Routes through :func:`config._active_overlay_entry` so the precedence
    matches ``get_overlay()``: ``T3_OVERLAY_NAME`` env first, then the
    cwd-``manage.py`` developer fallback, then the single configured
    overlay. The previous ``discover_active_overlay()``-only path resolved
    purely from the cwd ``manage.py`` dir (→ the teatree project when run
    from the teatree clone), so a review-request post for a *different*
    configured overlay could not resolve that overlay's
    channel and token. The cwd-``manage.py`` discovery is preserved as
    the final fallback (dev-mode unbroken).

    The returned ``project_path`` is no longer used to pick the dispatch
    target (commands here are teatree-CORE — see :func:`managepy_core`);
    it is kept on the tuple only to preserve the existing return
    shape for callers and tests.
    """
    from teatree.cli import _find_project_root
    from teatree.config import _active_overlay_entry

    active = _active_overlay_entry()
    project = active.project_path if active and active.project_path else _find_project_root()
    return project, (active.name if active else "")


def _overlay_name_for_mr(mr_url: str) -> str:
    """Resolve the overlay that owns *mr_url* for a review-request dispatch.

    The MR URL is the authoritative ownership signal, so resolution is:

    1.  An explicit ``T3_OVERLAY_NAME`` env override — a deliberate operator
        scoping (``t3 <overlay> review-request …``) — always wins.
    2.  Otherwise, the URL owner inferred via :func:`infer_overlay_for_url`,
        the single source of URL-to-overlay ownership.
    3.  Only when neither yields an overlay does the weak cwd-``manage.py`` dev
        fallback from :func:`_active_project` apply.

    The earlier ordering preferred the cwd/env name whenever non-empty and only
    fell back to URL inference when it was blank. That short-circuited
    on the cwd-``manage.py`` dev fallback: running from the teatree clone
    resolved ``t3-teatree`` (which does not own a foreign-forge MR), dispatched
    to that overlay's empty review channel, and every cross-overlay review
    request suppressed with ``no_review_channel_or_token``. Letting the
    URL owner win over the cwd dev fallback routes the post to the channel/token
    of the overlay that actually owns the MR.

    Inference instantiates the registered overlays, so it needs the Django
    app registry. The ``review-request`` Typer group is otherwise
    Django-free (it only dispatches to a ``python -m teatree`` subprocess),
    so ``django.setup()`` is run here — idempotent — before inferring,
    matching the other DB-touching CLI wrappers.
    """
    env_name = pinned_overlay_name().strip()
    if env_name:
        return env_name

    from teatree.core.overlay_loader import infer_overlay_for_url

    ensure_django()
    inferred = infer_overlay_for_url(mr_url)
    if inferred:
        return inferred

    _, overlay_name = _active_project()
    return overlay_name


@review_request_app.command()
def discover() -> None:
    """Discover open merge requests awaiting review."""
    _, overlay_name = _active_project()
    managepy_core("followup", "discover-mrs", overlay_name=overlay_name)


@review_request_app.command()
def check(mr_url: str = typer.Option(..., "--mr-url", help="Canonical MR/PR URL to dedup.")) -> None:
    """Race-safe pre-post dedup gate against LIVE Slack messages.

    Run this in the SAME turn as a review-request post and abort on
    ``"action": "suppress"`` — it reads the live review channel with the
    post-token to detect a duplicate (agent re-post or a user's manual
    out-of-band post). It is strictly decision-only: it takes NO durable
    ``ReviewRequestPost`` claim (``peek_should_post_review_request``), so
    it can never leave an orphan that wedges a later real post.
    """
    overlay_name = _overlay_name_for_mr(mr_url)
    managepy_core("review_request_check", "--mr-url", mr_url, overlay_name=overlay_name)


@review_request_app.command("group-status")
def group_status(
    mr_url: str = typer.Option("", "--mr-url", help="Show only the work group holding this merge request."),
) -> None:
    """What each work group is waiting for before its members can be broadcast.

    Read-only: it posts nothing and raises no owner question. For a group whose
    every open member is review-ready it prints the ordered
    ``t3 review-request post`` lines, leaving the decision to broadcast with you.
    """
    overlay_name = _overlay_name_for_mr(mr_url) if mr_url else _active_project()[1]
    extra = ("--mr-url", mr_url) if mr_url else ()
    managepy_core("review_request_groups", *extra, overlay_name=overlay_name)


@review_request_app.command()
def post(
    mr_url: str = typer.Option(..., "--mr-url", help="Canonical MR/PR URL to post."),
    approver: str = typer.Option(..., "--approver", help="User id that recorded the approval."),
    ticket_id: str = typer.Option("", "--ticket-id", help="Ticket whose review evidence is checked (default: owner)."),
    head_sha: str = typer.Option("", "--head-sha", help="The head the caller saw; the request binds to the live head."),
) -> None:
    """Sanctioned authorized review-request post: dedup + approval + post.

    One classifier-legible transaction: the live-channel dedup, the
    recorded-approval chokepoint (``t3 review approve-on-behalf`` is
    the only way to satisfy it), then the post. Refuses with the exact
    ``approve-on-behalf`` remediation when no recorded approval matches.
    """
    overlay_name = _overlay_name_for_mr(mr_url)
    managepy_core(
        "review_request_post",
        "--mr-url",
        mr_url,
        "--approver",
        approver,
        "--ticket-id",
        ticket_id,
        "--head-sha",
        head_sha,
        overlay_name=overlay_name,
    )
