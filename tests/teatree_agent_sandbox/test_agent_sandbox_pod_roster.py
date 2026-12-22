"""The pods that share the checkout volume with the worker, read from the cluster each time."""

import os
from pathlib import Path
from unittest.mock import create_autospec, patch

import pytest

from teatree.agent_sandbox import pod_roster
from teatree.agent_sandbox.kube_api import KubeApi, KubeApiError, text_at
from teatree.agent_sandbox.pod_roster import PeerRosterError, peer_pods, peers_among
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.runtime_host import KUBERNETES_HOST_VARIABLE

CLONES = Path("/home/factory/workspace")
WORKSPACES = Path("/home/factory/workspace/t3-workspaces")
ROOTS = (CLONES, WORKSPACES / "t3-teatree")
CLAIM = "factory-data"


def _mount(volume: str, path: str, sub_path: str = "", *, sub_path_expr: str = "") -> dict[str, str]:
    return {
        "name": volume,
        "mountPath": path,
        **({"subPath": sub_path} if sub_path else {}),
        **({"subPathExpr": sub_path_expr} if sub_path_expr else {}),
    }


type Pod = dict[str, dict[str, object]]


def _pod(
    name: str,
    mounts: list[dict[str, str]],
    *,
    init_mounts: list[dict[str, str]] | None = None,
    sidecar_mounts: list[dict[str, str]] | None = None,
    second_mounts: list[dict[str, str]] | None = None,
) -> Pod:
    volumes = [{"name": "data", "persistentVolumeClaim": {"claimName": CLAIM}}]
    containers = [
        {"name": "main", "volumeMounts": mounts},
        *([{"name": "second", "volumeMounts": second_mounts}] if second_mounts is not None else []),
    ]
    inits = [
        *([{"name": "init", "volumeMounts": init_mounts}] if init_mounts is not None else []),
        *(
            [{"name": "sidecar", "restartPolicy": "Always", "volumeMounts": sidecar_mounts}]
            if sidecar_mounts is not None
            else []
        ),
    ]
    spec = {"volumes": volumes, "containers": containers, "initContainers": inits}
    return {"metadata": {"name": name}, "status": {"phase": "Running"}, "spec": spec}


def _in_phase(pod: Pod, phase: str) -> Pod:
    return {**pod, "status": {"phase": phase}}


def _sharing_process_namespace(pod: Pod) -> Pod:
    return {**pod, "spec": {**pod["spec"], "shareProcessNamespace": True}}


def _checkouts() -> list[dict[str, str]]:
    return [_mount("data", str(CLONES), "clones"), _mount("data", str(WORKSPACES), "workspaces")]


def _home() -> dict[str, str]:
    return _mount("data", "/home/factory", "home")


def _prepare_data() -> list[dict[str, str]]:
    return [_mount("data", "/data")]


def _cluster(*pods: Pod) -> KubeApi:
    api = create_autospec(KubeApi, instance=True)

    def call(method: str, path: str, **_: object) -> object:
        assert method == "GET"
        if path.endswith("/pods"):
            return {"items": list(pods)}
        name = path.rsplit("/", 1)[1]
        return next(pod for pod in pods if text_at(pod, "metadata", "name") == name)

    api.call.side_effect = call
    return api


def _factory() -> list[Pod]:
    runner_folder = _mount("data", "/run/factory-agent-runner", sub_path_expr="run-sockets/$(FACTORY_AGENT_RUN_NAME)")
    return [
        _pod("worker-0", [_home(), *_checkouts(), _mount("data", "/home/factory/.local/share/teatree", "data")]),
        _pod("admin-1", [_home(), *_checkouts()], init_mounts=_prepare_data()),
        _pod("slack-listener-1", [_home(), *_checkouts()], init_mounts=_prepare_data()),
        _pod("agent-run-8-x", [*_checkouts(), _mount("data", "/home/factory/.cache", "agent-cache"), runner_folder]),
        _in_phase(_pod("agent-run-3-done", _checkouts()), "Succeeded"),
        _pod(
            "forge-writer-1", [_mount("data", "/run/factory-forge-writer", "forge-writer")], init_mounts=_prepare_data()
        ),
        _pod("mcp-1", [_mount("data", "/home/factory/.local/share/teatree", "data")]),
        _pod("no-volume-1", []),
    ]


def test_the_peers_are_the_unfinished_pods_that_mount_the_checkouts_where_the_worker_does() -> None:
    assert peers_among(_cluster(*_factory()), "worker-0", ROOTS) == ("admin-1", "agent-run-8-x", "slack-listener-1")


@pytest.mark.parametrize("init_mounts", [_checkouts(), _prepare_data()], ids=["at-the-checkout-paths", "whole-claim"])
def test_a_pod_whose_init_container_alone_mounts_the_checkouts_is_a_peer_wherever_it_mounts_them(
    init_mounts: list[dict[str, str]],
) -> None:
    cluster = _cluster(*_factory(), _in_phase(_pod("booting-1", [], init_mounts=init_mounts), "Pending"))

    assert "booting-1" in peers_among(cluster, "worker-0", ROOTS)


