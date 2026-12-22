"""A finding is said in the factory's own words: a run a person wrote is replaced by a pointer to its source."""

from collections.abc import Sequence

from teatree.hooks.verbatim_paste import REPRODUCED, run_span, scan_body
from teatree.loops.dream._shared import SLACK_KINDS
from teatree.loops.dream.transcript_extract import is_human_user_turn, looks_like_dispatch_brief, owner_words

SHARED_RUN_WORDS = 8
_MAX_RESTATEMENTS = 20


def person_lines(snippet_text: str, *, kind: str) -> list[str]:
    return [
        owner_words(line)
        for line in snippet_text.splitlines()
        if is_human_user_turn(line) and (kind in SLACK_KINDS or not looks_like_dispatch_brief(line))
    ]


def in_own_words(text: str, said: Sequence[str], reference: str) -> str:
    """*text* with every run of 8 words a person wrote in *said* replaced by ``(see <reference>)``."""
    restated = text
    for _ in range(_MAX_RESTATEMENTS):
        verdict = scan_body(restated, operator_messages=said, prose_run_words=SHARED_RUN_WORDS)
        if verdict.outcome != REPRODUCED:
            return restated
        located = run_span(restated, verdict.run)
        if located is None:
            return f"See {reference} for this finding's wording."
        start, end = located
        restated = f"{restated[:start]}(see {reference}){restated[end:]}"
    return f"See {reference} for this finding's wording."
