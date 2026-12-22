"""RED-first tests for loop/messaging resilience fixes.

Five confirmed bugs reproduced here before any fix is applied. Each test
class is self-contained and targets a single finding. Run these against
the unfixed code to see them go RED, then apply the fix and confirm GREEN.
"""

import json
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError, connection, transaction
from django.test import TestCase

from teatree.backends.slack.queue_slice import SlicedQueue
from teatree.core.backend_protocols import DraftState
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import BotPing, PendingChatInjection
from teatree.core.notify_types import DELIVERED, NotifyReason, blocked
from teatree.core.review import head_provenance
from teatree.loop.scanners.slack_mentions import SlackMentionsScanner
from teatree.messaging.notify_with_fallback import notify_with_fallback
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab

# ---------------------------------------------------------------------------
# Helpers shared across findings
# ---------------------------------------------------------------------------

_PRIMARY_TARGET = "teatree.messaging.notify_with_fallback.notify_user_outcome"
_FALLBACK_TARGET = "teatree.messaging.notify_with_fallback.messaging_from_overlay"


def _delivering_backend() -> Any:
    from unittest.mock import MagicMock

    b = MagicMock()
    b.open_dm.return_value = "D-USER"
    b.post_message.return_value = {"ok": True, "ts": "1700000000.000100"}
    b.get_permalink.return_value = "https://acme.slack.com/archives/D-USER/p1700000000000100"
    b.fetch_message.return_value = {"ts": "1700000000.000100", "text": "the body"}
    return b


# ---------------------------------------------------------------------------
# F1: notify_with_fallback must not raise on OperationalError
# ---------------------------------------------------------------------------


class TestF1NeverRaiseDatabaseError(TestCase):
    """F1 — _stamp_transport / _upsert_botping catch only IntegrityError.

    Any other django.db.DatabaseError (OperationalError, etc.) propagates
    and violates the module contract 'Never raises into the calling turn'.
    """

    def test_stamp_transport_operational_error_does_not_raise(self) -> None:
        """BotPing.objects.filter().update() raises OperationalError in _stamp_transport.

        _stamp_transport must catch DatabaseError subclasses; notify_with_fallback
        must not see the exception (never-raise contract).
        """
        from unittest.mock import MagicMock

        # Patch the queryset that _stamp_transport calls to raise OperationalError.
        mock_qs = MagicMock()
        mock_qs.update.side_effect = OperationalError("disk full")

        with (
            patch(_PRIMARY_TARGET, return_value=DELIVERED),
            patch(
                "teatree.messaging.notify_with_fallback.BotPing.objects.filter",
                return_value=mock_qs,
            ),
        ):
            # Must not raise — contract is "never raises into the calling turn"
            result = notify_with_fallback(
                "hello",
                kind="info",
                idempotency_key="f1-stamp-opererr",
                audience=NotifyAudience.ADMIN_DELIVERY,
                user_id="U_ME",
            )
        # Primary DID deliver; the key is no exception was raised.
        assert result is not None

    def test_fallback_finalization_error_preserves_the_delivery_result_and_caller_transaction(self) -> None:
        def fail_finalization(
            execute: Callable[..., Any], sql: str, params: object, many: bool, context: object
        ) -> object:
            if sql.startswith("UPDATE") and BotPing._meta.db_table in sql and '"error_message"' in sql:
                return execute("SELECT missing_delivery_column", None, False, context)
            return execute(sql, params, many, context)

        for delivers in (True, False):
            key = f"f1-fallback-finalize-{delivers}"
            backend = _delivering_backend()
            if not delivers:
                backend.post_message.return_value = {"ok": False, "error": "unavailable"}
            with (
                self.subTest(delivers=delivers),
                transaction.atomic(),
                connection.execute_wrapper(fail_finalization),
                patch(_PRIMARY_TARGET, return_value=blocked(NotifyReason.DELIVERY_FAILED)),
                patch(_FALLBACK_TARGET, return_value=backend),
            ):
                result = notify_with_fallback(
                    "hello",
                    kind="info",
                    idempotency_key=key,
                    audience=NotifyAudience.ADMIN_DELIVERY,
                    user_id="U_ME",
                )
                assert result.delivered is delivers
                assert BotPing.objects.get(idempotency_key=key).status == BotPing.Status.SENDING


# ---------------------------------------------------------------------------
# F3: slack_mentions must record drained DMs before the queue cursor moves past them
# ---------------------------------------------------------------------------


