"""The Definition-of-Done gate accepts a green QA or DEV run as well as a local one, and nothing else.

A configuration fix lives in the tenant's deployed environment, so the run that proves it is a QA or DEV run.
The controls are the runs that must stay refused: a red run on a deployed env and a `stack` run.
"""

import pytest

from teatree.core.gates.dod_gate import DodLocalE2EError, check_local_e2e_dod
from teatree.core.intake.e2e_workitem import record_run
from teatree.core.models import Ticket

FRONTEND = "example-client"
SHAS = {FRONTEND: "a" * 40}

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("e2e_scene")]


def _ui_ticket(*, result: str, env: str) -> Ticket:
    ticket = Ticket.objects.create(overlay="t3-teatree", repos=[FRONTEND], issue_url="https://example.invalid/i/1")
    record_run(ticket, result=result, per_repo_shas=SHAS, env=env)
    return ticket


class TestDodGateDeployedTargets:
    @pytest.mark.parametrize("env", ["qa", "dev"])
    def test_a_green_run_on_a_deployed_env_lets_a_ui_ticket_ship(self, env: str) -> None:
        check_local_e2e_dod(_ui_ticket(result="green", env=env))

    @pytest.mark.parametrize(
        ("result", "env"),
        [("red", "qa"), ("red", "dev"), ("green", "stack")],
        ids=["red-qa", "red-dev", "stack"],
    )
    def test_a_run_that_is_red_or_on_another_env_still_refuses_the_ship(self, result: str, env: str) -> None:
        with pytest.raises(DodLocalE2EError):
            check_local_e2e_dod(_ui_ticket(result=result, env=env))

    def test_the_refusal_names_the_envs_that_would_satisfy_it(self) -> None:
        with pytest.raises(DodLocalE2EError, match="dev, local, qa"):
            check_local_e2e_dod(_ui_ticket(result="red", env="qa"))
