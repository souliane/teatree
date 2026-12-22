"""The control database's server in the kit, read with PyYAML: no kustomize binary and no cluster.

It runs the pinned image as its own account, only the roles that read its URL reach it, and that URL names it.
"""

import re
from pathlib import Path

import yaml

from teatree.deploy_layout import (
    CONTROL_STATE_CLAIM,
    DATABASE_GID,
    DATABASE_IMAGE,
    DATABASE_UID,
    KUBERNETES_DIR,
    POSTGRES_COMPONENT_DIR,
    SINGLE_NODE_DIR,
)
from teatree.deploy_roles import ROLE_SETTING
from teatree.paths import DEFAULT_CONTROL_DB_DIR
from teatree.secret_store.secret_registry import CONTROL_DB_URL

REPO = Path(__file__).resolve().parents[2]
COMPONENT = REPO / POSTGRES_COMPONENT_DIR
COMPONENT_LABEL = "app.kubernetes.io/component"
CLIENT_POLICIES = ("postgres", "control-database-clients")
_URL = re.compile(r"postgresql://(?P<user>\w+):.*@(?P<host>[\w-]+):(?P<port>\d+)/(?P<database>\w+)")

type Doc = dict


def _documents(path: Path) -> list[Doc]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def _object(kind: str, name: str) -> Doc:
    (found,) = [
        doc
        for path in sorted(COMPONENT.glob("*.yaml"))
        for doc in _documents(path)
        if doc["kind"] == kind and doc["metadata"]["name"] == name
    ]
    return found


def _server() -> Doc:
    return _object("StatefulSet", "postgres")["spec"]["template"]["spec"]


def _container() -> Doc:
    (container,) = _server()["containers"]
    return container


def _env() -> dict[str, str]:
    return {entry["name"]: entry["value"] for entry in _container()["env"]}


def _roles_by_component() -> dict[str, set[str]]:
    """Each Deployment's or Job's component label and the roles its containers run, the components' patches included."""
    labels: dict[str, str] = {}
    roles: dict[str, set[str]] = {}
    for path in sorted((REPO / KUBERNETES_DIR).rglob("*.yaml")):
        for doc in _documents(path):
            if doc.get("kind") not in {"Deployment", "Job"}:
                continue
            name, spec = doc["metadata"]["name"], doc["spec"]["template"]["spec"]
            if component := doc["metadata"].get("labels", {}).get(COMPONENT_LABEL):
                labels[name] = component
            roles.setdefault(name, set()).update(
                entry["value"]
                for container in [*spec.get("initContainers", []), *spec.get("containers", [])]
                for entry in container.get("env", [])
                if entry["name"] == ROLE_SETTING
            )
    return {labels[name]: found for name, found in roles.items()}


def _client_components(selector: Doc) -> set[str]:
    (values,) = [rule["values"] for rule in selector["matchExpressions"] if rule["key"] == COMPONENT_LABEL]
    return set(values)


def test_the_server_runs_the_pinned_image_as_its_own_account_on_a_read_only_root() -> None:
    server, container = _server(), _container()
    context = server["securityContext"]

    assert container["image"] == DATABASE_IMAGE
    assert (context["runAsNonRoot"], context["runAsUser"], context["runAsGroup"], context["fsGroup"]) == (
        True,
        DATABASE_UID,
        DATABASE_GID,
        DATABASE_GID,
    )
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert server["automountServiceAccountToken"] is False
    assert container["resources"]["limits"]["memory"]


def test_the_password_is_read_from_a_file_and_initdb_gets_a_folder_of_its_own() -> None:
    mounts = {mount["name"]: mount["mountPath"] for mount in _container()["volumeMounts"]}
    volumes = {volume["name"]: volume for volume in _server()["volumes"]}
    (password_source,) = volumes["password"]["projected"]["sources"]

    assert "POSTGRES_PASSWORD" not in _env()
    assert _env()["POSTGRES_PASSWORD_FILE"].startswith(f"{mounts['password']}/")
    assert _env()["PGDATA"].startswith(f"{mounts['data']}/")
    assert password_source["secret"].get("optional", False) is False


def test_the_server_keeps_its_data_on_a_claim_of_its_own() -> None:
    volumes = {volume["name"]: volume for volume in _server()["volumes"]}
    claim = volumes["data"]["persistentVolumeClaim"]["claimName"]

    assert _object("PersistentVolumeClaim", claim)
    assert claim != CONTROL_STATE_CLAIM


def test_only_the_roles_that_read_the_url_reach_the_database_and_reach_it_only() -> None:
    readers = {str(role) for role in CONTROL_DB_URL.readers}
    clients = {component for component, roles in _roles_by_component().items() if roles & readers}
    server, way_out = (_object("NetworkPolicy", name)["spec"] for name in CLIENT_POLICIES)
    (ingress,) = server["ingress"]
    (from_clients,) = ingress["from"]
    (egress,) = way_out["egress"]

    assert {"admin", "worker", "webhook-receiver"} <= clients
    assert not clients & {"agent-run", "egress-proxy"}
    assert _client_components(from_clients["podSelector"]) == clients
    assert _client_components(way_out["podSelector"]) == clients
    assert ingress["ports"] == egress["ports"] == [{"protocol": "TCP", "port": 5432}]
    assert "egress" not in server
    assert egress["to"] == [{"podSelector": {"matchLabels": _object("Service", "postgres")["spec"]["selector"]}}]


def test_the_url_the_secrets_script_writes_names_this_server_user_and_database() -> None:
    script = (COMPONENT / "database-credentials.sh").read_text(encoding="utf-8")
    written = _URL.search(script.replace("' && cat \"$password\" && printf '", ""))
    service = _object("Service", "postgres")

    assert written
    assert written["host"] == service["metadata"]["name"]
    assert int(written["port"]) == service["spec"]["ports"][0]["port"]
    assert (written["user"], written["database"]) == (_env()["POSTGRES_USER"], _env()["POSTGRES_DB"])


def test_single_node_runs_the_database_server() -> None:
    (kustomization,) = _documents(REPO / SINGLE_NODE_DIR / "kustomization.yaml")

    assert f"../components/{COMPONENT.name}" in kustomization["components"]


def test_every_pod_mounts_the_control_state_under_the_claim_name_init_s_fence_reads() -> None:
    mounted: set[str] = set()
    for path in sorted((REPO / KUBERNETES_DIR).rglob("*.yaml")):
        for doc in _documents(path):
            if doc.get("kind") not in {"Deployment", "Job"}:
                continue
            spec = doc["spec"]["template"]["spec"]
            claims = {
                volume["name"]: volume["persistentVolumeClaim"]["claimName"]
                for volume in spec.get("volumes", [])
                if "persistentVolumeClaim" in volume
            }
            mounted |= {
                claims[mount["name"]]
                for container in [*spec.get("initContainers", []), *spec.get("containers", [])]
                for mount in container.get("volumeMounts", [])
                if mount["mountPath"] == str(DEFAULT_CONTROL_DB_DIR) and mount["name"] in claims
            }

    assert mounted == {CONTROL_STATE_CLAIM}


def test_a_slow_readiness_check_never_reaches_the_server_as_the_death_of_its_own_child() -> None:
    assert _server()["shareProcessNamespace"] is True
    assert _container()["readinessProbe"]["timeoutSeconds"] >= 5