class TestF3SlackMentionsRecordsDrainedDmsBeforeCommit(TestCase):
    """F3 — a drained DM is durably recorded before the queue cursor moves past it.

    Once the cursor has moved, a DM that was not yet persisted is never read again.
    """

    def test_drained_dm_row_exists_when_the_cursor_moves(self) -> None:
        backend = MagicMock()
        backend.user_id = "U_HUMAN"
        backend.fetch_mentions.return_value = []
        backend.auth_test.return_value = {"ok": True, "user_id": "U_BOT", "bot_id": "B_BOT"}
        backend.get_permalink.return_value = ""
        dm = {
            "type": "message",
            "channel_type": "im",
            "ts": "1700000099.000001",
            "user": "U_HUMAN",
            "channel": "D1",
            "text": "ping",
        }
        rows_at_advance: list[int] = []

        with TemporaryDirectory() as directory:
            queue = Path(directory) / "slack-events.jsonl"
            queue.write_text(json.dumps({"event": dm}) + "\n", encoding="utf-8")
            with (
                patch("teatree.backends.slack.receiver.default_queue_path", return_value=queue),
                patch.object(
                    SlicedQueue,
                    "advance",
                    side_effect=lambda *_args: rows_at_advance.append(PendingChatInjection.objects.count()),
                ),
            ):
                SlackMentionsScanner(backend=backend).scan()

        assert rows_at_advance == [1]


# ---------------------------------------------------------------------------
# F4: gitlab_approvals _record_emission must not create phantom blank-overlay Ticket
# ---------------------------------------------------------------------------


class TestF4GitlabApprovalsNoPhantomBlankOverlayTicket(TestCase):
    """F4 — _record_emission does get_or_create with overlay='' as default.

    When the URL maps to no existing Ticket, a phantom Ticket(overlay='')
    is created. Fix: use filter().first() and skip if no ticket exists,
    or pass the scanner's real overlay.
    """

    # ast-grep-ignore: ac-django-no-pytest-django-db
    pytestmark = pytest.mark.django_db

    def test_no_phantom_blank_overlay_ticket_created(self) -> None:
        """No phantom blank-overlay Ticket created for an unmapped URL.

        _record_emission with a URL that has no existing Ticket row must not
        create a new Ticket(overlay='').
        """
        from teatree.core.models import Ticket
        from teatree.loop.scanners.gitlab_approvals import _record_emission

        url = "https://gitlab.example/no-overlay/-/merge_requests/9999"
        assert not Ticket.objects.filter(issue_url=url).exists()

        _record_emission(url, "abc123")

        # Bug: a phantom Ticket(overlay='') is created.
        # Fix: no Ticket should be created if none existed.
        phantoms = Ticket.objects.filter(issue_url=url, overlay="")
        assert not phantoms.exists(), f"phantom blank-overlay Ticket was created: {list(phantoms.values())}"


# ---------------------------------------------------------------------------
# F7: pr_sweep solo-overlay squash merge must be SHA-bound and never
# return a misleading empty SHA on success.
# ---------------------------------------------------------------------------


class TestF7PrSweepBoundSquashSurfacesSha(TestCase):
    """F7 — the solo-overlay squash merge is bound and returns a non-empty SHA.

    The bound merge goes through ``execute_bound_merge``, which returns
    ``merged_sha or expected_head_oid`` from the merge response itself — never a
    silent empty on success, and SHA-bound so a force-push in the TOCTOU window
    can't slip an unreviewed head through.
    """

    def test_bound_merge_returns_non_empty_sha_on_success(self) -> None:
        from teatree.loop.scanners.pr_sweep_gitlab import GlabPrApiClient
        from tests.teatree_core.conftest import record_owned_pr_for_test, seed_merge_safe_verdict

        expected = "c" * 40
        record_owned_pr_for_test(slug="owner/repo", pr_id=42, head_sha=expected)
        seed_merge_safe_verdict(slug="owner/repo", pr_id=42, sha=expected)
        forge = GitLabApiStub(sha=expected, merge_body=json.dumps({"id": 42, "state": "merged"}))

        with (
            patch_gitlab(forge),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_draft_state", return_value=DraftState.NOT_DRAFT),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green"),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_same_repo", return_value=True),
            patch.object(head_provenance, "repo_is_internal", return_value=True),
            patch("teatree.backends.gitlab.client.GitLabCodeHost.current_user", return_value="merge-bot"),
        ):
            result = GlabPrApiClient().merge_pr_bound(slug="owner/repo", pr_id=42, expected_head_oid=expected)

        assert result.merged is True
        assert result.merged_sha == expected
