"""The receiver takes only signed deliveries of a served forge: each refusal before anything is stored, then one row."""

import base64
import hashlib
import hmac
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings

from teatree.core.models import GitHubAppInstallation, IncomingEvent
from teatree.secret_store.factory_secrets import MOUNT_DIR_SETTING
from teatree.secret_store.secret_registry import GITHUB_APP_WEBHOOK, GITHUB_HOOK_WEBHOOK, GITLAB_HOOK_WEBHOOK
from teatree.types import RawAPIDict
from teatree.utils.django_bootstrap import SESSIONLESS_MIDDLEWARE
from teatree.webhook_receiver.rate_limit import WebhookRateLimiter, webhook_rate_limiter
from tests import _github_deliveries as deliveries

_GITLAB_KEY_BYTES = b"an-invented-gitlab-signing-key!!"
_GITLAB_KEY = "whsec_" + base64.b64encode(_GITLAB_KEY_BYTES).decode()
_APP_SECRET = "an-invented-app-webhook-secret"
_GITLAB_MERGE_REQUEST: RawAPIDict = {
    "object_kind": "merge_request",
    "user": {"username": "example-person"},
    "project": {"id": 900101, "path_with_namespace": "example-group/example-project"},
    "object_attributes": {
        "iid": 3,
        "action": "open",
        "updated_at": "2026-12-01 10:00:00 UTC",
        "url": "https://gitlab.com/x",
    },
}
_BOTH = frozenset({"github", "gitlab"})


@override_settings(
    ROOT_URLCONF="teatree.webhook_receiver.urls",
    MIDDLEWARE=list(SESSIONLESS_MIDDLEWARE),
    WEBHOOK_FORGES=_BOTH,
    FACTORY_HANDLE_EVENTS_IN_PROCESS=False,
)
class ReceiverTestCase(TestCase):
    def setUp(self) -> None:
        webhook_rate_limiter.cache_clear()
        self.secrets = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for row, value in (
            (GITHUB_APP_WEBHOOK, _APP_SECRET),
            (GITHUB_HOOK_WEBHOOK, deliveries.SECRET),
            (GITLAB_HOOK_WEBHOOK, _GITLAB_KEY),
        ):
            (self.secrets / row.ids.cluster).write_text(f"{value}\n", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {MOUNT_DIR_SETTING: str(self.secrets)}))

    def github(
        self,
        payload: RawAPIDict,
        *,
        event: str = "pull_request",
        target: str = f"repository-{deliveries.REPO_ID}",
        secret: str = deliveries.SECRET,
        **headers: str,
    ) -> int:
        body = deliveries.body_of(payload)
        kind, _, target_id = target.partition("-")
        sent = {
            "HTTP_X_GITHUB_DELIVERY": "00000000-0000-4000-8000-000000000001",
            "HTTP_X_GITHUB_EVENT": event,
            "HTTP_X_GITHUB_HOOK_INSTALLATION_TARGET_TYPE": kind,
            "HTTP_X_GITHUB_HOOK_INSTALLATION_TARGET_ID": target_id,
            "HTTP_X_HUB_SIGNATURE_256": deliveries.signature(body, secret),
        } | headers
        content_type = sent.pop("content_type", "application/json")
        return self.client.post("/hooks/github/", body, content_type=content_type, **sent).status_code

    def gitlab(
        self, payload: RawAPIDict, *, event: str = "Merge Request Hook", key: bytes = _GITLAB_KEY_BYTES, age: int = 0
    ) -> int:
        body, delivery, timestamp = deliveries.body_of(payload), "msg_an-invented-delivery", str(int(time.time()) - age)
        signed = hmac.new(key, f"{delivery}.{timestamp}.".encode() + body, hashlib.sha256).digest() if key else b""
        sent = {"HTTP_X_GITLAB_EVENT": event, "HTTP_WEBHOOK_ID": delivery, "HTTP_WEBHOOK_TIMESTAMP": timestamp}
        if key:
            sent["HTTP_WEBHOOK_SIGNATURE"] = f"v1,{base64.b64encode(signed).decode()}"
        return self.client.post("/hooks/gitlab/", body, content_type="application/json", **sent).status_code

    @staticmethod
    def stored() -> int:
        return IncomingEvent.objects.count()


