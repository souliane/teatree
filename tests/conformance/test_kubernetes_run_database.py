"""The run pod's own database server, and the run pods' way to databases, read with PyYAML: no kustomize, no cluster.

The optional component gives each run pod a PostgreSQL server on its loopback, with a password of its own drawing; no
run pod, nor its only hop, ever reaches the control database, with or without the component.
"""

from pathlib import Path

import pytest
import yaml

from teatree.deploy_layout import (
    DATABASE_GID,
    DATABASE_IMAGE,
    DATABASE_MAJOR,
    DATABASE_UID,
    KUBERNETES_DIR,
    POSTGRES_COMPONENT_DIR,
    RUN_DATABASE_COMPONENT_DIR,
    RUN_DATABASE_CONTAINER,
)
from teatree.secret_store.secret_registry import CONTROL_DB_URL
from teatree.utils import run_database

REPO = Path(__file__).resolve().parents[2]
ROOT = REPO / KUBERNETES_DIR
COMPONENT = REPO / RUN_DATABASE_COMPONENT_DIR
RUN_TEMPLATE = ROOT / "base" / "podtemplate-agent-run.yaml"
CONTROL_DATABASE_PORT = 5432

type Doc = dict


def _documents(path: Path) -> list[Doc]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def _every(kind: str) -> list[Doc]:
    return [doc for path in sorted(ROOT.rglob("*.yaml")) for doc in _documents(path) if doc.get("kind") == kind]


def _patch() -> Doc:
    (patch,) = _documents(COMPONENT / "podtemplate-agent-run.yaml")
    return patch["template"]["spec"]


def _server() -> Doc:
    (server,) = _patch()["initContainers"]
    return server


def _run_container() -> Doc:
    (container,) = _patch()["containers"]
    return container


def _env(container: Doc) -> dict[str, str]:
    return {entry["name"]: entry["value"] for entry in container["env"]}


def _literals() -> dict[str, str]:
    (generator,) = yaml.safe_load((COMPONENT / "kustomization.yaml").read_text(encoding="utf-8"))["configMapGenerator"]
    return dict(literal.split("=", 1) for literal in generator["literals"])


def _labels_of(name: str) -> dict[str, str]:
    """The pod labels of the run template, the egress proxy and the control database's server."""
    if name == "agent-run":
        (template,) = _documents(RUN_TEMPLATE)
        return template["template"]["metadata"]["labels"]
    (holder,) = [doc for doc in [*_every("Deployment"), *_every("StatefulSet")] if doc["metadata"]["name"] == name]
    return holder["spec"]["template"]["metadata"]["labels"]


def _selects(selector: Doc, labels: dict[str, str]) -> bool:
    """Whether a label selector matches *labels*; an empty selector matches every pod."""
    for rule in selector.get("matchExpressions", []):
        value, values = labels.get(rule["key"]), rule.get("values", [])
        if not {
            "In": value in values,
            "NotIn": value not in values,
            "Exists": value is not None,
            "DoesNotExist": value is None,
        }[rule["operator"]]:
            return False
    return all(labels.get(key) == value for key, value in selector.get("matchLabels", {}).items())


def _peers_reach(peers: list[Doc], labels: dict[str, str]) -> bool:
    """Whether a rule's peers include a pod with *labels*: no peer list, or an address block, reaches every pod."""
    return not peers or any("ipBlock" in peer or _selects(peer.get("podSelector", {}), labels) for peer in peers)


def _ports_open(ports: list[Doc], port: int) -> bool:
    return not ports or any(entry.get("port") in {port, None} for entry in ports)


