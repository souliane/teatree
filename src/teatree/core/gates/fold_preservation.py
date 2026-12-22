"""Fold preservation — a ticket's substance outlives its row.

The backlog sweep's default posture is to group aggressively and close nothing for
real: a member ticket's row is retired only after its body has moved into an existing
host ticket. "For real" is the load-bearing word — a close that discarded the member's
content is a lost idea, and by the time anyone notices it is indistinguishable from a
legitimate fold.

:func:`fold_body` is the constructive half (produce a host body carrying the member
verbatim); :func:`check_fold_preserved` is the gate half (prove a host body — a
hand-edited one, or one re-read back off the forge — still carries it). Both are pure
over their inputs, the same shape as :mod:`teatree.core.gates.bulk_close_gate`, so the
residual is the CLI boundary (``t3 <overlay> ticket fold`` / ``fold-check``) rather
than anything this module can close on its own.

Evergreen by default, strict on request.

The default check fits a host that was rewritten into one current description instead of a
dated append: its line boundaries change by construction, so a per-line check could never
pass it. It extracts the structured content a rewrite may not drop — links and cross-refs,
acceptance-criteria bullets and file:line citations — and checks each as a
whitespace-collapsed, word-boundaried match against the whitespace-collapsed host body. It
is a weaker proof: prose is not verified, so a summary that keeps every link, bullet and
citation passes. A non-blank member body with no link, bullet or citation is refused,
because the check would prove nothing.

Strict is opt-in (``strict=True`` / ``fold-check --strict``). Every non-blank line of the
member's body, whitespace collapsed, must appear in the host body. It is the literal proof
for an unedited ``ticket fold`` output (or a re-indented copy of it), and it refuses a
summary *and* a reflowed rewrite. :func:`fold_body` stays a line-for-line, marker-stacking
copy.
"""

import re

from teatree.core.intake.acceptance_criteria import acceptance_rows
from teatree.core.reference_linkifier import _BARE_ISSUE_RE, _BARE_MR_RE, _MD_LINK_RE, _SLUG_ISSUE_RE

_PREVIEW_CAP = 5

#: A path-like token ending in a line number — e.g. ``src/teatree/paths.py:430``.
_FILE_LINE_RE = re.compile(r"\b[\w][\w./-]*\.[A-Za-z][A-Za-z0-9]{0,5}:\d+\b")

_REF_PATTERNS = (_MD_LINK_RE, _SLUG_ISSUE_RE, _BARE_MR_RE, _BARE_ISSUE_RE)


def _collapse(text: str) -> str:
    """Whitespace-collapsed *text* — reflow/reindent/reorder become invisible."""
    return " ".join(text.split())


def _substantive_lines(body: str) -> list[str]:
    """Non-blank lines with internal whitespace collapsed — what a strict fold must carry over."""
    return [_collapse(line) for line in body.splitlines() if line.strip()]


def fold_marker(member_ref: str) -> str:
    """The heading line recording *member_ref*'s substance inside a host body."""
    return f"## Folded in: {member_ref}"


def fold_body(*, host_body: str, member_ref: str, member_title: str, member_body: str) -> str:
    """*host_body* with the member's substance appended verbatim under its own heading.

    Idempotent by marker: a host already carrying :func:`fold_marker` for this ref is
    returned unchanged, so a retried sweep stacks no duplicate copies of the member.
    """
    marker = fold_marker(member_ref)
    if marker in host_body:
        return host_body
    heading = f"{marker} — {member_title.strip()}" if member_title.strip() else marker
    parts = [part for part in (host_body.rstrip(), heading, member_body.strip()) if part]
    return "\n".join(("\n\n".join(parts), ""))


def _must_survive_items(member_body: str) -> list[tuple[str, str]]:
    """``(category, item)`` pairs *member_body* contributes that a rewrite may not drop."""
    items: list[tuple[str, str]] = []
    for pattern in _REF_PATTERNS:
        items.extend(("link", _collapse(match.group(0))) for match in pattern.finditer(member_body))
    items.extend(
        ("acceptance criterion", collapsed) for row in acceptance_rows(member_body) if (collapsed := _collapse(row))
    )
    items.extend(("file:line citation", _collapse(match.group(0))) for match in _FILE_LINE_RE.finditer(member_body))
    return items


def _survives(item: str, host_collapsed: str) -> bool:
    """Whether *item* appears in *host_collapsed* as itself, not as a run inside a longer token.

    A plain substring check would call ``#42`` preserved by a host that only has
    ``#4247``, or a citation ending in line 7 preserved by one ending in line 77 — both
    false negatives on the safety check. Word-boundary lookaround on each end rejects
    those while still matching a genuine, exact reappearance of *item*.
    """
    return re.search(rf"(?<!\w){re.escape(item)}(?!\w)", host_collapsed) is not None


def _missing_lines(member_body: str, host_body: str) -> list[str]:
    surviving = set(_substantive_lines(host_body))
    return [line for line in _substantive_lines(member_body) if line not in surviving]


def _missing_structure(member_body: str, host_body: str) -> list[str]:
    host_collapsed = _collapse(host_body)
    return [
        f"{kind} {item!r}" for kind, item in _must_survive_items(member_body) if not _survives(item, host_collapsed)
    ]


def check_fold_preserved(*, member_body: str, host_body: str, strict: bool = False) -> str:
    """Return a non-empty refusal when *host_body* has lost part of *member_body*.

    Default (evergreen): the host is read as a deliberate rewrite, so only the links,
    acceptance-criteria bullets and file:line citations of *member_body* must reappear (see
    the module docstring for what that does and does not prove). A non-blank member body
    with no link, bullet or citation is refused, because the check would prove nothing.
    With ``strict=True`` comparison is per non-blank line with internal whitespace
    collapsed, so a re-indented fold still passes while a summarised one — the close that
    quietly discards a row — is refused. Returns ``""`` (proceed) when nothing was lost.
    """
    if strict:
        missing = _missing_lines(member_body, host_body)
        what = "line(s)"
        advice = (
            "Re-fold with `t3 <overlay> ticket fold` (it copies the body unchanged) and re-check "
            "before retiring anything; if the host was deliberately rewritten into one evergreen "
            "description, check it without `--strict` instead."
        )
    else:
        if member_body.strip() and not _must_survive_items(member_body):
            return (
                "Refusing the check: the member's body has no links, acceptance criteria or file:line "
                "citations, so this check would prove nothing. Check the unedited fold output with "
                "`fold-check --strict` (every line), or keep the member's lines in the host and use that."
            )
        missing = _missing_structure(member_body, host_body)
        what = "item(s) (links, acceptance criteria, file:line citations)"
        advice = "Restore each one in the rewritten host body and re-run `fold-check` before retiring anything."
    if not missing:
        return ""
    preview = "; ".join(missing[:_PREVIEW_CAP]) + (" ..." if len(missing) > _PREVIEW_CAP else "")
    return (
        f"Refusing the fold: {len(missing)} {what} of the member's body are absent from the host "
        f"body, so this fold discarded content instead of moving it — retiring the row now would "
        f"lose the idea. Missing: {preview}. {advice}"
    )
