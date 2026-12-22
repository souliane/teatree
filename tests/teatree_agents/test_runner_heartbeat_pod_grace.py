"""A worker pod's stop grace outlasts the checkpoint its agents wait for, and the docs state that grace."""

import re
from pathlib import Path

import yaml

from teatree.agents.runner_heartbeat import CHECKPOINT_GRACE_SECONDS, HEARTBEAT_INTERVAL_SECONDS
from teatree.backends.slack import listener_state
from teatree.core.management.commands.worker import STANDBY_ENV
from teatree.deploy_layout import KUBERNETES_DIR

ROOT = Path(__file__).resolve().parents[2]
GENERATIONS = (ROOT / "docs" / "blueprint" / "worker-generations.md").read_text(encoding="utf-8")
KUBERNETES_DEFAULT_GRACE_SECONDS = 30
OVERLAP = {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 1}}
HAND_OVER = {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}}


def _deployment(relative: str) -> dict:
    documents = yaml.safe_load_all((ROOT / KUBERNETES_DIR / relative).read_text(encoding="utf-8"))
    (deployment,) = [document for document in documents if document.get("kind") == "Deployment"]
    return deployment


def test_the_grace_a_pod_needs_outlasts_the_checkpoint_it_waits_for() -> None:
    assert 0 < HEARTBEAT_INTERVAL_SECONDS < CHECKPOINT_GRACE_SECONDS


def test_kubernetes_lets_the_worker_finish_its_checkpoint() -> None:
    manifest = ROOT / KUBERNETES_DIR / "base" / "worker.yaml"
    worker = yaml.safe_load(manifest.read_text(encoding="utf-8"))

    assert worker["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == (
        CHECKPOINT_GRACE_SECONDS + HEARTBEAT_INTERVAL_SECONDS
    )


def test_the_generations_appendix_states_the_same_grace() -> None:
    links = re.findall(r"\[worker pod's termination grace\]\(([^)]+)\)", GENERATIONS)

    assert links == [f"https://github.com/souliane/teatree/blob/main/{KUBERNETES_DIR}/base/worker.yaml"]


def test_the_predecessor_worker_pod_serves_until_its_successor_stands_by() -> None:
    worker = _deployment("base/worker.yaml")["spec"]
    pod = worker["template"]["spec"]
    container = pod["containers"][0]
    standby = float(next(entry["value"] for entry in container["env"] if entry["name"] == STANDBY_ENV))
    liveness = container["livenessProbe"]

    assert worker["strategy"] == HAND_OVER
    assert pod["terminationGracePeriodSeconds"] < standby
    assert standby < liveness["initialDelaySeconds"] + liveness["periodSeconds"] * liveness["failureThreshold"]


def test_a_successor_listener_pod_waits_out_its_predecessors_stop() -> None:
    listener = _deployment("components/slack/slack-listener.yaml")["spec"]
    grace = listener["template"]["spec"].get("terminationGracePeriodSeconds", KUBERNETES_DEFAULT_GRACE_SECONDS)

    assert listener["strategy"] == OVERLAP
    assert grace < listener_state.LISTENER_STANDBY_SECONDS
