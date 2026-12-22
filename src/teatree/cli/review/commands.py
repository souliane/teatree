"""Typer command bindings for the review CLI.

Extracted from :mod:`teatree.cli.review` to keep that file under the
module-health LOC budget after the merge with main reintroduced the
posture doctrine prose. The commands themselves are
thin shims around :class:`teatree.cli.review.ReviewService`; the
service class owns the gating + ledger logic.
"""

from typing import TYPE_CHECKING, Annotated

import typer

from teatree.cli.review.service import ReviewService, review_app
from teatree.utils.django_bootstrap import ensure_django
from teatree.utils.stdin_text import text_or_stdin

if TYPE_CHECKING:
    from teatree.cli.review.evidence_gate import FindingEvidence


def _require_token(repo: str) -> ReviewService:
    """Build the service for *repo*, or refuse naming the cause the operator can act on.

    The token is resolved from the overlay that owns *repo*, so
    the service is bound to the target the command named. A FAILED read and an ABSENT
    token get different messages. Neither may silently inherit the local ``glab``
    login: writes require an explicit env override or the owning overlay's route.
    """
    # Bootstrap Django (idempotent) before the on-behalf pre-gate
    # touches the ORM. CLI module stays Django-free at import time so
    # typer can render --help / discover commands; mirrors cli/loop.py.
    ensure_django()

    outcome = ReviewService.read_gitlab_token(repo)
    if outcome.failed:
        typer.echo(f"Could not resolve the review target for {repo}: {outcome.error}")
        raise typer.Exit(code=1)
    if not outcome.value:
        typer.echo(
            "No GitLab token found for review. Configure gitlab_token_pass_key for the owning overlay "
            "or explicitly export GITLAB_TOKEN."
        )
        raise typer.Exit(code=1)
    return ReviewService(outcome.value, repo=repo)


_EVIDENCE_JSON_HELP = (
    "Structured-evidence record (JSON) for a 'missing/wrong/broken' "
    "finding. Required when the note asserts something "
    "is missing/wrong/broken/stale or does not exist. JSON keys: "
    "master_check_paths (list[str]), ticket_dep_refs (list[str]), "
    "helper_indirection_paths (list[str]), recent_merge_sweep_query (str), "
    "confidence ('verified'|'speculative'). Schema: "
    "teatree.cli.review.evidence_gate.FindingEvidence."
)


_ALLOW_LONG_REVIEW_HELP = (
    "Escape the colleague-MR review-shape cap for ONE "
    "post — the documented over-deny escape. Use only when a long-form review "
    "on a colleague's MR is genuinely authorized; the cap still fires by default."
)

_ALLOW_TODO_BLOCKER_HELP = (
    "Escape the TODO-anchor blocker gate for ONE post — "
    "the documented over-deny escape. Use only when a blocker anchored on an "
    "author-marked TODO/FIXME genuinely must be addressed in THIS MR; the gate still "
    "refuses by default."
)

_FORCE_GENERAL_HELP = (
    "Escape the multi-finding general-note gate for ONE post — "
    "the documented over-deny escape. A general note referencing 2+ distinct "
    "file:line locations (or a numbered per-file finding list) is refused by default "
    "because those are N inline findings that should each be posted inline. Use this "
    "ONLY for a genuinely MR-wide note (a verdict-only summary with no per-line findings)."
)

_ALLOW_BLOAT_HELP = (
    "Escape the comment-bloat gate for ONE post — the documented "
    "over-deny escape. A note referencing project chatter (an @handle, a Slack "
    "timestamp, or a ticket/PR id like #1234/!42 paired with a coordinate-with-people "
    "directive) is refused by default — a review comment is about the diff, not the "
    "tracker. Length is a SEPARATE gate whose escape is --allow-long-review. Use ONLY "
    "for a genuinely load-bearing reference."
)


