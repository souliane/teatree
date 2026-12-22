import hashlib
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError, IntegrityError, transaction
from django.test import TestCase
from django.views.debug import ExceptionReporter

from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.user_secret import REMOVED_VALUE, UserSecretError, UserSecretManager, fingerprint
from teatree.secret_store.user_secret_ids import UserSecretIdError
from teatree.secret_writer.client import PutResult, SecretWriterClient, SecretWriterError

CANARY = "sk-ant-oat01-user-secret-canary"


@contextmanager
def fake_writer() -> Iterator[MagicMock]:
    versions = iter(range(1, 100))
    with patch.object(
        SecretWriterClient, "put", side_effect=lambda *_: PutResult("ignored", str(next(versions)))
    ) as put:
        yield put


class UserSecretTestCase(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        self.amy = Operator.objects.create(gitlab_handle="Amy.Doe", slack_id="U0AMY")


class TestPlug(UserSecretTestCase):
    def test_four_labels_give_four_rows_and_four_writer_calls(self) -> None:
        labels = ("max", "team", "spare", "night_shift")
        with fake_writer() as put:
            for label in labels:
                UserSecret.objects.plug(self.amy, "claude", label, f"{CANARY}-{label}", by="amy")

        assert [call.args for call in put.call_args_list] == [
            ("claude", "Amy.Doe", label, f"{CANARY}-{label}") for label in labels
        ]
        assert sorted(UserSecret.objects.filter(operator=self.amy).values_list("container_id", flat=True)) == sorted(
            f"factory-user-claude-amy-doe--{label}" for label in labels
        )

    def test_the_value_is_stored_nowhere_and_the_fingerprint_is_not_a_plain_hash_of_it(self) -> None:
        with fake_writer():
            row = UserSecret.objects.plug(self.amy, "anthropic", "work", CANARY, by="amy")

        stored = UserSecret.objects.filter(pk=row.pk).values().get()
        assert all(CANARY not in str(value) for value in stored.values())
        assert len(row.fingerprint) == 12
        assert row.fingerprint != hashlib.sha256(CANARY.encode()).hexdigest()[:12]
        assert row.state == UserSecret.State.ACTIVE

    def test_a_gitlab_secret_takes_no_label_and_the_writer_gets_none(self) -> None:
        with fake_writer() as put:
            row = UserSecret.objects.plug(self.amy, "gitlab", "", CANARY, by="amy")

        assert put.call_args.args == ("gitlab", "Amy.Doe", None, CANARY)
        assert (row.container_id, row.label) == ("factory-user-gitlab-amy-doe", "")

    def test_plugging_a_removed_label_again_reactivates_the_one_row_with_the_new_version(self) -> None:
        with fake_writer():
            first = UserSecret.objects.plug(self.amy, "claude", "max", "first", by="amy")
            first.remove()
            again = UserSecret.objects.plug(self.amy, "claude", "max", "second", by="amy")

        assert again.pk == first.pk
        assert (again.state, again.version, again.removed_at) == (UserSecret.State.ACTIVE, "3", None)
        assert again.fingerprint != first.fingerprint

    def test_a_container_another_person_holds_is_refused_before_the_writer_is_called(self) -> None:
        jane = Operator.objects.create(gitlab_handle="jane.doe", slack_id="U0JANE")
        other = Operator.objects.create(gitlab_handle="jane-doe", slack_id="U0OTHER")
        with fake_writer() as put:
            UserSecret.objects.plug(jane, "claude", "max", "jane's", by="jane")
            with pytest.raises(UserSecretError, match="factory-user-claude-jane-doe--max"):
                UserSecret.objects.plug(other, "claude", "max", CANARY, by="other")

        assert put.call_count == 1
        assert UserSecret.objects.get().operator == jane

    def test_a_second_operator_whose_handle_reads_the_same_holds_no_secret_of_any_label(self) -> None:
        jane = Operator.objects.create(gitlab_handle="jane.doe", slack_id="U0JANE")
        other = Operator.objects.create(gitlab_handle="Jane-Doe", slack_id="U0OTHER")
        with fake_writer() as put:
            UserSecret.objects.plug(jane, "claude", "max", "jane's", by="jane")
            with pytest.raises(UserSecretError, match=r"name the same secrets; only jane\.doe may hold them"):
                UserSecret.objects.plug(other, "claude", "team", CANARY, by="other")
            with pytest.raises(UserSecretError, match=r"only jane\.doe may hold them"):
                UserSecret.objects.plug(other, "anthropic", "org", CANARY, by="other")

        assert put.call_count == 1
        assert set(UserSecret.objects.values_list("operator__gitlab_handle", flat=True)) == {"jane.doe"}

    def test_a_bad_name_is_refused_with_no_writer_call(self) -> None:
        with fake_writer() as put:
            for kind, label in (("claude", ""), ("claude", "has-hyphen"), ("gitlab", "max"), ("slack", "x")):
                with pytest.raises(UserSecretIdError):
                    UserSecret.objects.plug(self.amy, kind, label, CANARY, by="amy")

        assert put.call_count == 0
        assert not UserSecret.objects.exists()

    def test_an_empty_or_multi_line_value_is_refused_with_no_writer_call(self) -> None:
        with fake_writer() as put:
            for value in ("", "  \n", f"{CANARY}\nmore"):
                with pytest.raises(UserSecretError) as refused:
                    UserSecret.objects.plug(self.amy, "claude", "max", value, by="amy")
                assert CANARY not in str(refused.value)

        assert put.call_count == 0

    def test_an_inactive_operator_plugs_nothing(self) -> None:
        self.amy.active = False
        self.amy.save()
        with fake_writer() as put, pytest.raises(UserSecretError):
            UserSecret.objects.plug(self.amy, "claude", "max", CANARY, by="amy")

        assert put.call_count == 0

    def test_a_writer_refusal_writes_no_row(self) -> None:
        with (
            patch.object(SecretWriterClient, "put", side_effect=SecretWriterError("refused", status=400)),
            pytest.raises(SecretWriterError),
        ):
            UserSecret.objects.plug(self.amy, "claude", "max", CANARY, by="amy")

        assert not UserSecret.objects.exists()


class TestErrorReports(UserSecretTestCase):
    def test_a_failing_save_keeps_the_value_out_of_the_error_report(self) -> None:
        with fake_writer(), patch.object(UserSecretManager, "update_or_create", side_effect=DatabaseError("down")):
            try:
                UserSecret.objects.plug(self.amy, "claude", "max", CANARY, by="amy")
            except DatabaseError:
                report = ExceptionReporter(None, *sys.exc_info()).get_traceback_html()

        assert "plug" in report
        assert CANARY not in report


class TestRemove(UserSecretTestCase):
    def test_remove_marks_the_row_removed_and_overwrites_the_stored_token(self) -> None:
        with fake_writer() as put:
            row = UserSecret.objects.plug(self.amy, "claude", "max", CANARY, by="amy")
            row.remove()

        row.refresh_from_db()
        assert [call.args[3] for call in put.call_args_list] == [CANARY, REMOVED_VALUE]
        assert row.state == UserSecret.State.REMOVED
        assert row.removed_at is not None

    def test_a_removal_the_writer_cannot_overwrite_still_ends_removed(self) -> None:
        with fake_writer():
            row = UserSecret.objects.plug(self.amy, "claude", "max", CANARY, by="amy")
        with patch.object(SecretWriterClient, "put", side_effect=SecretWriterError("down", status=503)):
            row.remove()

        row.refresh_from_db()
        assert row.state == UserSecret.State.REMOVED


class TestRotate(UserSecretTestCase):
    def _connection(self) -> UserSecret:
        with fake_writer():
            return UserSecret.objects.plug(self.amy, "microsoft", "", "refresh-1", by="amy")

    def test_a_rotation_on_an_active_connection_updates_the_value_and_keeps_the_state(self) -> None:
        row = self._connection()
        before = (row.fingerprint, row.plugged_by)

        with fake_writer() as put:
            rotated = UserSecret.objects.rotate(self.amy, "microsoft", "refresh-2")

        row.refresh_from_db()
        assert rotated is not None
        assert put.call_args.args == ("microsoft", "Amy.Doe", None, "refresh-2")
        assert (row.state, row.removed_at, row.plugged_by) == (UserSecret.State.ACTIVE, None, "amy")
        assert row.fingerprint != before[0]
        assert row.fingerprint == fingerprint("refresh-2")

    def test_a_rotation_after_the_removal_creates_no_row_and_stores_nothing(self) -> None:
        row = self._connection()
        with fake_writer():
            row.remove()

        with fake_writer() as put:
            rotated = UserSecret.objects.rotate(self.amy, "microsoft", "refresh-2")

        assert rotated is None
        assert put.call_count == 0
        assert list(UserSecret.objects.values_list("pk", "state")) == [(row.pk, UserSecret.State.REMOVED)]

    def test_a_rotation_for_a_connection_that_never_existed_creates_none(self) -> None:
        with fake_writer() as put:
            assert UserSecret.objects.rotate(self.amy, "microsoft", "refresh-2") is None

        assert put.call_count == 0
        assert not UserSecret.objects.exists()

    def test_a_removal_that_lands_while_the_rotation_writes_ends_removed(self) -> None:
        row = self._connection()
        writes: list[str] = []

        def write(_kind: str, _handle: str, _label: str | None, value: str) -> PutResult:
            writes.append(value)
            if value == "refresh-2":
                UserSecret.objects.get(pk=row.pk).remove()
            return PutResult("ignored", "9")

        with patch.object(SecretWriterClient, "put", side_effect=write):
            UserSecret.objects.rotate(self.amy, "microsoft", "refresh-2")

        row.refresh_from_db()
        assert row.state == UserSecret.State.REMOVED
        assert row.removed_at is not None
        assert not UserSecret.objects.filter(state=UserSecret.State.ACTIVE).exists()
        assert writes == ["refresh-2", REMOVED_VALUE]


class TestConstraints(UserSecretTestCase):
    def test_the_database_refuses_a_row_whose_kind_and_label_do_not_fit(self) -> None:
        for kind, label in (("claude", ""), ("gitlab", "max"), ("slack", "work"), ("bitbucket", "")):
            with pytest.raises(IntegrityError), transaction.atomic():
                UserSecret.objects.create(
                    operator=self.amy, kind=kind, label=label, container_id=f"c-{kind}-{label}", fingerprint="x"
                )


def test_loading_the_models_leaves_the_writer_client_unloaded() -> None:
    script = (
        "import sys, django\n"
        "django.setup()\n"
        "import teatree.ops.models.user_secret\n"
        "sys.exit('teatree.secret_writer.client' in sys.modules)\n"
    )
    environment = {**os.environ, "DJANGO_SETTINGS_MODULE": "teatree.settings"}

    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=environment, check=False
    )

    assert (result.returncode, result.stderr) == (0, "")
