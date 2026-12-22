"""Every run is handed the same logins at its start, whatever its phase."""

import pytest

from teatree.agent_sandbox import e2e_login
from teatree.agent_sandbox.run_grants import run_grants_for
from teatree.core.modelkit.phases import CANONICAL_PHASES
from teatree.forge_writer.fingerprint import fingerprint
from teatree.ops.models import E2eLoginRefusal
from tests._session_guard_fixtures import guarded_task

_LOGIN = "shared-login-canary"


def _missing() -> str:
    msg = f"secret {e2e_login.E2E_LOGIN_ENTRY} not found"
    raise RuntimeError(msg)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(e2e_login, "shared_login", lambda: _LOGIN)


def _task(phase: str):
    task = guarded_task()
    task.phase = phase
    return task


@pytest.mark.django_db
class TestTheGrantsOfARun:
    @pytest.mark.usefixtures("stored")
    def test_every_phase_receives_the_same_grants(self) -> None:
        granted = {phase: run_grants_for(_task(phase)) for phase in sorted(CANONICAL_PHASES)}

        assert {grants.login for grants in granted.values()} == {_LOGIN}

    @pytest.mark.usefixtures("stored")
    def test_a_run_with_nothing_stored_starts_with_what_could_be_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(e2e_login, "shared_login", _missing)

        granted = run_grants_for(_task("coding"))

        assert granted.login == ""

    @pytest.mark.usefixtures("stored")
    def test_the_run_that_signs_in_to_an_app_does_not_start_without_its_sign_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(e2e_login, "shared_login", _missing)

        with pytest.raises(e2e_login.E2eLoginMissingError, match=e2e_login.E2E_LOGIN_ENTRY):
            run_grants_for(_task("e2e"), "a-tenant an-app")

    @pytest.mark.usefixtures("stored")
    def test_a_login_a_test_site_refused_is_left_out_and_named_by_its_entry(self) -> None:
        E2eLoginRefusal.objects.refuse(
            entry=e2e_login.E2E_LOGIN_ENTRY,
            customer="a-tenant",
            account="a-user",
            value_fingerprint=fingerprint(_LOGIN),
            ticket_pk=1,
        )

        granted = run_grants_for(_task("coding"))

        assert granted.login == ""
        assert set(granted.left_out) == {e2e_login.E2E_LOGIN_ENTRY}
        assert _LOGIN not in repr(granted)
