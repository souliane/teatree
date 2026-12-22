"""Every keystone merge goes to the forge writer as the owner; the factory bot's own login never merges."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.test import TestCase

from teatree.approvals.owner_merge_scope import owner_merge_scope
from teatree.core.backend_protocols import PrMessage
from teatree.core.merge.bound_token import bound_merge, bound_merge_delegate, delegated_merge_account
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.overlay_loader import get_all_overlays
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.forge_writer.venue import SOCKET_SETTING
from teatree.loop.scanners.unaudited_merge import factory_merged
from teatree.ops.models import ForgeWrite, Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.pr_ref import PrRef
from tests._admin_merge_kit import list_colleagues
from tests._fake_gitlab_merge_request import AFTER_PUSH, HEAD, FakeMergeRequest, approval
from tests._owner_verb_kit import APPROVED_AT, BOT, COLLEAGUE, OWNER, POOL_TOKEN, PRODUCT, CountingForge, owner_pool
from tests._owner_verb_kit import writer_with_owner_pool as writer_on_socket
from tests._source_activity_kit import factory_logins_declared

_IID = 593


def _bot_backend() -> SimpleNamespace:
    return SimpleNamespace(merge_pr_squash_bound=Mock(side_effect=AssertionError("the bot's own login never merges")))


def _merge(backend: SimpleNamespace) -> int:
    query = SimpleNamespace(ref=PrRef(PRODUCT, _IID, "gitlab"), backend=backend)
    message = PrMessage("feat: a product change", "")
    return bound_merge(query, expected_head_oid=HEAD, message=message, squash=True).returncode  # type: ignore[arg-type]


class TestTheKeystoneMergesOnlyAsTheOwnerThroughTheWriter(TestCase):
    def setUp(self) -> None:
        Operator.objects.create(gitlab_handle=OWNER, role="admin", slack_id="U0THEOWNER", holds_merge_pool=True)
        list_colleagues([COLLEAGUE])
        self.enterContext(factory_logins_declared({"gitlab.com": [BOT]}))
        self.owner = self.enterContext(
            patch("teatree.approvals.owner_merge_scope.ConfiguredOperators.resolve", return_value=OWNER)
        )

    @contextmanager
    def _writer(self, forge: CountingForge) -> Generator[None]:
        with writer_on_socket(forge, owner_pool()) as (socket, _seen), patch.dict(os.environ, {SOCKET_SETTING: socket}):
            yield

    def test_a_factory_product_merge_request_a_colleague_approved_is_merged_by_the_writer_as_the_owner(self) -> None:
        forge = CountingForge(author=BOT, approvers=[(COLLEAGUE, APPROVED_AT)])
        backend = _bot_backend()
        worker_read = partial(FakeMergeRequest, approvers=[approval(COLLEAGUE, AFTER_PUSH)])

        with patch.object(GitLabMergeRequest, "for_url", worker_read), self._writer(forge), owner_merge_scope(PRODUCT):
            assert delegated_merge_account(PRODUCT) == OWNER
            returncode = _merge(backend)

        assert returncode == 0
        assert forge.landed == [("PUT", "merge")]
        assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}
        backend.merge_pr_squash_bound.assert_not_called()

    def test_without_a_colleague_approval_the_writer_refuses_and_the_bot_does_not_merge_instead(self) -> None:
        forge = CountingForge(author=BOT)
        backend = _bot_backend()

        with self._writer(forge), owner_merge_scope(PRODUCT):
            returncode = _merge(backend)

        assert returncode != 0
        assert forge.writes == []
        backend.merge_pr_squash_bound.assert_not_called()

    def test_a_merge_the_writer_sends_is_the_factorys_own_merge_to_the_unaudited_merge_alert(self) -> None:
        """Mutant: leave the writer's merge out of the forge-write ledger and a factory merge with no audit is silent."""
        forge = CountingForge(author=BOT, approvers=[(COLLEAGUE, APPROVED_AT)])
        worker_read = partial(FakeMergeRequest, approvers=[approval(COLLEAGUE, AFTER_PUSH)])

        with patch.object(GitLabMergeRequest, "for_url", worker_read), self._writer(forge), owner_merge_scope(PRODUCT):
            assert _merge(_bot_backend()) == 0

        assert factory_merged(PRODUCT, _IID)
        assert ForgeWrite.objects.unlogged().count() == 0

    def test_a_merge_the_writer_refuses_is_not_the_factorys_merge(self) -> None:
        with self._writer(CountingForge(author=BOT)), owner_merge_scope(PRODUCT):
            assert _merge(_bot_backend()) != 0

        assert not factory_merged(PRODUCT, _IID)

    def test_with_no_writer_on_this_venue_the_merge_is_refused_before_any_forge_call(self) -> None:
        backend = _bot_backend()

        with (
            patch.dict(os.environ, {SOCKET_SETTING: ""}),
            pytest.raises(MergePreconditionError, match="forge writer socket is not configured"),
            owner_merge_scope(PRODUCT),
        ):
            _merge(backend)

        backend.merge_pr_squash_bound.assert_not_called()

    def test_an_owner_registered_as_the_factory_bot_is_refused(self) -> None:
        self.owner.return_value = BOT

        with (
            patch.dict(os.environ, {SOCKET_SETTING: "/run/writer.sock"}),
            pytest.raises(MergePreconditionError, match="is a factory bot login"),
            owner_merge_scope(PRODUCT),
        ):
            pass

    def test_a_merge_the_scanner_already_bound_to_the_owner_keeps_that_delegate(self) -> None:
        delegate = Mock()
        with bound_merge_delegate(PRODUCT, delegate, OWNER), owner_merge_scope(PRODUCT):
            _merge(_bot_backend())

        delegate.assert_called_once()

    def test_the_keystone_reads_the_scope_from_the_factory_overlay(self) -> None:
        review = get_all_overlays()[FACTORY_OVERLAY]

        assert review.merge_scope.__module__ == "teatree.seam_default.review_facet"
