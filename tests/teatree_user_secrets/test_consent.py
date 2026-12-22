import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from teatree.core.models.operator_grant import OperatorGrant
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.user_secret import REMOVED_VALUE
from teatree.secret_store.factory_secrets import FactoryStoreError
from teatree.secret_store.secret_manager import MountedSecretStore
from teatree.secret_writer.client import PutResult, SecretWriterClient
from teatree.utils.consent_entry import approval_consent_entry

_CONSENT = '{"access":"a1","refresh":"r1"}'


class TestAPersonsApprovalConsentIsTheirOwnSecret(TestCase):
    def setUp(self) -> None:
        self.mount = Path(tempfile.mkdtemp())
        environment = patch.dict(os.environ, {"FACTORY_SECRET_DIR": str(self.mount)})
        environment.start()
        self.addCleanup(environment.stop)
        self.amy = Operator.objects.create(gitlab_handle="amy.lee", slack_id="U0AMY")
        self.entry = approval_consent_entry("gitlab", "amy.lee")

    def test_a_consent_is_written_through_the_secret_writer_into_the_persons_container(self) -> None:
        with patch.object(SecretWriterClient, "put", return_value=PutResult("ignored", "1")) as put:
            MountedSecretStore.store(self.entry, _CONSENT)

        put.assert_called_once_with("gitlab-consent", "amy.lee", None, _CONSENT)
        row = UserSecret.objects.get(operator=self.amy, kind="gitlab-consent")
        assert row.container_id == "factory-user-gitlab-amy-lee--consent"
        assert row.version == "1"

    def test_each_refresh_adds_a_version_to_the_same_container(self) -> None:
        with patch.object(SecretWriterClient, "put", side_effect=[PutResult("x", "1"), PutResult("x", "2")]):
            MountedSecretStore.store(self.entry, _CONSENT)
            MountedSecretStore.store(self.entry, '{"access":"a2","refresh":"r2"}')

        rows = UserSecret.objects.filter(operator=self.amy, kind="gitlab-consent")
        assert [(row.container_id, row.version) for row in rows] == [("factory-user-gitlab-amy-lee--consent", "2")]

    def test_the_consent_is_read_from_its_mounted_file(self) -> None:
        (self.mount / "factory-user-gitlab-amy-lee--consent").write_text(_CONSENT, encoding="utf-8")

        assert MountedSecretStore.reveal(self.entry) == _CONSENT

    def test_no_other_name_is_written(self) -> None:
        with (
            patch.object(SecretWriterClient, "put") as put,
            pytest.raises(FactoryStoreError, match="the factory writes no secret"),
        ):
            MountedSecretStore.store("gitlab/user/amy.lee/token", "glpat-x")

        put.assert_not_called()

    def test_a_consent_of_nobody_registered_is_refused(self) -> None:
        with patch.object(SecretWriterClient, "put") as put, pytest.raises(FactoryStoreError):
            MountedSecretStore.store(approval_consent_entry("gitlab", "stranger"), _CONSENT)

        put.assert_not_called()

    def test_it_is_writable_only_for_an_active_consent_while_the_secret_writer_answers(self) -> None:
        with patch.object(SecretWriterClient, "healthy", return_value=True):
            assert MountedSecretStore.write_refusal(self.entry)
            with patch.object(SecretWriterClient, "put", return_value=PutResult("x", "1")):
                MountedSecretStore.store(self.entry, _CONSENT)
            assert not MountedSecretStore.write_refusal(self.entry)
            assert MountedSecretStore.write_refusal("gitlab/user/amy.lee/token")
            UserSecret.objects.filter(kind="gitlab-consent").update(state=UserSecret.State.REMOVED)
            assert MountedSecretStore.write_refusal(self.entry)
        with patch.object(SecretWriterClient, "healthy", return_value=False):
            assert MountedSecretStore.write_refusal(self.entry)

    def test_a_refresh_of_a_removed_consent_stores_nothing_and_does_not_reactivate_it(self) -> None:
        self.amy.user = get_user_model().objects.create_user("amy")
        self.amy.save(update_fields=["user"])
        with patch.object(SecretWriterClient, "put", return_value=PutResult("x", "1")) as put:
            MountedSecretStore.store(self.entry, _CONSENT)
            OperatorGrant.objects.create(user=self.amy.user, forge="gitlab", expires_at=timezone.now())
            UserSecret.objects.filter(kind="gitlab-consent").update(state=UserSecret.State.REMOVED)
            with pytest.raises(FactoryStoreError, match="the consent was removed"):
                MountedSecretStore.store(self.entry, '{"access":"a2","refresh":"r2"}')

        assert put.call_count == 1
        assert UserSecret.objects.get(kind="gitlab-consent").state == UserSecret.State.REMOVED

    def test_removing_a_consent_ends_its_grant_for_every_process(self) -> None:
        self.amy.user = get_user_model().objects.create_user("amy")
        self.amy.save(update_fields=["user"])
        with patch.object(SecretWriterClient, "put", return_value=PutResult("x", "1")):
            MountedSecretStore.store(self.entry, _CONSENT)
            OperatorGrant.objects.create(user=self.amy.user, forge="gitlab", expires_at=timezone.now())
            assert MountedSecretStore.forget(self.entry)

        assert not OperatorGrant.objects.exists()

    def test_a_removed_marker_is_never_served_as_a_value(self) -> None:
        (self.mount / "factory-user-gitlab-amy-lee--consent").write_text(REMOVED_VALUE, encoding="utf-8")
        (self.mount / "factory-user-claude-amy-lee--max").write_text(REMOVED_VALUE, encoding="utf-8")

        assert MountedSecretStore.reveal(self.entry) is None
        assert MountedSecretStore.reveal("anthropic/amy-lee--max/oauth-token") is None

    def test_forgetting_a_consent_marks_it_removed_and_overwrites_its_value(self) -> None:
        with patch.object(SecretWriterClient, "put", return_value=PutResult("x", "1")) as put:
            MountedSecretStore.store(self.entry, _CONSENT)
            assert MountedSecretStore.forget(self.entry)

        assert put.call_args.args == ("gitlab-consent", "amy.lee", None, REMOVED_VALUE)
        assert UserSecret.objects.get(operator=self.amy, kind="gitlab-consent").state == UserSecret.State.REMOVED
        assert not MountedSecretStore.forget(self.entry)
