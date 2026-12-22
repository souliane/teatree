import json
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import OnBehalfApproval, OperatorIdentity
from teatree.core.models.operator_grant import (
    OperatorGrant,
    OperatorGrantTokens,
    OperatorGrantUnreadableError,
    forget_stored_grants,
)
from teatree.utils.secrets import read_pass, write_pass


class OperatorGrantTestCase(TestCase):
    def setUp(self) -> None:
        self.alice = get_user_model().objects.create_superuser("alice", email="", password="unused")
        self.bob = get_user_model().objects.create_superuser("bob", email="", password="unused")
        self.expires_at = timezone.now() + timedelta(hours=1)

    def _store(self, user: object, forge: str, access: str, refresh: str, scope: str = "") -> OperatorGrant:
        return OperatorGrant.objects.store(
            user=user,  # type: ignore[arg-type]
            forge=forge,
            tokens=OperatorGrantTokens(access, refresh, self.expires_at, scope=scope),
        )

    def test_the_tokens_are_the_persons_own_secret_and_the_row_keeps_none_of_them(self) -> None:
        OperatorIdentity.objects.create(user=self.alice, platform="gitlab", handle="alice", external_id="1")

        grant = self._store(self.alice, "gitlab", "access-alice", "refresh-alice")

        stored = read_pass("gitlab/user/alice/approval-consent")
        assert json.loads(stored) == {"access": "access-alice", "refresh": "refresh-alice"}
        row_values = [str(value) for value in OperatorGrant.objects.filter(pk=grant.pk).values().get().values()]
        assert not any("access-alice" in value or "refresh-alice" in value for value in row_values)
        assert grant.reveal().access_token == "access-alice"
        assert grant.reveal().refresh_token == "refresh-alice"

    def test_one_users_consent_is_never_served_to_another(self) -> None:
        OperatorIdentity.objects.create(user=self.alice, platform="github", handle="alice", external_id="1")
        OperatorIdentity.objects.create(user=self.bob, platform="github", handle="bob", external_id="2")
        for user, token in ((self.alice, "old"), (self.bob, "bob")):
            self._store(user, "github", f"access-{token}", f"refresh-{token}")
        self._store(self.alice, "github", "access-new", "refresh-new")

        assert OperatorGrant.objects.count() == 2
        assert OperatorGrant.objects.get(user=self.alice).reveal().refresh_token == "refresh-new"
        assert OperatorGrant.objects.get(user=self.bob).reveal().refresh_token == "refresh-bob"

    def test_a_stored_value_the_row_does_not_record_is_never_used(self) -> None:
        OperatorIdentity.objects.create(user=self.alice, platform="gitlab", handle="alice", external_id="1")
        grant = self._store(self.alice, "gitlab", "access-alice", "refresh-alice")
        forget_stored_grants()
        write_pass("gitlab/user/alice/approval-consent", '{"access":"older","refresh":"older"}')

        with pytest.raises(OperatorGrantUnreadableError, match="not the newest one yet") as raised:
            grant.reveal()
        assert not raised.value.absent

    def test_the_process_that_stored_a_refresh_reads_it_before_its_mounted_copy_catches_up(self) -> None:
        OperatorIdentity.objects.create(user=self.alice, platform="gitlab", handle="alice", external_id="1")
        self._store(self.alice, "gitlab", "access-1", "refresh-1")
        stale = read_pass("gitlab/user/alice/approval-consent")
        grant = self._store(self.alice, "gitlab", "access-2", "refresh-2")
        write_pass("gitlab/user/alice/approval-consent", stale)

        assert grant.reveal().access_token == "access-2"

    def test_a_consent_with_no_stored_value_is_absent(self) -> None:
        OperatorIdentity.objects.create(user=self.alice, platform="gitlab", handle="alice", external_id="1")
        grant = OperatorGrant.objects.create(user=self.alice, forge="gitlab", expires_at=self.expires_at)

        with pytest.raises(OperatorGrantUnreadableError, match="holds no value") as raised:
            grant.reveal()
        assert raised.value.absent

    def test_unsupported_forge_is_refused(self) -> None:
        with pytest.raises(ValueError, match="supported forge"):
            self._store(self.alice, "slack", "access", "refresh")

    def test_a_user_without_that_forge_login_stores_nothing(self) -> None:
        with pytest.raises(ValueError, match="gitlab login"):
            self._store(self.alice, "gitlab", "access", "refresh")

        assert not OperatorGrant.objects.exists()

    def test_token_for_approval_requires_the_grant_owner_and_exact_consent(self) -> None:
        OperatorIdentity.objects.create(user=self.alice, platform="gitlab", handle="alice", external_id="1")
        OperatorIdentity.objects.create(user=self.bob, platform="gitlab", handle="bob", external_id="2")
        grant = self._store(self.alice, "gitlab", "access-alice", "refresh-alice", scope="api")
        tokens = grant.reveal()
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:alice")

        assert grant.token_for("approve", "org/repo!7", "gitlab:alice", tokens=tokens) == "access-alice"
        with pytest.raises(PermissionError):
            grant.token_for("approve", "org/repo!8", "gitlab:alice", tokens=tokens)
        with pytest.raises(PermissionError):
            grant.token_for("approve", "org/repo!7", "gitlab:bob", tokens=tokens)

        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:bob")
        with pytest.raises(PermissionError, match="does not belong"):
            grant.token_for("approve", "org/repo!7", "gitlab:bob", tokens=tokens)

        grant.scope = "read_user"
        with pytest.raises(PermissionError, match="approval scope"):
            grant.token_for("approve", "org/repo!7", "gitlab:alice", tokens=tokens)

        grant.scope = "api"
        grant.expires_at = timezone.now() - timedelta(seconds=1)
        with pytest.raises(PermissionError, match="cannot authorize"):
            grant.token_for("approve", "org/repo!7", "gitlab:alice", tokens=tokens)

    def test_token_for_approval_requires_the_grant_owners_forge_identity(self) -> None:
        gitlab = OperatorIdentity.objects.create(user=self.alice, platform="gitlab", handle="alice", external_id="1")
        OperatorIdentity.objects.create(user=self.alice, platform="slack", handle="U-ALICE")
        grant = self._store(self.alice, "gitlab", "access-alice", "refresh-alice", scope="api")
        tokens = grant.reveal()
        gitlab.delete()
        OnBehalfApproval.record("org/repo!7", "approve", "slack:U-ALICE")

        with pytest.raises(PermissionError, match="does not belong"):
            grant.token_for("approve", "org/repo!7", "slack:U-ALICE", tokens=tokens)

    def _gitlab_grant_with_consent(self, action: str = "approve") -> tuple[OperatorGrant, OperatorGrantTokens]:
        OperatorIdentity.objects.create(user=self.alice, platform="gitlab", handle="alice", external_id="1")
        OnBehalfApproval.record("org/repo!7", action, "gitlab:alice")
        grant = self._store(self.alice, "gitlab", "access-alice", "refresh-alice", scope="api")
        return grant, grant.reveal()

    def test_token_for_approval_refuses_a_demoted_operator(self) -> None:
        grant, tokens = self._gitlab_grant_with_consent()
        self.alice.is_superuser = False
        self.alice.save(update_fields=["is_superuser"])

        with pytest.raises(PermissionError, match="does not belong"):
            grant.token_for("approve", "org/repo!7", "gitlab:alice", tokens=tokens)

    def test_token_for_approval_spends_its_consent_once(self) -> None:
        grant, tokens = self._gitlab_grant_with_consent()
        OnBehalfApproval.objects.update(consumed_at=timezone.now())

        with pytest.raises(PermissionError, match="no consent"):
            grant.token_for("approve", "org/repo!7", "gitlab:alice", tokens=tokens)

    def test_github_grant_with_a_blank_scope_authorizes_approve_only_with_a_matching_consent(self) -> None:
        OperatorIdentity.objects.create(user=self.alice, platform="github", handle="alice", external_id="1")
        grant = self._store(self.alice, "github", "access-alice", "refresh-alice")
        tokens = grant.reveal()

        with pytest.raises(PermissionError, match="no consent"):
            grant.token_for("approve", "org/repo!7", "github:alice", tokens=tokens)

        OnBehalfApproval.record("org/repo!7", "approve", "github:alice")
        assert grant.token_for("approve", "org/repo!7", "github:alice", tokens=tokens) == "access-alice"

    def test_token_for_serves_only_approve_and_unapprove(self) -> None:
        grant, tokens = self._gitlab_grant_with_consent("post_comment")

        with pytest.raises(PermissionError, match="cannot authorize"):
            grant.token_for("post_comment", "org/repo!7", "gitlab:alice", tokens=tokens)
