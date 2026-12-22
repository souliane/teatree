"""Deterministic MR title/description convention checks.

Pure, overlay-agnostic helpers used by ``MetadataHooks.validate_pr`` to
reject a non-conforming MR before the ``pr create`` network call, plus the
generator-side scaffold that emits the standard description body by default.

The validation checks each name the EXACT expected format so the caller can
fix the metadata without guessing: the title matches the overlay's effective
``mr_title_regex``; when the instance turns ``mr_description_first_line_check``
on, the description's FIRST LINE matches that same regex; the description
carries at least one What/Why header; and (when the overlay declares them)
every required section is present.

The required-section mechanism lets an overlay declare mandatory extra
sections beyond What/Why — e.g. an extra section
the team requires. The canonical wording lives in
the declaring overlay's own skill (core stays overlay-agnostic). The generator
(:func:`ensure_standard_body`) emits those sections by default; the gate
(:func:`validate_mr_metadata`) flags any that are missing.
"""

import re
from pathlib import Path

from teatree.types import DEFAULT_MR_TITLE_REGEX
from teatree.utils import git
from teatree.utils.run import CommandFailedError
from teatree.visibility import stealth

__all__ = [
    "AUTO_CREATED_MARKER",
    "DEFAULT_MR_TITLE_REGEX",
    "STANDARD_SECTIONS",
    "append_recorded_visual_qa",
    "auto_created_description",
    "ensure_standard_body",
    "expected_first_line_format",
    "expected_title_format",
    "lacks_rationale",
    "missing_required_sections",
    "validate_mr_metadata",
]


