"""After-receipt visibility DM behaviour.

:func:`teatree.core.on_behalf_post_receipt.notify_user_on_behalf_post`
fires *after* a colleague-visible on-behalf post has published. It DMs
the user the destination + a clickable artifact link + a one-line
summary, recorded in the ``BotPing`` ledger. The Slack backend is mocked
at the ``MessagingBackend`` boundary (``open_dm`` + ``post_message`` +
``get_permalink``) — only the unstoppable transport is replaced; the
``notify_user`` orchestration and the ``BotPing`` ledger run for real.

Asserts:

*   default-ON → exactly one DM, containing the destination, a clickable
    ``[label](url)`` link, and the summary;
*   a second call for the same publication is idempotent, while a second
    publication to the same ``(target, action)`` gets its own receipt;
*   a permalink-lookup failure falls back to the canonical URL (no raise);
*   a Slack non-delivery records one ``BotPing`` FAILED and never raises.
"""

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.models import BotPing
from teatree.core.on_behalf_post_receipt import PublishedPost, notify_user_on_behalf_post
from tests._control_store import bound_control_store

_GITLAB_X_KEY = "on_behalf_post:org/repo!7:post_comment:https://gitlab.example/x"


def _stub_backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = "D-OPERATOR"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.0001"}
    backend.get_permalink.return_value = "https://slack.example/archives/D-OPERATOR/p1"
    return backend


def _post_message_text(call_args: Any) -> str:
    _, kwargs = call_args
    return str(kwargs.get("text", ""))