def _require_whole_inline_anchor(*, file: str, line: int) -> None:
    """Refuse a half-specified ``--file``/``--line`` pair on ``post-comment``.

    Omitting both is the documented general-note path; supplying exactly one would
    reach ``post_comment_impl``'s ``if not (file and line)`` branch and post a
    general note, silently dropping the anchor the caller asked for.
    """
    if bool(file) == bool(line):
        return
    typer.echo(
        "Refusing: --file AND --line must be given together for an inline comment. "
        "Omit both to post a general (MR-wide) note — a half-specified pair would "
        "silently degrade the intended inline comment into a general one."
    )
    raise typer.Exit(code=2)


def _parse_evidence(raw: str) -> "FindingEvidence | None":
    """Build a :class:`FindingEvidence` from a CLI JSON string, or ``None`` when omitted."""
    from teatree.cli.review.evidence_gate import FindingEvidence

    if not raw:
        return None
    try:
        return FindingEvidence.from_json(raw)
    except ValueError as e:
        typer.echo(str(e))
        raise typer.Exit(code=1) from e


_BODY_OPTION_HELP = (
    "Inline comment body (markdown); '-' reads it from standard input. The short -m mirrors the "
    "sibling forge comment commands. Mutually exclusive with the positional NOTE and --body-file; exactly "
    "one body source is required."
)

_BODY_FILE_OPTION_HELP = (
    "Read the comment body from a file — the scannable path for large MR-thread "
    "evidence, matching how `gh`/`glab` comment commands accept --body-file. The "
    "publish gates read and scan the file before posting. Mutually "
    "exclusive with the positional NOTE and -m/--body."
)


@review_app.command(name="post-comment")
# ast-grep-ignore: ac-django-no-complexity-suppressions
def post_comment(  # noqa: PLR0913 — typer command: every param is a CLI flag mapped 1:1 to the public ``review post-comment`` surface (repo/mr/note/file/line/live/evidence-json + the body-source flags + the gate escapes incl. --force-general). ``--live`` is load-bearing — its absence is the safe-by-default draft path. ``--force-general`` is the escape for a genuinely MR-wide note that the multi-finding general-note gate would otherwise refuse. ``--evidence-json`` is load-bearing — it's the structured-evidence CLI plumbing. ``--body``/``--body-file`` are the scannable body-source flags.
    repo: str = typer.Argument(help="GitLab project path (e.g., my-org/my-repo)"),
    mr: int = typer.Argument(help="Merge request IID"),
    note: str | None = typer.Argument(
        None,
        help="Comment text (markdown). Omit and use -m/--body or --body-file instead.",
    ),
    file: str = typer.Option("", help="File path for inline comment — pair with --line; omit BOTH for a general note"),
    line: int = typer.Option(0, help="Line number in the new file (an added line) — pair with --file"),
    *,
    body: str = typer.Option("", "-m", "--body", help=_BODY_OPTION_HELP),
    body_file: str = typer.Option("", "--body-file", help=_BODY_FILE_OPTION_HELP),
    live: bool = typer.Option(
        False,
        "--live",
        help="Accepted and changes nothing: every comment is published live.",
    ),
    evidence_json: str = typer.Option("", "--evidence-json", help=_EVIDENCE_JSON_HELP),
    allow_long_review: bool = typer.Option(False, "--allow-long-review", help=_ALLOW_LONG_REVIEW_HELP),
    allow_todo_blocker: bool = typer.Option(False, "--allow-todo-blocker", help=_ALLOW_TODO_BLOCKER_HELP),
    force_general: bool = typer.Option(False, "--force-general", help=_FORCE_GENERAL_HELP),
    allow_bloat: bool = typer.Option(False, "--allow-bloat", help=_ALLOW_BLOAT_HELP),
) -> None:
    """Post a comment on a GitLab MR, published live, never left as a draft.

    On our own merge requests (authored by the owner or a bot `self_forge_identities` declares ours on that host; a
    trusted colleague is not ours) it is published in every posture with no authorization. On a colleague's merge
    request the posture decides: present publishes it, afk and maintenance refuse it until `t3 review authorize
    <repo>!<mr> --approver <user-id>` records the owner's authorization. A refusal never falls back to a draft. --live
    is accepted and changes nothing.

    The body comes from exactly one of the positional NOTE, -m/--body or --body-file. --allow-long-review,
    --allow-todo-blocker, --force-general and --allow-bloat each escape one gate for one post: the colleague-MR shape,
    the TODO anchor, the general note and comment bloat.
    """
    note = text_or_stdin(note or "")
    body = text_or_stdin(body)
    from teatree.cli.review.body_source import PostBodyError, resolve_post_body

    try:
        resolved_note = resolve_post_body(note=note, body=body, body_file=body_file)
    except PostBodyError as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=2) from exc
    _require_whole_inline_anchor(file=file, line=line)
    service = _require_token(repo)
    evidence = _parse_evidence(evidence_json)
    msg, code = service.post_comment(
        repo,
        mr,
        resolved_note,
        file=file,
        line=line,
        live=live,
        evidence=evidence,
        allow_long_review=allow_long_review,
        allow_todo_blocker=allow_todo_blocker,
        force_general=force_general,
        allow_bloat=allow_bloat,
    )
    typer.echo(msg)
    if code:
        raise typer.Exit(code=code)