@pytest.mark.parametrize(
    ("peer_mounts", "cause"),
    [
        ([_mount("data", "/workspace", "clones")], "mounts factory-data/clones at /workspace"),
        ([_mount("data", "/vol")], "mounts factory-data/ at /vol"),
        ([_mount("data", "/work", "clones/ticket-1")], "mounts factory-data/clones/ticket-1 at /work"),
        ([_mount("data", "/work", sub_path_expr="clones/$(TICKET)")], "mounts factory-data/clones at /work"),
        ([_mount("data", "/work", sub_path_expr="$(TICKET)")], "mounts factory-data/ at /work"),
        (
            [_mount("data", str(WORKSPACES), sub_path_expr="workspaces/$(POD_NAME)")],
            f"mounts factory-data/workspaces at {WORKSPACES} through a subPathExpr",
        ),
    ],
)
def test_a_peer_whose_files_cannot_be_compared_with_the_workers_refuses_the_roster(
    peer_mounts: list[dict[str, str]], cause: str
) -> None:
    cluster = _cluster(*_factory(), _pod("odd-1", peer_mounts))

    with pytest.raises(PeerRosterError, match=f"pod odd-1 {cause}"):
        peers_among(cluster, "worker-0", ROOTS)


def test_a_worker_whose_own_checkout_mount_is_a_subpath_expression_cannot_name_a_peer_with_the_same_one() -> None:
    per_pod = _mount("data", str(WORKSPACES), sub_path_expr="workspaces/$(POD_NAME)")
    cluster = _cluster(_pod("worker-0", [per_pod]), _pod("odd-1", [per_pod]))

    with pytest.raises(PeerRosterError, match=r"pod odd-1 mounts .* through a subPathExpr, and pod worker-0 mounts"):
        peers_among(cluster, "worker-0", ROOTS)


def test_a_running_pod_whose_only_checkout_mount_is_a_native_sidecar_is_a_peer() -> None:
    cluster = _cluster(*_factory(), _pod("sidecar-1", [], sidecar_mounts=_checkouts()))

    assert "sidecar-1" in peers_among(cluster, "worker-0", ROOTS)


def test_a_sidecar_that_mounts_none_of_the_checkouts_leaves_the_pod_one_namespace_to_read() -> None:
    cache = [_mount("data", "/home/factory/.cache", "agent-cache")]
    cluster = _cluster(*_factory(), _pod("logging-1", _checkouts(), sidecar_mounts=cache))

    assert "logging-1" in peers_among(cluster, "worker-0", ROOTS)


@pytest.mark.parametrize("second", ["second_mounts", "sidecar_mounts"], ids=["main-container", "native-sidecar"])
def test_a_peer_with_two_containers_over_the_checkouts_and_no_shared_namespace_refuses_the_roster(second: str) -> None:
    cluster = _cluster(*_factory(), _pod("split-1", _checkouts(), **{second: _checkouts()}))

    with pytest.raises(
        PeerRosterError, match=r"pod split-1 runs containers main, \w+ over the checkouts without shareProcessNamespace"
    ):
        peers_among(cluster, "worker-0", ROOTS)


def test_a_peer_whose_containers_share_one_process_namespace_is_one_peer() -> None:
    shared = _sharing_process_namespace(_pod("shared-1", _checkouts(), second_mounts=_checkouts()))

    assert "shared-1" in peers_among(_cluster(*_factory(), shared), "worker-0", ROOTS)


def test_a_worker_with_two_containers_over_the_checkouts_cannot_name_its_peers() -> None:
    worker = _pod("worker-0", [_home(), *_checkouts()], second_mounts=_checkouts())

    with pytest.raises(PeerRosterError, match="pod worker-0 runs containers main, second"):
        peers_among(_cluster(worker, *_factory()[1:]), "worker-0", ROOTS)


def test_a_worker_that_mounts_no_checkout_volume_cannot_name_its_peers() -> None:
    cluster = _cluster(_pod("worker-0", [_mount("data", "/home/factory/.cache", "agent-cache")]), *_factory()[1:])

    with pytest.raises(PeerRosterError, match="pod worker-0 mounts no persistent volume"):
        peers_among(cluster, "worker-0", ROOTS)


def test_a_cluster_that_does_not_answer_raises_instead_of_naming_no_peers() -> None:
    api = create_autospec(KubeApi, instance=True)
    api.call.side_effect = KubeApiError("the Kubernetes API answered 403 to GET /pods")

    with pytest.raises(KubeApiError, match="answered 403"):
        peers_among(api, "worker-0", ROOTS)


def test_outside_a_cluster_the_hook_says_this_is_not_a_pod() -> None:
    with patch.dict(os.environ):
        os.environ.pop(KUBERNETES_HOST_VARIABLE, None)

        assert peer_pods() is None


def test_inside_a_cluster_the_registered_overlay_names_this_pods_peers_through_the_service_account() -> None:
    cluster = _cluster(*_factory())

    with (
        patch.dict(os.environ, {KUBERNETES_HOST_VARIABLE: "10.0.0.1"}),
        patch.object(pod_roster.KubeApi, "in_cluster", return_value=cluster),
        patch.object(pod_roster, "own_pod_name", return_value="worker-0"),
        patch.object(pod_roster, "clone_root", return_value=CLONES),
        patch.object(pod_roster, "worktree_root", return_value=WORKSPACES / "t3-teatree"),
    ):
        assert get_all_overlays()["t3-teatree"].process_table_peers() == (
            "admin-1",
            "agent-run-8-x",
            "slack-listener-1",
        )


def test_a_run_that_mounts_one_tickets_folder_at_its_own_place_is_a_peer() -> None:
    ticket = _mount("data", str(WORKSPACES / "shop" / "12-cart"), "home/workspace/t3-workspaces/shop/12-cart")
    moved = _mount("data", "/elsewhere/12-cart", "home/workspace/t3-workspaces/shop/12-cart")
    worker = _pod("worker-0", [_home()])

    assert peers_among(_cluster(worker, _pod("agent-run-1", [ticket])), "worker-0", (CLONES, WORKSPACES)) == (
        "agent-run-1",
    )
    with pytest.raises(PeerRosterError, match="cannot be compared"):
        peers_among(_cluster(worker, _pod("agent-run-1", [moved])), "worker-0", (CLONES, WORKSPACES))
