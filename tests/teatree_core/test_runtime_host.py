"""The factory's worker and its loops start only inside a Kubernetes pod."""

import pytest
from django.core.management import call_command

from teatree.core.runtime_host import KUBERNETES_HOST_VARIABLE, KUBERNETES_ONLY_REFUSAL, require_kubernetes


@pytest.fixture
def outside_a_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(KUBERNETES_HOST_VARIABLE, raising=False)


def test_a_pod_passes_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KUBERNETES_HOST_VARIABLE, "10.0.0.1")

    require_kubernetes()


@pytest.mark.parametrize("value", [None, ""])
def test_a_missing_or_empty_variable_is_refused(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv(KUBERNETES_HOST_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(KUBERNETES_HOST_VARIABLE, value)

    with pytest.raises(SystemExit) as refused:
        require_kubernetes()

    assert refused.value.code == KUBERNETES_ONLY_REFUSAL


@pytest.mark.usefixtures("outside_a_pod")
@pytest.mark.parametrize(
    ("command", "options"),
    [
        (["worker"], {}),
        (["loops_tick"], {"loop": "inbox"}),
        (["loop_drain_queue"], {}),
        (["loop_slack_answer"], {}),
        (["loop_self_improve"], {}),
        (["dream", "run"], {}),
        (["dream", "tick"], {}),
        (["directive", "tick"], {}),
        (["tasks", "work-next"], {}),
    ],
)
def test_the_worker_and_every_loop_cycle_refuse_outside_a_pod(command: list[str], options: dict[str, str]) -> None:
    with pytest.raises(SystemExit) as refused:
        call_command(*command, **options)

    assert refused.value.code == KUBERNETES_ONLY_REFUSAL
