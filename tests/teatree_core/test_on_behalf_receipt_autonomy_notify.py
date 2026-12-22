"""Every autonomy tier sends the after-receipt DM on on-behalf actions."""

from unittest.mock import MagicMock

import pytest

from teatree.core.models import BotPing, ConfigSetting
from teatree.core.on_behalf_post_receipt import PublishedPost, notify_user_on_behalf_post
from tests._control_store import ControlStore
from tests._overlay_answer import answer_overlays

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


def _stage(
    control_store: ControlStore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    overlay: str,
    autonomy: str,
) -> None:
    control_store.set_setting("overlays", {overlay: {"slack_user_id": "U-OPERATOR"}})
    answer_overlays(monkeypatch)
    monkeypatch.setenv("T3_OVERLAY_NAME", overlay)
    ConfigSetting.objects.set_value("autonomy", autonomy, scope=overlay)


def _stub_backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = "D-OPERATOR"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.0001"}
    backend.get_permalink.return_value = "https://slack.example/archives/D-OPERATOR/p1"
    return backend


def _post(action: str) -> None:
    notify_user_on_behalf_post(
        post=PublishedPost(
            target="client/product!42",
            action=action,
            destination="review channel C-eng",
            artifact_url="https://gitlab.example/client/product/-/merge_requests/42#note_7",
            summary=f"{action} on client/product!42",
        ),
        actor="owner",
    )


class TestNotifyTierFiresAfterReceiptDm:
    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        self.control_store = control_store
        self.monkeypatch = monkeypatch

    def test_client_notify_approve_fires_exactly_one_dm(self) -> None:
        """The ``notify`` tier sends a receipt."""
        _stage(
            self.control_store,
            self.monkeypatch,
            overlay="t3-client",
            autonomy="notify",
        )
        backend = _stub_backend()
        self.monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda: backend)

        _post("approve")

        backend.post_message.assert_called_once()
        assert (
            BotPing.objects.filter(idempotency_key__startswith="on_behalf_post:client/product!42:approve").count() == 1
        )

    def test_client_notify_post_comment_fires_exactly_one_dm(self) -> None:
        _stage(self.control_store, self.monkeypatch, overlay="t3-client", autonomy="notify")
        backend = _stub_backend()
        self.monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda: backend)

        _post("post_comment")

        backend.post_message.assert_called_once()

    def test_full_teatree_action_also_fires_dm(self) -> None:
        _stage(self.control_store, self.monkeypatch, overlay="t3-teatree", autonomy="full")
        backend = _stub_backend()
        self.monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda: backend)

        _post("approve")

        backend.post_message.assert_called_once()
        assert BotPing.objects.count() == 1