class TestEveryRefusalIsDecidedBeforeAnythingIsStored(ReceiverTestCase):
    def test_each_malformed_unproven_or_unserved_delivery_is_refused_with_its_status(self) -> None:
        pull = deliveries.pull_request()
        too_long = str(26 * 1024 * 1024)
        cases = {
            "no delivery id": (400, lambda: self.github(pull, HTTP_X_GITHUB_DELIVERY="")),
            "a hook kind that is no hook": (400, lambda: self.github(pull, target="marketplace-1")),
            "not json": (415, lambda: self.github(pull, content_type="text/plain")),
            "no declared length": (411, lambda: self.github(pull, CONTENT_LENGTH="")),
            "a length that is no number": (400, lambda: self.github(pull, CONTENT_LENGTH="12a")),
            "a body over the cap": (413, lambda: self.github(pull, CONTENT_LENGTH=too_long)),
            "an event the factory does not take": (400, lambda: self.github(pull, event="star")),
            "no signature": (401, lambda: self.github(pull, HTTP_X_HUB_SIGNATURE_256="")),
            "a malformed signature": (401, lambda: self.github(pull, HTTP_X_HUB_SIGNATURE_256="sha256=zz")),
            "a signature of another secret": (401, lambda: self.github(pull, secret="another-invented-secret")),
            "a hook's body relabelled as the App's": (
                401,
                lambda: self.github(pull, target=f"integration-{deliveries.APP_ID}"),
            ),
            "a hook speaking of another repository": (403, lambda: self.github(pull, target="repository-900099")),
            "a gitlab signature by another key": (401, lambda: self.gitlab(_GITLAB_MERGE_REQUEST, key=b"x" * 32)),
            "a gitlab delivery with no signature": (401, lambda: self.gitlab(_GITLAB_MERGE_REQUEST, key=b"")),
            "a gitlab delivery signed long ago": (401, lambda: self.gitlab(_GITLAB_MERGE_REQUEST, age=3600)),
            "a gitlab family the factory does not take": (
                400,
                lambda: self.gitlab(_GITLAB_MERGE_REQUEST, event="Job Hook"),
            ),
        }
        for name, (status, send) in cases.items():
            with self.subTest(name):
                assert send() == status

        assert self.stored() == 0

    def test_a_body_that_is_not_the_one_signed_is_refused(self) -> None:
        signed = deliveries.body_of(deliveries.pull_request())
        changed = deliveries.body_of(deliveries.pull_request(number=8))
        status = self.client.post(
            "/hooks/github/",
            changed,
            content_type="application/json",
            HTTP_X_GITHUB_DELIVERY="d-2",
            HTTP_X_GITHUB_EVENT="pull_request",
            HTTP_X_GITHUB_HOOK_INSTALLATION_TARGET_TYPE="repository",
            HTTP_X_GITHUB_HOOK_INSTALLATION_TARGET_ID=str(deliveries.REPO_ID),
            HTTP_X_HUB_SIGNATURE_256=deliveries.signature(signed),
        ).status_code

        assert (status, self.stored()) == (401, 0)

    def test_a_secret_that_cannot_be_read_is_unavailable_and_one_not_mounted_is_unsigned(self) -> None:
        (self.secrets / GITHUB_HOOK_WEBHOOK.ids.cluster).unlink()
        assert self.github(deliveries.pull_request()) == 401

        (self.secrets / GITHUB_HOOK_WEBHOOK.ids.cluster).mkdir()
        assert self.github(deliveries.pull_request()) == 503

        with patch.dict(os.environ, {MOUNT_DIR_SETTING: ""}):
            assert self.github(deliveries.pull_request()) == 503
        assert self.stored() == 0

    def test_a_forge_the_instance_does_not_serve_is_not_found(self) -> None:
        with override_settings(WEBHOOK_FORGES=frozenset({"gitlab"})):
            assert self.github(deliveries.pull_request()) == 404
        with override_settings(WEBHOOK_FORGES=frozenset()):
            assert self.gitlab(_GITLAB_MERGE_REQUEST) == 404

    def test_a_storm_of_signed_deliveries_is_held_to_the_forge_s_allowance(self) -> None:
        with patch("teatree.webhook_receiver.views.webhook_rate_limiter", return_value=WebhookRateLimiter(capacity=1)):
            first = self.github(deliveries.pull_request(), HTTP_X_GITHUB_DELIVERY="d-a")
            second = self.github(deliveries.pull_request(), HTTP_X_GITHUB_DELIVERY="d-b")

        assert (first, second, self.stored()) == (200, 429, 1)