def test_the_server_runs_the_control_database_s_image_as_its_own_account_and_keeps_running_beside_the_run() -> None:
    server = _server()

    assert server["name"] == RUN_DATABASE_CONTAINER
    assert server["image"] == DATABASE_IMAGE
    assert server["restartPolicy"] == "Always"
    assert server["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": DATABASE_UID,
        "runAsGroup": DATABASE_GID,
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert server["resources"]["limits"]["memory"]
    assert "--host=127.0.0.1" in server["startupProbe"]["exec"]["command"]


def test_the_server_answers_on_its_pod_s_loopback_only_and_opens_no_port() -> None:
    (script,) = _server()["args"]

    assert "listen_addresses=127.0.0.1 " in script
    assert script.count("listen_addresses") == 1
    assert "ports" not in _server()
    assert "ports" not in _run_container()


def test_its_data_and_password_live_in_the_pod_and_the_run_reads_the_password_read_only() -> None:
    volumes = {volume["name"]: volume for volume in _patch()["volumes"]}
    server_mounts = {mount["mountPath"]: mount["name"] for mount in _server()["volumeMounts"]}
    (run_mount,) = _run_container()["volumeMounts"]
    password_folder = str(run_database.PASSWORD_FILE.parent)

    assert all(set(volume) == {"name", "emptyDir"} and volume["emptyDir"]["sizeLimit"] for volume in volumes.values())
    assert volumes[server_mounts[password_folder]]["emptyDir"]["medium"] == "Memory"
    assert (run_mount["mountPath"], run_mount["name"], run_mount["readOnly"]) == (
        password_folder,
        server_mounts[password_folder],
        True,
    )
    assert _env(_server())["POSTGRES_PASSWORD_FILE"] == str(run_database.PASSWORD_FILE)
    assert "POSTGRES_PASSWORD" not in _env(_server())
    assert _env(_server())["PGDATA"].startswith(f"{next(p for p, n in server_mounts.items() if 'data' in n)}/")


def test_the_run_and_the_roles_read_the_server_s_major_and_its_login_from_the_code_s_names() -> None:
    assert _env(_run_container()) == {run_database.SETTING: str(DATABASE_MAJOR)}
    assert _literals() == {run_database.SETTING: str(DATABASE_MAJOR)}
    assert _env(_server())["POSTGRES_USER"] == run_database.USER
    assert f"--username={run_database.USER}" in _server()["startupProbe"]["exec"]["command"]


def test_no_run_pod_admits_anything_in() -> None:
    labels = _labels_of("agent-run")
    isolating = [
        policy["spec"]
        for policy in _every("NetworkPolicy")
        if _selects(policy["spec"]["podSelector"], labels) and "Ingress" in policy["spec"]["policyTypes"]
    ]

    assert isolating
    assert [rule for policy in isolating for rule in policy.get("ingress", [])] == []


@pytest.mark.parametrize("pod", ["agent-run", "egress-proxy"])
def test_a_run_pod_and_its_only_hop_never_reach_the_control_database(pod: str) -> None:
    source, server = _labels_of(pod), _labels_of("postgres")
    reaching_out = [
        rule
        for policy in _every("NetworkPolicy")
        if _selects(policy["spec"]["podSelector"], source)
        for rule in policy["spec"].get("egress", [])
        if _peers_reach(rule.get("to", []), server) and _ports_open(rule.get("ports", []), CONTROL_DATABASE_PORT)
    ]
    let_in = [
        rule
        for policy in _every("NetworkPolicy")
        if _selects(policy["spec"]["podSelector"], server)
        for rule in policy["spec"].get("ingress", [])
        if _peers_reach(rule.get("from", []), source)
    ]

    assert any(_selects(policy["spec"]["podSelector"], source) for policy in _every("NetworkPolicy"))
    assert reaching_out == []
    assert let_in == []


def test_the_run_template_names_no_control_database_login() -> None:
    texts = [path.read_text(encoding="utf-8") for path in [RUN_TEMPLATE, *COMPONENT.glob("*.yaml")]]
    control_server = _documents(REPO / POSTGRES_COMPONENT_DIR / "postgres.yaml")[-1]["spec"]["template"]["spec"]

    names = (CONTROL_DB_URL.label, CONTROL_DB_URL.ids.cluster, "factory-postgres")

    assert not any(name in text for name in names for text in texts)
    assert _env(control_server["containers"][0])["POSTGRES_USER"] != run_database.USER
