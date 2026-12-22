"""``t3 slack listen`` hands the receiver the live record-then-wake callback and the catch-up hook."""

from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from teatree.cli.slack import listen
from teatree.core.factory.dropped_admin_line import record_dropped_admin_line
from teatree.loops.slack_inbound import admits_slack_input, catch_up_on_connect, record_and_wake_slack_answer
from teatree.utils.singleton import read_holder


@pytest.fixture
def in_a_kubernetes_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")


@pytest.mark.usefixtures("in_a_kubernetes_pod")
def test_listen_passes_the_catch_up_hook_to_the_receiver() -> None:
    with (
        patch.object(listen, "_resolve_overlays", return_value=[("demo", "xapp", "xoxb")]),
        patch.object(listen, "run_listener") as run_listener,
    ):
        result = CliRunner().invoke(listen.slack_app, ["listen"])

    assert result.exit_code == 0, result.output
    kwargs = run_listener.call_args.kwargs
    assert (kwargs["callbacks"].on_event, kwargs["on_connect"]) == (record_and_wake_slack_answer, catch_up_on_connect)
    assert kwargs["callbacks"].on_dropped is record_dropped_admin_line
    assert kwargs["callbacks"].admits is admits_slack_input
    holder = read_holder(listen.listener_lock_path())
    assert holder is not None
    assert holder.acquisition_id
    assert kwargs["acquisition_id"] == holder.acquisition_id


def test_listen_refuses_outside_a_kubernetes_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with patch.object(listen, "run_listener") as run_listener:
        result = CliRunner().invoke(listen.slack_app, ["listen"])

    assert result.exit_code != 0
    assert "only on Kubernetes" in result.output
    run_listener.assert_not_called()