class TestASignedDeliveryIsStoredOnce(ReceiverTestCase):
    def test_a_signed_pull_request_delivery_becomes_one_webhook_row_and_its_redelivery_none(self) -> None:
        assert self.github(deliveries.pull_request()) == 200
        assert self.github(deliveries.pull_request()) == 200

        event = IncomingEvent.objects.get()
        assert (event.source, event.origin, event.event_name, event.signer, event.repo_key) == (
            IncomingEvent.Source.GITHUB,
            IncomingEvent.Origin.WEBHOOK,
            "pull_request",
            f"repository-{deliveries.REPO_ID}",
            f"github:{deliveries.REPO_ID}",
        )

    def test_one_change_delivered_under_two_delivery_ids_is_one_row(self) -> None:
        assert self.github(deliveries.pull_request("synchronize"), HTTP_X_GITHUB_DELIVERY="d-e") == 200
        assert self.github(deliveries.pull_request("synchronize"), HTTP_X_GITHUB_DELIVERY="d-f") == 200

        assert self.stored() == 1

    def test_github_s_ping_is_answered_once_signed_and_stored_nowhere(self) -> None:
        assert self.github({"zen": "An invented saying.", "hook_id": 1}, event="ping") == 200
        assert self.stored() == 0

    def test_a_gitlab_delivery_signed_with_the_hook_s_key_is_stored(self) -> None:
        assert self.gitlab(_GITLAB_MERGE_REQUEST) == 200

        assert IncomingEvent.objects.get().source == IncomingEvent.Source.GITLAB


class TestCISignalsAreNotStored(ReceiverTestCase):
    def test_completed_github_checks_are_acknowledged_without_an_event_row(self) -> None:
        assert self.github(deliveries.check_suite(), event="check_suite") == 200
        assert self.stored() == 0

    def test_completed_gitlab_pipeline_is_acknowledged_without_an_event_row(self) -> None:
        payload: RawAPIDict = {
            "object_kind": "pipeline",
            "project": _GITLAB_MERGE_REQUEST["project"],
            "merge_request": {"iid": 3},
            "object_attributes": {"id": 12, "status": "success", "sha": "a" * 40},
        }

        assert self.gitlab(payload, event="Pipeline Hook") == 200
        assert self.stored() == 0


class TestAnAppDeliveryPassesTheInstallationLedger(ReceiverTestCase):
    _APP = f"integration-{deliveries.APP_ID}"

    def test_a_new_installation_is_taken_and_a_repository_the_owner_has_not_confirmed_is_not(self) -> None:
        created = deliveries.installation("created")
        assert self.github(created, event="installation", target=self._APP, secret=_APP_SECRET) == 200
        assert (
            self.github(deliveries.pull_request(), target=self._APP, secret=_APP_SECRET, HTTP_X_GITHUB_DELIVERY="d-c")
            == 403
        )

        assert list(IncomingEvent.objects.values_list("event_name", flat=True)) == ["installation"]

    def test_a_confirmed_repository_s_delivery_is_taken(self) -> None:
        installation = GitHubAppInstallation.objects.observed(
            app_id=deliveries.APP_ID, installation_id=deliveries.INSTALLATION_ID, account_login="example-owner"
        )
        installation.repositories.create(repo_id=deliveries.REPO_ID, confirmed=True)

        assert self.github(deliveries.pull_request(), target=self._APP, secret=_APP_SECRET) == 200

    def test_a_lifecycle_action_the_ledger_does_not_list_is_refused(self) -> None:
        renamed = deliveries.installation("renamed")
        assert self.github(renamed, event="installation", target=self._APP, secret=_APP_SECRET) == 403
