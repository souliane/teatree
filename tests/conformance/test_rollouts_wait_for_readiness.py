"""A rollout waits on every serving workload: the container a workload is named after declares a readiness probe."""

from pathlib import Path

import yaml

from teatree.deploy_layout import KUBERNETES_DIR

ROOT = Path(__file__).resolve().parents[2] / KUBERNETES_DIR
WORKLOADS = frozenset({"Deployment", "StatefulSet"})


def serving_containers(root: Path) -> dict[str, dict]:
    """Each workload's own container, by ``<file>:<workload>``; a component's sidecar patch names no such container."""
    return {
        f"{path.relative_to(root)}:{document['metadata']['name']}": container
        for path in sorted(root.rglob("*.yaml"))
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8"))
        if isinstance(document, dict) and document.get("kind") in WORKLOADS
        for container in document["spec"]["template"]["spec"]["containers"]
        if container["name"] == document["metadata"]["name"] and "image" in container
    }


def test_every_serving_workload_declares_a_readiness_probe() -> None:
    containers = serving_containers(ROOT)

    assert {name.rpartition(":")[2] for name in containers} >= {"admin", "worker", "mcp", "webhook-receiver"}
    assert [name for name, container in containers.items() if "readinessProbe" not in container] == []


def test_a_workload_without_a_probe_is_reported(tmp_path: Path) -> None:
    (tmp_path / "bare.yaml").write_text(
        "kind: Deployment\nmetadata:\n  name: bare\nspec:\n  template:\n    spec:\n"
        "      containers:\n        - name: bare\n          image: teatree\n"
    )

    assert "readinessProbe" not in serving_containers(tmp_path)["bare.yaml:bare"]
