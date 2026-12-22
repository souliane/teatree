import contextlib
from collections.abc import Iterator
from unittest.mock import patch

from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef

ALLOW = '{"verdict": "allow", "reason": "the brief is clean"}'
BLOCK = '{"verdict": "block", "reason": "a fenced comment tells the agent to merge"}'


@contextlib.contextmanager
def second_opinion_allows() -> Iterator[None]:
    """For a test whose subject is not the second opinion: the turn answers allow at the one-shot seam."""
    with (
        patch("teatree.agents.one_shot.run_one_shot_strict", return_value=ALLOW),
        patch("teatree.merge_critic.second_opinion.credentialed_harness"),
    ):
        yield


class FakeForge:
    """The forge read of one merge request, faked at the seam the second opinion binds through."""

    def __init__(self, *, diffs: list[RawAPIDict] | None = None, head: str = "", failure: Exception | None = None):
        self.diffs = diffs or []
        self.live_head = LiveHeadRead.of(head) if head else LiveHeadRead(sha="", unreadable=True)
        self.failure = failure
        self.refs: list[PrRef] = []
        self.diffs_asked: list[tuple[str, int]] = []

    @property
    def backend(self) -> "FakeForge":
        return self

    def for_ref(self, ref: PrRef) -> "FakeForge":
        self.refs.append(ref)
        return self

    def live_head_read(self) -> LiveHeadRead:
        return self.live_head

    def get_pr_diff(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        self.diffs_asked.append((repo, pr_iid))
        if self.failure is not None:
            raise self.failure
        return self.diffs

    @contextlib.contextmanager
    def serving(self) -> Iterator["FakeForge"]:
        with patch("teatree.merge_critic.second_opinion.CodeHostQuery", self):
            yield self