@review_app.command(name="reply-to-discussion")
def reply_to_discussion(
    repo: str = typer.Argument(help="GitLab project path (e.g., my-org/my-repo)"),
    mr: int = typer.Argument(help="Merge request IID"),
    discussion_id: str = typer.Argument(help="Discussion (thread) ID"),
    body: str = typer.Argument(help="Reply body (markdown)"),
) -> None:
    """Reply to a GitLab MR discussion thread (immediate, not draft)."""
    body = text_or_stdin(body)
    service = _require_token(repo)
    msg, code = service.reply_to_discussion(repo, mr, discussion_id, body)
    typer.echo(msg)
    if code:
        raise typer.Exit(code=code)


_ForgeOption = Annotated[
    str,
    typer.Option(
        "--forge", help="Forge hosting the repo; only gitlab can approve. Default: the declared forge, else gitlab."
    ),
]


def _publish_operator_action(repo: str, mr: int, action: str, forge: str) -> None:
    ensure_django()
    from teatree.cli.review.operator_action import run_operator_action

    msg, code = run_operator_action(repo, mr, action, forge)
    typer.echo(msg)
    if code:
        raise typer.Exit(code=code)


@review_app.command(name="approve")
def approve(
    repo: str = typer.Argument(help="Project path (e.g., my-org/my-repo)"),
    mr: int = typer.Argument(help="Merge request IID"),
    forge: _ForgeOption = "",
) -> None:
    """Approve a GitLab MR through the consenting operator's own OAuth grant.

    Needs a consent from `t3 review approve-on-behalf` and the operator's
    `t3 login gitlab --approvals` grant. No personal token is read.
    """
    _publish_operator_action(repo, mr, "approve", forge)


@review_app.command(name="unapprove")
def unapprove(
    repo: str = typer.Argument(help="Project path (e.g., my-org/my-repo)"),
    mr: int = typer.Argument(help="Merge request IID"),
    forge: _ForgeOption = "",
) -> None:
    """Revoke the consenting operator's approval on a GitLab MR, through their own grant.

    Needs a consent from `t3 review approve-on-behalf` and the operator's
    `t3 login gitlab --approvals` grant.
    """
    _publish_operator_action(repo, mr, "unapprove", forge)


# `review_checkout` and `review_run` register their own commands on
# `review_app` at import time.
# Loaded here, alongside the other typer command bindings, so the review.py
# LOC ceiling (`scripts/hooks/check_module_health.py`) stays satisfied.
from teatree.cli.review import checkout as _review_checkout  # noqa: E402, F401 — registration side-effect
from teatree.cli.review import merge_tree as _review_merge_tree  # noqa: E402, F401 — registration side-effect
from teatree.cli.review import run as _review_run  # noqa: E402, F401 — registration side-effect

__all__ = ["approve", "post_comment", "reply_to_discussion", "unapprove"]