class TestAfterReceiptDm(TestCase):
    def setUp(self) -> None:
        self.control_store = bound_control_store(self)

    def _set_messaging(self, backend: MagicMock) -> None:
        patcher = patch("teatree.core.notify.messaging_from_overlay", lambda: backend)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_on_emits_one_dm_with_destination_link_summary(self) -> None:
        self.control_store.set_setting("overlays", {"t3-teatree": {"slack_user_id": "U-OPERATOR"}})
        backend = _stub_backend()
        self._set_messaging(backend)

        notify_user_on_behalf_post(
            post=PublishedPost(
                target="org/repo!7",
                action="post_comment",
                destination="review channel C-eng",
                artifact_url="https://gitlab.example/org/repo/-/merge_requests/7#note_42",
                summary="LGTM on org/repo!7",
            ),
            actor="owner",
        )

        key = "on_behalf_post:org/repo!7:post_comment:https://gitlab.example/org/repo/-/merge_requests/7#note_42"
        ping = BotPing.objects.get(idempotency_key=key)
        assert ping.kind == BotPing.Kind.INFO
        assert ping.status == BotPing.Status.SENT
        backend.post_message.assert_called_once()
        sent = _post_message_text(backend.post_message.call_args)
        assert "review channel C-eng" in sent
        assert "LGTM on org/repo!7" in sent
        # maybe_linkify converts [label](url) → <url|label>; the artifact
        # URL must be present in the rendered Slack link.
        assert "https://gitlab.example/org/repo/-/merge_requests/7#note_42" in sent

    def test_non_url_artifact_id_is_not_leaked_as_a_dead_link(self) -> None:
        # C3: when the artifact is a non-URL internal id (a raw Slack channel id, a
        # note_id/discussion_id/line_code), the receipt must NOT emit it as a dead
        # ``[id](id)`` markdown link. The id appears ONLY in ``artifact_url`` here, so
        # its absence proves the guard dropped the link rather than a coincidence.
        self.control_store.set_setting("overlays", {"t3-teatree": {"slack_user_id": "U-OPERATOR"}})
        backend = _stub_backend()
        self._set_messaging(backend)

        notify_user_on_behalf_post(
            post=PublishedPost(
                target="org/repo!7",
                action="post_comment",
                destination="the review channel",
                artifact_url="C07ABCDEF",
                summary="left a review note",
            ),
            actor="owner",
        )

        ping = BotPing.objects.get(idempotency_key="on_behalf_post:org/repo!7:post_comment:C07ABCDEF")
        assert ping.status == BotPing.Status.SENT
        assert "the review channel" in ping.text
        assert "left a review note" in ping.text
        assert "C07ABCDEF" not in ping.text
        assert "](" not in ping.text

    def test_double_call_idempotent(self) -> None:
        self.control_store.set_setting("overlays", {"t3-teatree": {"slack_user_id": "U-OPERATOR"}})
        backend = _stub_backend()
        self._set_messaging(backend)

        for _ in range(2):
            notify_user_on_behalf_post(
                post=PublishedPost(
                    target="org/repo!7",
                    action="post_comment",
                    destination="review channel C-eng",
                    artifact_url="https://gitlab.example/x",
                    summary="LGTM",
                ),
                actor="owner",
            )

        assert BotPing.objects.filter(idempotency_key=_GITLAB_X_KEY).count() == 1
        assert backend.post_message.call_count == 1

    def test_second_publication_to_the_same_target_gets_its_own_receipt(self) -> None:
        self.control_store.set_setting("overlays", {"t3-teatree": {"slack_user_id": "U-OPERATOR"}})
        backend = _stub_backend()
        self._set_messaging(backend)

        for note in ("note_1", "note_2"):
            notify_user_on_behalf_post(
                post=PublishedPost(
                    target="org/repo!7",
                    action="post_comment",
                    destination="review channel C-eng",
                    artifact_url=f"https://gitlab.example/org/repo/-/merge_requests/7#{note}",
                    summary=f"comment {note}",
                ),
                actor="owner",
            )

        assert BotPing.objects.filter(idempotency_key__startswith="on_behalf_post:org/repo!7:post_comment").count() == 2
        assert backend.post_message.call_count == 2

    def test_permalink_lookup_failure_falls_back_to_canonical_url(self) -> None:
        self.control_store.set_setting("overlays", {"t3-teatree": {"slack_user_id": "U-OPERATOR"}})
        backend = _stub_backend()
        backend.get_permalink.side_effect = RuntimeError("slack permalink boom")
        self._set_messaging(backend)

        # Must not raise — the post already happened.
        notify_user_on_behalf_post(
            post=PublishedPost(
                target="org/repo!7",
                action="post_comment",
                destination="review channel C-eng",
                artifact_url="https://gitlab.example/org/repo/-/merge_requests/7",
                summary="LGTM",
            ),
            actor="owner",
        )

        ping = BotPing.objects.get(
            idempotency_key="on_behalf_post:org/repo!7:post_comment:https://gitlab.example/org/repo/-/merge_requests/7"
        )
        # Permalink lookup failed → BotPing.permalink is empty but the DM
        # still SENT carrying the canonical artifact URL in its body.
        assert ping.status == BotPing.Status.SENT
        assert "https://gitlab.example/org/repo/-/merge_requests/7" in ping.text

    def test_notify_failure_does_not_raise_and_records_durable_row(self) -> None:
        self.control_store.set_setting("overlays", {"t3-teatree": {"slack_user_id": "U-OPERATOR"}})
        backend = _stub_backend()
        backend.post_message.return_value = {"ok": False, "error": "missing_scope"}
        self._set_messaging(backend)

        # Record-and-proceed: never raise into the caller.
        notify_user_on_behalf_post(
            post=PublishedPost(
                target="org/repo!7",
                action="post_comment",
                destination="review channel C-eng",
                artifact_url="https://gitlab.example/x",
                summary="LGTM",
            ),
            actor="owner",
        )

        ping = BotPing.objects.get(idempotency_key=_GITLAB_X_KEY)
        assert ping.status == BotPing.Status.FAILED

    def test_the_receipt_opens_with_who_acted(self) -> None:
        self.control_store.set_setting("overlays", {"t3-teatree": {"slack_user_id": "U-OPERATOR"}})
        self._set_messaging(_stub_backend())

        for actor, target in (("owner", "org/repo!7"), ("bot", "org/repo!8")):
            notify_user_on_behalf_post(
                post=PublishedPost(
                    target=target,
                    action="post_comment",
                    destination=f"review channel {target}",
                    artifact_url="C07ABCDEF",
                    summary="left a review note",
                ),
                actor=actor,
            )

        owner = BotPing.objects.get(idempotency_key="on_behalf_post:org/repo!7:post_comment:C07ABCDEF")
        bot = BotPing.objects.get(idempotency_key="on_behalf_post:org/repo!8:post_comment:C07ABCDEF")
        assert owner.text.startswith("Posted under your identity to review channel org/repo!7.")
        assert bot.text.startswith("Posted by the factory bot to review channel org/repo!8.")
        assert "under your identity" not in bot.text

    def test_a_receipt_without_an_actor_is_refused(self) -> None:
        with pytest.raises(TypeError):
            notify_user_on_behalf_post(  # type: ignore[call-arg]
                post=PublishedPost(
                    target="org/repo!7",
                    action="post_comment",
                    destination="review",
                    artifact_url="https://gitlab.example/x",
                    summary="done",
                ),
            )
