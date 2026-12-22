"""Overlay metadata hooks whose bodies load models: each defers its import to the call, so the overlay still loads first."""

from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from teatree.core.models import Task


class UntrustedText:
    @property
    def standing_line(self) -> str:
        from teatree.brief_fencing.untrusted_text import STANDING_LINE

        return STANDING_LINE

    @staticmethod
    def fence(source: str, text: str, *, uncapped: bool = False) -> str:
        from teatree.brief_fencing import untrusted_text

        return untrusted_text.fence(source, text, cap=None) if uncapped else untrusted_text.fence(source, text)

    @staticmethod
    def fence_verbatim(source: str, text: str) -> str:
        from teatree.brief_fencing.untrusted_text import fence_verbatim

        return fence_verbatim(source, text)

    @staticmethod
    def defer_fences(lines: Iterable[str]) -> tuple[list[str], list[str]]:
        from teatree.brief_fencing.untrusted_text import defer_fences

        return defer_fences(lines)

    @staticmethod
    def run_token_lines() -> list[str]:
        from teatree.brief_fencing.untrusted_text import run_token_lines

        return run_token_lines()

    @staticmethod
    def build_briefs(task: "Task", build_prompt: Callable[[], str], build_system: Callable[[], str]) -> tuple[str, str]:
        from teatree.brief_fencing.fenced_briefs import build_fenced_briefs

        return build_fenced_briefs(task, build_prompt, build_system)


class ColdReview:
    @staticmethod
    def is_cold_review(phase: str) -> bool:
        from teatree.brief_fencing.cold_review_result import is_cold_review

        return is_cold_review(phase)

    @staticmethod
    def handoff(task: "Task", payload: Mapping[str, object]) -> Mapping[str, object]:
        from teatree.brief_fencing.cold_review_result import cold_review_handoff

        return cold_review_handoff(task, payload)
