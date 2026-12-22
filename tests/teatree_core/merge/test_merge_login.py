"""A GitHub merge acts with the login that may merge there; a read elsewhere never asks the identity ladder."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.merge import CodeHostQuery, merge_ticket_pr
from teatree.core.models import MergeClear, Ticket
from teatree.utils.pr_ref import PrRef

SLUG = "example-owner/example-repo"
REMOTE = f"https://github.com/{SLUG}"
LADDER_TOKEN = "ladder-token"


class _HostReached(BaseException):
    pass


class _Host:
    def __init__(self, token: str) -> None:
        self.token = token

    def __getattr__(self, name: str) -> object:
        raise _HostReached(self.token)


class TestAGitHubMergeTakesTheLadderLogin(TestCase):
    def setUp(self) -> None:
        self.asked: list[tuple[str, str, str]] = []
        provider = MagicMock()
        provider.get_code_host_for_url.return_value = None
        provider.build_github_host.side_effect = lambda *, token, board=None: _Host(token)
        no_bot = SimpleNamespace(config=SimpleNamespace(get_github_token=lambda: ""))
        ladder = SimpleNamespace(remote_token=self._remote_token)
        self.enterContext(patch("teatree.core.forge_host_factory.get_overlay_for_url", return_value=no_bot))
        self.enterContext(patch("teatree.core.forge_host_factory.get_all_overlays", return_value={"x": ladder}))
        self.enterContext(patch("teatree.core.forge_host_factory.get_backend_provider", return_value=provider))
        self.enterContext(patch("teatree.core.merge.ci_rollup.code_host_for_url", return_value=None))
        self.enterContext(patch("teatree.core.merge.execution.assert_merge_provenance_trusted"))

    def _remote_token(self, remote: str, forge: str, action: str) -> str:
        self.asked.append((remote, forge, action))
        return LADDER_TOKEN

    def test_a_clear_with_no_bot_token_reads_and_merges_with_the_ladder_s_pick(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=7,
            slug=SLUG,
            reviewed_sha="a" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.DOCS,
            host_kind="github",
        )

        with pytest.raises(_HostReached) as reached:
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        assert reached.value.args == (LADDER_TOKEN,)
        assert self.asked == [(REMOTE, "github", "merge")]

    def test_a_read_outside_a_merge_never_asks_the_ladder(self) -> None:
        with pytest.raises(BackendResolutionError, match="no GitHub login can read"):
            CodeHostQuery.for_ref(PrRef(slug=SLUG, pr_id=7, host_kind="github"))

        assert self.asked == []