def append_recorded_visual_qa(description: str, evidence: object, *, repo_path: str) -> str:
    # A stealth instance says one plain local-check line and nothing else about its own run.
    if stealth() or not isinstance(evidence, dict) or "## Visual QA" in description:
        return description
    if evidence.get("repo_path") != str(Path(repo_path).resolve()) or not evidence.get("head_sha"):
        return description
    try:
        head_sha = git.head_sha(repo=repo_path)
    except (CommandFailedError, OSError):
        return description
    if evidence["head_sha"] != head_sha:
        return description
    markdown = evidence.get("report_markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        return description
    return f"{description.rstrip()}\n\n{markdown.rstrip()}"


_WHAT_WHY_RE = re.compile(r"^\s*(?:#{1,6}\s*)?(what|why)\b\s*:?", re.IGNORECASE | re.MULTILINE)

# The default body scaffold every generated description carries — overlay-
# agnostic. Overlays declare additional mandatory sections via
# ``MetadataHooks.get_required_description_sections()``; those are appended to this base by
# ``ensure_standard_body``.
STANDARD_SECTIONS: tuple[str, ...] = ("What", "Why")

#: The stable phrase :func:`lacks_rationale` keys on, so a reword of the surrounding
#: sentence cannot silently stop the predicate from recognising the hook's own body.
AUTO_CREATED_MARKER = "opened automatically by the no-orphan pre-push hook"

_NO_RATIONALE_LINE = (
    "- No author-written rationale exists — the hook runs from the commit alone, so the "
    "`## What` body and the diff are the whole record."
)

_NEXT_HEADER_RE = re.compile(r"^\s*#{1,6}\s", re.MULTILINE)


def auto_created_description(title: str, commit_body: str, *, branch: str = "", issue_url: str = "") -> str:
    """The What/Why body for a PR opened with no author-written description.

    The no-orphan invariant opens the PR from the commit alone, so the rationale
    has no source OF ITS OWN. ``## Why`` therefore states PROVENANCE — never a
    plausible-sounding invention, and never an ask-the-author ``TODO``: the
    hook opens the PR precisely because no author did, so that instruction is
    addressed to nobody and every reviewer rediscovers it unfollowed.
    """
    what = f"{title}\n\n## What\n{commit_body.strip() or title}"
    if stealth():
        return f"{what}\n\nTracks {issue_url.strip()}." if issue_url.strip() else what
    return f"{what}\n\n## Why\n{_auto_created_why(branch, issue_url, commit_body)}"


def _auto_created_why(branch: str, issue_url: str, commit_body: str) -> str:
    """Provenance plus whatever the hook can derive TRUTHFULLY — the branch, the owning ticket.

    The "no rationale" line is only true when the nested ``## What`` (the commit
    body) does not already carry one: the hook nests the WHOLE commit message under
    a generated ``## What``, so a commit already following this repo's own What/Why
    convention would otherwise leave the hook's own ``## Why`` asserting "no
    rationale exists" directly beneath one that plainly does (
    the PR this exact change shipped through).

    The tracked issue is referenced with no closing keyword on purpose: a rescue PR
    is not necessarily the whole fix, so auto-closing its ticket on merge would claim
    more than the hook knows.
    """
    rescued = f"branch `{branch.strip()}`" if branch.strip() else "the branch"
    lines = [f"- This PR was {AUTO_CREATED_MARKER}, so {rescued} is not pushed without a tracking PR."]
    commit_why = _section_body(commit_body, "Why")
    if commit_why is None or not commit_why.strip():
        lines.append(_NO_RATIONALE_LINE)
    if issue_url.strip():
        lines.append(f"- Tracks {issue_url.strip()}.")
    return "\n".join(lines)


def lacks_rationale(description: str) -> bool:
    """Whether *description* is a body the no-orphan hook left unfinished.

    True for the shapes the hook itself produces — a blank body, the
    :data:`AUTO_CREATED_MARKER` phrase, or a ``## Why`` header with nothing
    under it — so a ship step adopting the hook's PR knows its body is still owed one.

    A body carrying NO ``## Why`` header is deliberately False: the caller overwrites
    on True, and a human-opened PR using its own headers must never have its rationale
    replaced. Being wrong in that direction is worse than the placeholder it clears.
    """
    if not description.strip():
        return True
    if AUTO_CREATED_MARKER in description:
        return True
    why = _section_body(description, "Why")
    return why is not None and not why.strip()


def _section_body(description: str, section: str) -> str | None:
    """The text under ``## <section>`` up to the next header, or ``None`` if absent."""
    header = _section_header_re(section).search(description)
    if header is None:
        return None
    rest = description[header.end() :]
    next_header = _NEXT_HEADER_RE.search(rest)
    return rest if next_header is None else rest[: next_header.start()]


def expected_title_format(title_regex: str) -> str:
    return f"MR title must match the overlay convention: {title_regex}"


def expected_first_line_format(title_regex: str) -> str:
    return (
        f"MR description first line must match the title convention {title_regex} "
        "(prepend the MR title as line 1, blank line, then the body)."
    )


def _has_what_why_header(description: str) -> bool:
    return _WHAT_WHY_RE.search(description) is not None


def _first_line(description: str) -> str:
    return description.split("\n", 1)[0]


def _section_header_re(section: str) -> re.Pattern[str]:
    """A markdown header line for ``section`` (``# Header`` … ``###### Header``).

    Anchored to a line start and the header markers so a bare prose mention of
    the word (``the configuration is unchanged``) does NOT satisfy the section
    — only an actual ``## Configuration`` header counts.
    """
    return re.compile(rf"^\s*#{{1,6}}\s*{re.escape(section)}\b", re.IGNORECASE | re.MULTILINE)


def missing_required_sections(description: str, required_sections: list[str]) -> list[str]:
    """Return the declared sections absent from ``description`` (order preserved).

    Each required section is matched case-insensitively against a markdown
    header (``## <Section>``) anywhere in the body. The result is the subset of
    ``required_sections`` whose header is missing — empty means all present.
    """
    return [section for section in required_sections if not _section_header_re(section).search(description)]


def validate_mr_metadata(  # noqa: PLR0913  # gate-relax[complexity_suppression]: two texts, the title rule, and three optional checks.
    title: str | None,
    description: str,
    title_regex: str,
    *,
    first_line_check: bool = False,
    required_sections: list[str] | None = None,
    written_sections: list[str] | None = None,
) -> list[str]:
    """Return convention violations for ``title``/``description`` (empty == valid).

    The title unless ``None`` (an edit that does not set it), and with ``first_line_check`` the description's first
    line, are matched against ``title_regex`` (the overlay's effective ``mr_title_regex``); the
    description must be non-empty and carry a What or Why header (``## What`` /
    ``Why:`` and case/level variants). When ``required_sections`` is given,
    every declared section (e.g. ``Configuration``) must appear as a markdown
    header or the MR is flagged — this is the enforcement the template
    alone does not give.
    """
    errors: list[str] = []
    if title is not None and not re.search(title_regex, title):
        errors.append(f"{expected_title_format(title_regex)} (got: {title!r})")
    if not description.strip():
        errors.append("MR description is empty — add a What/Why body (e.g. '## What' / '## Why').")
        return errors
    first = _first_line(description)
    if first_line_check and not re.search(title_regex, first):
        errors.append(f"{expected_first_line_format(title_regex)} (got: {first!r})")
    if not _has_what_why_header(description):
        errors.append("MR description must contain at least one What or Why header (e.g. '## What' / '## Why').")
    written = list(written_sections or [])
    errors.extend(
        f"MR description is missing a required '## {section}' section — "
        f"add a '## {section}' header documenting it (never leave it implicit)."
        for section in missing_required_sections(description, list(required_sections or []))
        if section not in written
    )
    errors.extend(
        f"MR description has no '## {section}' section written for this change — the change's own text writes it "
        "from the whole diff (the instance's line only when nothing applies); it is never filled in."
        for section in written
        if not section_body(description, section)
    )
    return errors


def section_body(description: str, section: str) -> str:
    """The text under *section*'s header up to the next header, stripped; ``""`` when the header is absent."""
    if (header := _section_header_re(section).search(description)) is None:
        return ""
    after = description[header.end() :].partition("\n")[2]
    following = re.search(r"^\s*#{1,6}\s", after, re.MULTILINE)
    return (after[: following.start()] if following else after).strip()


def ensure_standard_body(
    description: str,
    *,
    required_sections: list[str] | None = None,
    unjudged: str = "",
) -> str:
    """Append any missing standard (``What``/``Why``) or required section, never duplicating one or the first line.

    A missing section is one nobody judged, so it carries *unjudged* (what the writer read) and never an instance's
    "nothing to report" line: that line is the author's to write once the whole change supports it.
    """
    standard = STANDARD_SECTIONS
    if stealth():
        # An empty heading reads as an unfilled template, so the text goes under What and no Why is made up.
        description, standard = _body_under_what(description), ()
    wanted = [*standard, *(required_sections or [])]
    missing = missing_required_sections(description, wanted)
    if not missing:
        return description
    body = description.rstrip()
    additions = "\n\n".join(_render_section(section, unjudged) for section in missing)
    return f"{body}\n\n{additions}"


def _body_under_what(description: str) -> str:
    if _has_what_why_header(description):
        return description
    title, _, body = description.partition("\n")
    return f"{title}\n\n## What\n{body.strip() or title}"


def _render_section(section: str, body: str) -> str:
    return f"## {section}\n{body}" if body else f"## {section}"
