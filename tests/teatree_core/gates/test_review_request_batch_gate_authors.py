"""The review-request batch gate reads every merge request an author we look after opened, not only the token's.

An admin-authored merge request was absent from a listing made as the factory's token alone, so the gate refused
it as ``work_group_not_ready`` however ready it was, and a group split across the bot and the admin looked smaller
than it is.
"""

from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from django.test import TestCase

from teatree.core.backend_protocols import DraftState
from teatree.core.gates.review_request_batch_gate import GROUP_UNRESOLVED, work_group_ready
from teatree.types import RawAPIDict
from tests._owner_aliases import register_owner_aliases

_GATE = "teatree.core.gates.review_request_batch_gate"
_TICKET = "org/tracker#7"
OWNER, BOT, COLLEAGUE = "the-owner", "factory-bot", "a-colleague"


def _url(number: int) -> str:
    return f"https://gitlab.com/org/repo/-/merge_requests/{number}"


def _mr(number: int, title: str) -> RawAPIDict:
    return {
        "web_url": _url(number),
        "title": title,
        "sha": f"{number:040x}",
        "head_pipeline": {"sha": f"{number:040x}", "status": "success"},
    }


class _Host:
    def __init__(self, by_author: dict[str, list[RawAPIDict]]) -> None:
        self.by_author = by_author

    @staticmethod
    def current_user() -> str:
        return BOT

    def list_my_prs(self, *, author: str, updated_after: str | None = None) -> list[RawAPIDict]:
        del updated_after
        return list(self.by_author.get(author, []))

    @staticmethod
    def fetch_pr_draft_state(*, slug: str, pr_id: int) -> DraftState:
        del slug, pr_id
        return DraftState.NOT_DRAFT


@contextmanager
def _forge(host: _Host) -> Generator[None]:
    with ExitStack() as stack:
        stack.enter_context(patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host))
        stack.enter_context(patch(f"{_GATE}.messaging_from_overlay", return_value=None))
        stack.enter_context(
            patch("teatree.core.self_forge_identities.declared_identities_for_url", return_value=(BOT,))
        )
        yield


class TestEveryAuthorWeLookAfterIsListed(TestCase):
    def setUp(self) -> None:
        register_owner_aliases(OWNER)

    def test_an_admin_authored_merge_request_is_ready_when_its_token_is_the_bots(self) -> None:
        with _forge(_Host({OWNER: [_mr(1, "docs(rules): say who looks after merge requests")]})):
            verdict = work_group_ready(mr_url=_url(1))

        assert verdict.ready, verdict

    def test_a_group_split_across_the_bot_and_the_admin_holds_both_members(self) -> None:
        host = _Host(
            {
                OWNER: [_mr(1, f"feat(billing): add the sweep ({_TICKET})")],
                BOT: [_mr(2, f"feat(billing): wire the sweep ({_TICKET})")],
            }
        )
        with _forge(host):
            verdict = work_group_ready(mr_url=_url(1))

        assert [member.mr_url for member in verdict.members] == [_url(1), _url(2)]

    def test_a_colleagues_merge_request_is_still_not_in_our_listing(self) -> None:
        with _forge(_Host({COLLEAGUE: [_mr(3, "fix(api): a colleague's change")]})):
            verdict = work_group_ready(mr_url=_url(3))

        assert (verdict.ready, verdict.reason) == (False, GROUP_UNRESOLVED)
