"""Keep a review inline once the reviewer starts anchoring findings."""

from collections.abc import Mapping
from typing import TYPE_CHECKING, cast

from teatree.backends.gitlab.review_drafts import read_draft_notes
from teatree.core.modelkit.gate_verdict import guarded_read

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from teatree.backends.gitlab.api import GitLabAPI
    from teatree.cli.review.batch_post import InlineNote


_INLINE_HISTORY_UNKNOWN = (
    "Refusing MR-level note: the inline findings already published on this MR could not be read, so stay inline "
    "— anchor this note on its own file:line, or set force_general ONLY for a genuinely MR-wide note."
)


def _inline_anchor(note: Mapping[str, object]) -> bool | None:
    position = note.get("position")
    if position is None:
        return False
    if not isinstance(position, Mapping):
        return None
    anchor = cast("Mapping[str, object]", position)
    lines = (anchor.get("new_line"), anchor.get("old_line"))
    paths = (anchor.get("new_path"), anchor.get("old_path"))
    if any(line is not None and (type(line) is not int or line < 1) for line in lines) or any(
        path is not None and (not isinstance(path, str) or not path.strip()) for path in paths
    ):
        return None
    return any(value is not None for value in (*lines, *paths)) or None


def check_inline_shape(
    *,
    api: "GitLabAPI",
    encoded_repo: str,
    mr: int,
    inline: bool,
    force_general: bool = False,
) -> str:
    return _general_note_refusal(
        inline=inline, force_general=force_general, when_general=lambda: _history_refusal(api, encoded_repo, mr)
    )


def batch_inline_refusal(notes: "Sequence[InlineNote]") -> str:
    anchored = sum(bool(note.file and note.line) for note in notes)
    if not anchored:
        return ""

    def mixed_batch() -> str:
        return (
            f"this batch anchors {anchored} finding(s) inline, so stay inline — anchor this note on its own "
            "file:line too, or set force_general on it ONLY for a genuinely MR-wide note (a verdict-only summary "
            "with no per-line finding)."
        )

    for index, note in enumerate(notes, start=1):
        if refusal := _general_note_refusal(
            inline=bool(note.file and note.line), force_general=note.force_general, when_general=mixed_batch
        ):
            return f"Refusing the batch — comment {index}: {refusal}"
    return ""


def _general_note_refusal(*, inline: bool, force_general: bool, when_general: "Callable[[], str]") -> str:
    return "" if inline or force_general else when_general()


def _history_refusal(api: "GitLabAPI", encoded_repo: str, mr: int) -> str:
    published = _count_published_inline_findings(api, encoded_repo, mr)
    if published is None:
        return _INLINE_HISTORY_UNKNOWN
    drafts = read_draft_notes(api.get_json_paginated, encoded_repo, mr)
    anchors = [None] if drafts is None else [_inline_anchor(note) for note in drafts]
    if None in anchors:
        return (
            f"Refusing MR-level note: could not read draft notes on !{mr}. "
            "Retry the read or use --force-general for a genuinely MR-wide note."
        )
    pending = anchors.count(True) + published
    if pending == 0:
        return ""
    kind = "inline finding" if published else "inline draft note"
    return (
        f"Refusing MR-level note: this MR already has {pending} {kind}(s), so stay "
        "inline — post this finding on its own file:line too, don't fragment an inline review with an "
        "MR-level note:\n"
        '  t3 review post-comment <repo> <mr> "<note>" --file <path> --line <n>\n'
        "Pass --force-general to override ONLY for a genuinely MR-wide note (a verdict-only summary with "
        "no per-line finding)."
    )


def _count_published_inline_findings(api: "GitLabAPI", encoded_repo: str, mr: int) -> int | None:
    reviewer = guarded_read("the reviewing GitLab identity", api.current_username, neutral="").value
    if not reviewer:
        return None
    endpoint = f"projects/{encoded_repo}/merge_requests/{mr}/discussions?per_page=100"
    discussions = guarded_read(
        f"the published discussions on MR !{mr}",
        lambda: api.get_json_paginated(endpoint, require_list=True),
        neutral=None,
    ).value
    if not isinstance(discussions, list):
        return None

    inline_findings = 0
    for discussion in discussions:
        match discussion:
            case {"notes": [{"author": {"username": str() as author}, **note}, *_]} if author and isinstance(
                note.get("position"), dict | None
            ):
                if author == reviewer:
                    anchor = _inline_anchor(note)
                    if anchor is None:
                        return None
                    inline_findings += anchor
            case _:
                return None
    return inline_findings
