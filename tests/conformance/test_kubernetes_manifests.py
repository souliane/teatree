"""The Kubernetes manifests agree with the code they deploy: read with PyYAML, no kustomize binary and no cluster."""

import ast
import copy
import functools
import inspect
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import cast

import pytest
import yaml

from teatree.agent_sandbox import (
    job_placement,
    kube_api,
    own_places,
    placement,
    pod_roster,
    run_directories,
    runner,
    self_check,
)
from teatree.agent_sandbox.real_t3 import DEFAULT_REAL_T3
from teatree.core.modelkit.session_ids import SERVER_SESSION_ID_RE
from teatree.deploy_layout import (
    API_SERVER_ADDRESS_PATH,
    API_SERVER_LABEL,
    API_SERVER_LABEL_VALUE,
    API_SERVER_PLACEHOLDER,
    API_SERVER_PORT,
    BASE_DOCKERFILE,
    DEPLOY_DIR,
    ENTRYPOINT,
    GUARDED_PATH,
    IMAGE_GID,
    IMAGE_HOME,
    IMAGE_SRC_DIR,
    IMAGE_UID,
    KUBERNETES_DIR,
    KUBERNETES_IMAGE,
    LAUNCHER_DIRECTORY,
    RUN_DATABASE_CONTAINER,
    RUN_PATH,
    WORKSPACE_MOUNT,
)
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.deployment_mode import MODE_SETTING
from teatree.forge_writer.guard import DEFAULT_STATE_DIR
from teatree.loops.dream.transcript_files import RUN_SESSIONS_DIR
from teatree.secret_store.factory_secrets import MOUNT_DIR_SETTING
from teatree.secret_store.secret_mounts import (
    FACTORY_SECRETS,
    SET_UP_SECRETS,
    WRITTEN_SECRETS,
    RoleMounts,
    personal_secrets,
)
from teatree.secret_store.user_secret_ids import CONSENT_KIND
from teatree.secret_writer import kubernetes_store
from teatree.utils.git_containment.keying import DEFAULT_CWD_ROOT
from teatree.utils.mounted_secrets import DEFAULT_MOUNT_DIR
from teatree.utils.receiver_address import GITHUB_HOOK_PATH, RECEIVER_URL_SETTING
from tests.conformance._src_tree import python_files

REPO = Path(__file__).resolve().parents[2]
ROOT = REPO / KUBERNETES_DIR
SRC = REPO / "src" / "teatree"
PROXY = "http://egress-proxy:3128"
RECEIVER = "webhook-receiver"
HTTP_VERBS = {"POST": "create", "DELETE": "delete", "PATCH": "patch"}
EVERY_ADDRESS = "0.0.0.0/0"
WRITE_KUSTOMIZATION = REPO / "scripts" / "ci" / "write-kustomization.sh"
POD_HOLDERS = frozenset({"Deployment", "PodTemplate"})
CONFIGURATION = "factory-config"
SELF_CHECK_SEAM = "FACTORY_SELF_CHECK_"

type Doc = dict


def _kustomization(directory: Path) -> Doc:
    return yaml.safe_load((directory / "kustomization.yaml").read_text(encoding="utf-8")) or {}


def _documents(path: Path) -> list[Doc]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def _merged(into: list[Doc], extra: list[Doc], key: str) -> list[Doc]:
    """A strategic merge of two lists keyed by *key*, enough for the components' container and volume patches."""
    merged = {item[key]: copy.deepcopy(item) for item in into}
    for item in extra:
        if item[key] not in merged:
            merged[item[key]] = copy.deepcopy(item)
            continue
        target = merged[item[key]]
        for field, value in item.items():
            target[field] = (
                _merged(target.get(field, []), value, "name" if field == "env" else "mountPath")
                if isinstance(value, list)
                else value
            )
    return list(merged.values())


def _pod_of(doc: Doc) -> Doc:
    return doc["template"] if doc["kind"] == "PodTemplate" else doc["spec"]["template"]


@functools.cache
def _tree() -> tuple[tuple[Doc, ...], tuple[Doc, ...]]:
    """Every resource and every kustomization of the base, the variants and every component, patches applied."""
    resources: list[Doc] = []
    kustomizations: list[Doc] = []
    patches: list[Doc] = []
    for kfile in sorted(ROOT.rglob("kustomization.yaml")):
        doc = _kustomization(kfile.parent)
        kustomizations.append(doc)
        resources += [
            d
            for ref in doc.get("resources", [])
            if (kfile.parent / ref).is_file()
            for d in _documents(kfile.parent / ref)
        ]
        patches += [
            d for patch in doc.get("patches", []) if "path" in patch for d in _documents(kfile.parent / patch["path"])
        ]
    patched = {(doc["kind"], doc["metadata"]["name"]): doc for doc in resources if doc["kind"] in POD_HOLDERS}
    for patch in patches:
        spec = _pod_of(patched[patch["kind"], patch["metadata"]["name"]])["spec"]
        extra = _pod_of(patch)["spec"]
        for field in ("initContainers", "containers", "volumes"):
            spec[field] = _merged(spec.get(field, []), extra.get(field, []), "name")
    return tuple(resources), tuple(kustomizations)


def _of(kind: str) -> list[Doc]:
    return [doc for doc in _tree()[0] if doc["kind"] == kind]


def _pod_specs() -> list[Doc]:
    specs = [doc["spec"]["template"]["spec"] for doc in [*_of("Deployment"), *_of("Job")]]
    return [*specs, *(doc["template"]["spec"] for doc in _of("PodTemplate"))]


def _containers() -> list[tuple[Doc, Doc]]:
    """Every container that runs the factory's image; the run pod's own database server is pinned on its own."""
    return [
        (spec, container)
        for spec in _pod_specs()
        for container in [*spec.get("initContainers", []), *spec["containers"]]
        if container["name"] != RUN_DATABASE_CONTAINER
    ]


def _env(container: Doc) -> dict[str, str]:
    return {entry["name"]: entry.get("value", "") for entry in container.get("env", [])}


def _role(container: Doc) -> str:
    return _env(container).get(ROLE_SETTING, "")


@functools.cache
def _src_text() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in python_files(SRC))


def _template() -> Doc:
    (template,) = _of("PodTemplate")
    return template


def _policy_variables() -> dict[str, object]:
    (policy,) = _of("ValidatingAdmissionPolicy")
    return {
        item["name"]: ast.literal_eval(item["expression"])
        for item in policy["spec"]["variables"]
        if not item["expression"].startswith(("object", "params"))
    }


def test_every_kustomization_names_files_that_exist() -> None:
    missing = [
        f"{kfile.parent.name}: {ref}"
        for kfile in ROOT.rglob("kustomization.yaml")
        for doc in [_kustomization(kfile.parent)]
        for ref in [
            *doc.get("resources", []),
            *doc.get("components", []),
            *(p["path"] for p in doc.get("patches", []) if "path" in p),
        ]
        if not (kfile.parent / ref).exists()
    ]
    assert missing == []


def test_the_roles_the_manifests_run_are_the_roles_the_image_serves() -> None:
    assert {_role(container) for _spec, container in _containers()} == set(Role)


def test_slack_rollout_requires_a_live_listener() -> None:
    manifest = ROOT / "components/slack/slack-listener.yaml"
    deployment = next(doc for doc in _documents(manifest) if doc["kind"] == "Deployment")
    listener = _pod_of(deployment)["spec"]["containers"][0]
    assert listener["readinessProbe"]["exec"]["command"] == [
        "/opt/factory/venv/bin/python",
        "-P",
        "-m",
        "teatree.cli.doctor.self_heal_slack_listener",
    ]


def test_every_factory_setting_the_manifests_set_is_read_in_src() -> None:
    literals = [
        literal.split("=", 1)[0]
        for doc in _tree()[1]
        for generator in doc.get("configMapGenerator", [])
        for literal in generator.get("literals", [])
    ]
    names = {name for _spec, container in _containers() for name in _env(container)} | set(literals)
    unread = sorted(name for name in names if name.startswith("FACTORY_") and f'"{name}"' not in _src_text())
    assert unread == []


def test_every_container_runs_the_one_image_name() -> None:
    assert {container["image"] for _spec, container in _containers()} == {KUBERNETES_IMAGE}


@pytest.mark.parametrize("role", [Role.INIT, Role.ADMIN])
def test_init_and_admin_find_the_guarded_git_first(role: Role) -> None:
    paths = {_env(container).get("PATH") for _spec, container in _containers() if _role(container) == role}
    assert paths == {GUARDED_PATH}


def test_a_run_pod_finds_its_own_launchers_first() -> None:
    [run] = [container for _spec, container in _containers() if _role(container) == Role.AGENT_RUN]
    path = _env(run)["PATH"]
    entries = path.split(":")

    assert path == RUN_PATH
    assert entries.index(f"{IMAGE_SRC_DIR}/{LAUNCHER_DIRECTORY}") < entries.index(
        str(PurePosixPath(DEFAULT_REAL_T3).parent)
    )


def test_no_other_role_changes_its_path() -> None:
    assert [
        _role(container)
        for _spec, container in _containers()
        if _role(container) not in {Role.INIT, Role.ADMIN, Role.WORKER, Role.MCP, Role.SLACK_LISTENER, Role.AGENT_RUN}
        and "PATH" in _env(container)
    ] == []


def _git_pins(container: Doc) -> dict[str, str]:
    return {name: value for name, value in _env(container).items() if name.startswith("GIT_CONFIG_")}


def test_the_worker_finds_the_guarded_git_first_because_runs_write_its_checkouts() -> None:
    [worker] = [container for _spec, container in _containers() if _role(container) == Role.WORKER]
    [admin] = [container for _spec, container in _containers() if _role(container) == Role.ADMIN]

    assert _env(worker)["PATH"] == GUARDED_PATH
    assert _git_pins(worker) == _git_pins(admin) != {}


def _sees_the_workspace(spec: Doc, container: Doc) -> bool:
    claims = {
        volume["name"]: volume.get("persistentVolumeClaim", {}).get("claimName") for volume in spec.get("volumes", [])
    }
    mounts = {mount["mountPath"]: mount for mount in container.get("volumeMounts", [])}
    home = mounts.get(IMAGE_HOME)
    hidden = WORKSPACE_MOUNT in mounts and claims.get(mounts[WORKSPACE_MOUNT]["name"]) is None
    return home is not None and claims.get(home["name"]) == "home" and not hidden


def _entrypoint_arm(role: str) -> str:
    match = re.search(rf"^{re.escape(role)}\)\n(.*?)^    ;;", (REPO / ENTRYPOINT).read_text(), re.MULTILINE | re.DOTALL)
    assert match is not None, f"the entrypoint has no arm for {role}"
    return match.group(1)


def test_every_role_that_sees_what_runs_write_runs_the_guarded_git() -> None:
    """Runs write the home volume's workspace; a role that reads it is guarded, or the folder is hidden from it."""
    seen = {
        _role(container): container
        for spec, container in _containers()
        if _role(container) not in {Role.AGENT_RUN, Role.WAIT_FOR_INIT} and _sees_the_workspace(spec, container)
    }
    [admin] = [container for _spec, container in _containers() if _role(container) == Role.ADMIN]

    assert seen.keys() == {Role.INIT, Role.ADMIN, Role.WORKER, Role.MCP, Role.SLACK_LISTENER}
    for role, container in seen.items():
        assert _env(container)["PATH"] == GUARDED_PATH, role
        assert _git_pins(container) == _git_pins(admin), role
        assert "    require_git_guard\n" in _entrypoint_arm(role) or role == Role.WORKER, role


def test_the_waiting_container_runs_no_git() -> None:
    assert "git" not in _entrypoint_arm(Role.WAIT_FOR_INIT)


def test_the_worker_arm_requires_the_guard() -> None:
    body = (REPO / ENTRYPOINT).read_text()
    worker_role = body[body.index("worker_role() {") : body.index("\n}\n", body.index("worker_role() {"))]
    assert "    require_git_guard\n" in worker_role


def test_the_base_alone_holds_the_run_template_and_both_admission_objects() -> None:
    names = _kustomization(ROOT / "base")["resources"]
    kinds = {doc["kind"] for name in names for doc in _documents(ROOT / "base" / name)}

    assert kinds >= {"PodTemplate", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"}


def test_no_kustomization_of_the_kit_takes_an_object_away() -> None:
    assert [path.name for path in ROOT.rglob("*.yaml") if "$patch: delete" in path.read_text(encoding="utf-8")] == []


def test_the_image_creates_its_account_with_the_pinned_numbers() -> None:
    dockerfile = (REPO / BASE_DOCKERFILE).read_text(encoding="utf-8")

    assert f"groupadd --gid {IMAGE_GID} factory" in dockerfile
    assert f"useradd --uid {IMAGE_UID} --gid {IMAGE_GID} " in dockerfile


def test_every_long_lived_pod_runs_as_the_images_account_by_number() -> None:
    contexts = [doc["spec"]["template"]["spec"]["securityContext"] for doc in _of("Deployment")]
    users = [(context.get("runAsNonRoot"), context.get("runAsUser"), context.get("runAsGroup")) for context in contexts]

    assert users == [(True, IMAGE_UID, IMAGE_GID)] * len(contexts)
    assert {context["fsGroup"] for context in contexts if "fsGroup" in context} == {IMAGE_GID}


def test_only_the_run_container_chooses_its_own_user_and_it_starts_as_root_to_drop_each_run() -> None:
    choosing = {
        container["name"]: container["securityContext"]
        for _spec, container in _containers()
        if {"runAsNonRoot", "runAsUser", "runAsGroup"} & set(container.get("securityContext", {}))
    }

    assert choosing == {
        Role.AGENT_RUN: {
            "runAsUser": 0,
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"], "add": ["CHOWN", "SETUID", "SETGID", "KILL"]},
        }
    }
    assert set(_template()["template"]["spec"]["securityContext"]) == {"seccompProfile"}


def test_each_container_mounts_exactly_the_secrets_its_role_reads() -> None:
    wrong = []
    approval_grant = personal_secrets(CONSENT_KIND)
    approval_readers: set[Role] = set()
    for spec, container in _containers():
        role = Role(_role(container))
        volumes = {volume["name"]: volume for volume in spec.get("volumes", [])}
        directories = [
            mount for mount in container.get("volumeMounts", []) if mount["mountPath"] == str(DEFAULT_MOUNT_DIR)
        ]
        sources = [s["secret"] for m in directories for s in volumes[m["name"]]["projected"]["sources"]]
        keys = {item["key"] for source in sources if source["name"] == FACTORY_SECRETS for item in source["items"]}
        whole = [source["name"] for source in sources if source["name"] != FACTORY_SECRETS]
        personal = set(whole) - {SET_UP_SECRETS}
        if approval_grant in personal:
            approval_readers.add(role)
        wanted = RoleMounts.of(role)
        if (keys, personal, set(whole) - personal) != (wanted.keys, wanted.personal, wanted.set_up) or any(
            m.get("readOnly") is not True for m in directories
        ):
            wrong.append(role)
    assert wrong == []
    assert approval_readers == {Role.ADMIN, Role.FORGE_WRITER, Role.MCP}


def test_the_forge_writer_keeps_its_write_record_on_a_claim_no_other_container_mounts() -> None:
    claims = {
        volume["name"]: volume["persistentVolumeClaim"]["claimName"]
        for pod in _pod_specs()
        for volume in pod.get("volumes", [])
        if "persistentVolumeClaim" in volume
    }
    holders = {
        _role(container): claims.get(mount["name"])
        for _pod, container in _containers()
        for mount in container.get("volumeMounts", [])
        if mount["mountPath"] == DEFAULT_STATE_DIR
    }
    mounting = {
        _role(container)
        for _pod, container in _containers()
        for mount in container.get("volumeMounts", [])
        if claims.get(mount["name"]) == "forge-writer-state"
    }

    assert holders == {Role.FORGE_WRITER: "forge-writer-state"}
    assert mounting == {Role.FORGE_WRITER}
    assert "forge-writer-state" in {claim["metadata"]["name"] for claim in _of("PersistentVolumeClaim")}


def test_every_secret_source_is_optional_and_no_persons_key_is_named() -> None:
    sources = [
        source["secret"]
        for spec in _pod_specs()
        for volume in spec.get("volumes", [])
        for source in volume.get("projected", {}).get("sources", [])
        if "secret" in source
    ]
    assert all(source["optional"] is True for source in sources)
    assert {source["name"] for source in sources} <= {FACTORY_SECRETS, *WRITTEN_SECRETS}
    assert all("items" not in source for source in sources if source["name"] != FACTORY_SECRETS)


def test_no_deployed_file_sets_a_self_check_seam() -> None:
    seams = (self_check.PROC_SETTING, self_check.DIRECT_ADDRESS_SETTING, self_check.ROOT_SETTING)
    naming = sorted(
        path.relative_to(REPO).as_posix()
        for path in (REPO / DEPLOY_DIR).rglob("*")
        if path.is_file() and SELF_CHECK_SEAM in path.read_text(encoding="utf-8", errors="ignore")
    )

    assert all(seam.startswith(SELF_CHECK_SEAM) for seam in seams)
    assert naming == []


def test_the_secrets_directory_is_the_one_the_configuration_names() -> None:
    (generator,) = [
        g
        for d in _tree()[1]
        for g in d.get("configMapGenerator", [])
        if g["name"] == CONFIGURATION and "behavior" not in g
    ]
    assert f"{MOUNT_DIR_SETTING}={DEFAULT_MOUNT_DIR}" in generator["literals"]


def test_the_run_template_is_the_one_the_worker_reads_and_carries_no_credential() -> None:
    template = _template()
    spec = template["template"]["spec"]

    assert template["metadata"]["name"] == kube_api.TEMPLATE_NAME
    assert job_placement._refusal_in(spec) == ""
    assert template["template"]["metadata"]["labels"]
    assert (spec["restartPolicy"], spec["automountServiceAccountToken"], "nodeSelector" in spec) == (
        "Never",
        False,
        False,
    )
    assert {_env(c).get("HTTPS_PROXY") for c in spec["containers"]} == {PROXY}
    assert all("envFrom" not in c for c in spec["containers"])


def _reads_the_mode_from_the_configuration(container: Doc) -> bool:
    whole = any(source.get("configMapRef", {}).get("name") == CONFIGURATION for source in container.get("envFrom", []))
    keyed = {"name": CONFIGURATION, "key": MODE_SETTING, "optional": True}
    entries = container.get("env", [])
    return whole or any(entry.get("valueFrom", {}).get("configMapKeyRef") == keyed for entry in entries)


@pytest.mark.parametrize("role", sorted(Role))
def test_every_role_reads_the_deployment_mode_from_the_one_configuration(role: Role) -> None:
    containers = [container for _spec, container in _containers() if _role(container) == role]

    assert containers
    assert all(_reads_the_mode_from_the_configuration(container) for container in containers)


def test_the_run_pod_reads_the_mode_alone_of_the_configuration() -> None:
    [run] = [container for _spec, container in _containers() if _role(container) == Role.AGENT_RUN]

    assert "envFrom" not in run
    assert [entry["name"] for entry in run["env"] if "valueFrom" in entry] == [MODE_SETTING]


@pytest.mark.parametrize("role", [Role.WORKER, Role.AGENT_RUN])
def test_the_temp_folder_of_the_worker_and_of_a_run_is_bounded_on_disk(role: Role) -> None:
    [(spec, container)] = [(spec, container) for spec, container in _containers() if _role(container) == role]
    [mount] = [mount for mount in container["volumeMounts"] if mount["mountPath"] == "/tmp"]
    [volume] = [volume for volume in spec["volumes"] if volume["name"] == mount["name"]]

    assert "medium" not in volume["emptyDir"], "a temp folder in memory would count against the pod's memory"
    assert volume["emptyDir"]["sizeLimit"]


_BINARY_UNITS = {"Mi": 2**20, "Gi": 2**30}


def _bytes(quantity: str) -> int:
    return int(quantity[:-2]) * _BINARY_UNITS[quantity[-2:]]


def test_every_container_of_a_run_pod_bounds_its_disk_and_together_they_cover_its_volumes() -> None:
    spec = _template()["template"]["spec"]
    containers = [*spec.get("initContainers", []), *spec["containers"]]
    limits = [container["resources"]["limits"].get(job_placement.STORAGE) for container in containers]
    on_disk = [
        volume["emptyDir"]["sizeLimit"]
        for volume in spec["volumes"]
        if "emptyDir" in volume and volume["emptyDir"].get("medium") != "Memory"
    ]

    assert None not in limits, "a container with no disk limit adds nothing to the pod's, which then evicts it early"
    assert sum(map(_bytes, limits)) > sum(map(_bytes, on_disk))


def test_the_run_pods_reach_the_proxy_service() -> None:
    services = {doc["metadata"]["name"]: doc["spec"]["ports"][0]["port"] for doc in _of("Service")}
    assert f"http://egress-proxy:{services['egress-proxy']}" == PROXY


class _RecordingApi:
    def __init__(self, template: Doc) -> None:
        self.template = template
        self.posted: list[Doc] = []

    def call(self, method: str, path: str, *, body: Doc | None = None, query: Doc | None = None) -> Doc:
        if method == "GET" and path == job_placement.TEMPLATE:
            return {
                "metadata": copy.deepcopy(self.template["metadata"]),
                "template": copy.deepcopy(self.template["template"]),
            }
        if method == "GET":
            return {"spec": {"nodeName": "node-1"}}
        self.posted.append(body or {})
        return {}


LARGE_SIZE = {job_placement.LARGE_CPU_ANNOTATION: "2", job_placement.LARGE_MEMORY_ANNOTATION: "12Gi"}


def _posted_job(number: str = "3", annotations: Doc | None = None, session: str = "") -> tuple[Doc, str]:
    template = copy.deepcopy(_template())
    declared = {**template["metadata"].get("annotations", {}), **(annotations or {})}
    template["metadata"] = {**template["metadata"], "annotations": declared}
    api = _RecordingApi(template)
    seat = placement.Seat(f"{placement.LEASE_PREFIX}{number}", "owner-1", 900)
    name = run_directories.new_run_name()
    placed = job_placement.JobPlacement(
        Path("/runs"),
        Path("/key"),
        cast("kube_api.KubeApi", api),
        seat,
        "",
        "instance-1",
        "worker-pod",
        session=session,
    )
    placed._start(seat, name, Path("/no-workspace"))
    return api.posted[0], name


def test_the_admission_delta_is_what_the_worker_adds_to_the_template() -> None:
    job, name = _posted_job()
    variables = _policy_variables()
    template = _template()["template"]
    spec, template_spec = job["spec"]["template"]["spec"], template["spec"]
    added_env = [
        entry
        for container in spec["containers"]
        for entry in container["env"]
        if entry not in next(c for c in template_spec["containers"] if c["name"] == container["name"])["env"]
    ]
    labels, annotations = job["metadata"]["labels"], job["metadata"]["annotations"]
    owner, deadline = annotations[variables["leaseOwnerAnnotation"]], job["spec"]["activeDeadlineSeconds"]
    lease = f"{variables['leasePrefix']}{labels[variables['leaseLabel']]} {owner} {deadline}"

    assert (
        [entry["name"] for entry in added_env]
        == variables["runEnv"]
        == [variables["runNameEnv"], variables["sessionEnv"], variables["leaseEnv"]]
    )
    assert {entry["name"]: entry["value"] for entry in added_env} == {
        variables["runNameEnv"]: name,
        variables["sessionEnv"]: name,
        variables["leaseEnv"]: lease,
    }
    assert set(job["spec"]["template"]["metadata"]["labels"]) - set(template["metadata"]["labels"]) == set(
        variables["runLabels"]
    )
    assert list(job["metadata"]["annotations"]) == [variables["leaseOwnerAnnotation"]]
    assert list(spec["nodeSelector"]) == [variables["nodeLabel"]]
    assert job["spec"]["ttlSecondsAfterFinished"] == variables["finishedTtlSeconds"]
    assert re.fullmatch(str(variables["runNamePattern"]), name)
    assert {key for key in set(spec) | set(template_spec) if spec.get(key) != template_spec.get(key)} == {
        "containers",
        "nodeSelector",
    }


def test_the_admission_variables_name_the_codes_constants() -> None:
    variables = _policy_variables()
    assert (variables["runNameEnv"], variables["leaseEnv"]) == (runner.RUN_NAME_SETTING, placement.LEASE_SETTING)
    assert (variables["sessionEnv"], variables["sessionPattern"]) == (
        placement.SESSION_SETTING,
        SERVER_SESSION_ID_RE.pattern,
    )
    assert variables["runLabels"] == [job_placement.RUN_LABEL, job_placement.LEASE_LABEL, job_placement.INSTANCE_LABEL]
    assert (variables["leaseLabel"], variables["leasePrefix"]) == (job_placement.LEASE_LABEL, placement.LEASE_PREFIX)
    assert variables["leaseOwnerAnnotation"] == job_placement.LEASE_OWNER_ANNOTATION
    assert (variables["nodeLabel"], variables["finishedTtlSeconds"]) == (
        job_placement.NODE_LABEL,
        job_placement.FINISHED_TTL_SECONDS,
    )
    assert variables["runNamePattern"] == f"^{run_directories.RUN_NAME.pattern}$"
    assert (variables["ownPathPattern"], variables["sharedPathPattern"], variables["workspaceVolume"]) == (
        own_places.OWN_PATH,
        own_places.SHARED_PATH,
        own_places.VOLUME,
    )
    assert variables["homePath"] == f"{Path(DEFAULT_CWD_ROOT).parent}/"


def test_no_run_is_given_the_folder_that_holds_every_tickets_checkouts() -> None:
    [container] = _template()["template"]["spec"]["containers"]
    shown = {mount["subPath"] for mount in container["volumeMounts"] if mount["name"] == own_places.VOLUME}

    assert shown == {"workspace/.teatree-pod-tables", "workspace/.teatree/test-references"}


@pytest.mark.parametrize(
    ("sub_path", "admitted"),
    [
        ("workspace/t3-workspaces/shop/12-cart", True),
        ("workspace/acme/shop/.git", True),
        ("workspace", False),
        ("workspace/t3-workspaces", False),
        ("workspace/t3-workspaces/shop", False),
        ("workspace/t3-workspaces/shop/../other", False),
        ("workspace/../.config", False),
        (".config", False),
    ],
)
def test_the_admission_patterns_admit_one_tickets_folder_and_never_all_of_them(
    sub_path: str, *, admitted: bool
) -> None:
    variables = _policy_variables()
    own, shared = (str(variables[name]) for name in ("ownPathPattern", "sharedPathPattern"))

    assert (bool(re.match(own, sub_path)) and not re.match(shared, sub_path)) is admitted
    assert variables["largePlacePrefix"] == placement.LARGE_SEAT_NUMBER
    assert [
        variables["largeCpuAnnotation"],
        variables["largeMemoryAnnotation"],
        variables["largeStorageAnnotation"],
    ] == list(job_placement.LARGE_SIZE_ANNOTATIONS)
    assert variables["storage"] == job_placement.STORAGE


TRANSCRIPTS = "/home/factory/.claude/projects"
CONVERSATION = "5b2d90b1-69e5-4f2a-8b54-3a8f2c7d0e21"


def test_a_runs_pod_mounts_the_one_conversation_it_writes_and_the_worker_the_whole_store_it_sweeps() -> None:
    job, _name = _posted_job(session=CONVERSATION)
    [container] = job["spec"]["template"]["spec"]["containers"]
    [mount] = [mount for mount in container["volumeMounts"] if mount["mountPath"] == TRANSCRIPTS]
    store, variable = re.fullmatch(r"([\w-]+)/\$\((\w+)\)", mount["subPathExpr"]).groups()
    [worker] = [container for _spec, container in _containers() if _role(container) == Role.WORKER]
    swept = {mount["mountPath"]: mount for mount in worker["volumeMounts"]}[str(RUN_SESSIONS_DIR)]

    assert (variable, _env(container)[variable]) == (placement.SESSION_SETTING, CONVERSATION)
    assert (swept["name"], swept["subPath"], swept.get("readOnly", False)) == (mount["name"], store, False)


def test_the_admission_admits_a_runs_conversation_only_as_a_session_id_or_its_own_run_name() -> None:
    (policy,) = _of("ValidatingAdmissionPolicy")
    rules = [" ".join(rule["expression"].split()) for rule in policy["spec"]["validations"]]
    clause = (
        "c.env.exists_one(e, e.name == variables.sessionEnv && (e.value == object.metadata.name"
        " || e.value.matches(variables.sessionPattern)))"
    )

    assert [rule for rule in rules if clause in rule and rule.startswith("variables.spec.containers.all(c,")]


def test_a_large_places_job_adds_only_the_size_the_template_declares_with_its_memory_reserved_whole() -> None:
    ordinary, _name = _posted_job(annotations=LARGE_SIZE)
    large, _name = _posted_job(f"{placement.LARGE_SEAT_NUMBER}1", annotations=LARGE_SIZE)
    memory, cpu = LARGE_SIZE[job_placement.LARGE_MEMORY_ANNOTATION], LARGE_SIZE[job_placement.LARGE_CPU_ANNOTATION]
    disk = _template()["metadata"]["annotations"][job_placement.LARGE_STORAGE_ANNOTATION]
    template_containers = _template()["template"]["spec"]["containers"]
    scratch = template_containers[0]["resources"]["requests"][job_placement.STORAGE]

    def without(job: Doc, key: str) -> list[Doc]:
        return [
            {k: v for k, v in c.items() if k not in {key, "env"}} for c in job["spec"]["template"]["spec"]["containers"]
        ]

    assert [c.get("resources") for c in ordinary["spec"]["template"]["spec"]["containers"]] == [
        c.get("resources") for c in template_containers
    ]
    assert [c["resources"] for c in large["spec"]["template"]["spec"]["containers"]] == [
        {
            "requests": {"cpu": cpu, "memory": memory, job_placement.STORAGE: scratch},
            "limits": {"memory": memory, job_placement.STORAGE: disk},
        }
    ] * len(template_containers)
    assert without(large, "resources") == without(ordinary, "resources")


def test_the_run_template_leaves_a_large_runs_cpu_and_memory_to_the_instance_and_ships_its_disk_limit() -> None:
    annotations = _template()["metadata"].get("annotations", {})

    assert not {job_placement.LARGE_CPU_ANNOTATION, job_placement.LARGE_MEMORY_ANNOTATION} & set(annotations)
    assert set(annotations) == {job_placement.LARGE_STORAGE_ANNOTATION}


@pytest.mark.parametrize("number", ["3", f"{placement.LARGE_SEAT_NUMBER}1"], ids=["ordinary", "large"])
def test_every_runs_pod_asks_for_disk_and_is_evicted_alone_past_its_limit(number: str) -> None:
    job, _name = _posted_job(number, annotations=LARGE_SIZE)

    for container in job["spec"]["template"]["spec"]["containers"]:
        assert job_placement.STORAGE in container["resources"]["requests"]
        assert job_placement.STORAGE in container["resources"]["limits"]


def test_the_admission_binding_reads_the_run_template_and_denies() -> None:
    (policy,) = _of("ValidatingAdmissionPolicy")
    (binding,) = _of("ValidatingAdmissionPolicyBinding")
    placeholder = policy["metadata"]["name"].rpartition(".")[2]

    assert policy["spec"]["failurePolicy"] == "Fail"
    assert binding["spec"]["validationActions"] == ["Deny"]
    assert binding["spec"]["paramRef"] == {"name": kube_api.TEMPLATE_NAME, "parameterNotFoundAction": "Deny"}
    assert binding["spec"]["matchResources"]["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": placeholder
    }
    assert binding["metadata"]["name"] == binding["spec"]["policyName"] == policy["metadata"]["name"]


def test_the_kustomization_writer_gives_a_namespace_the_replacement_single_node_carries(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash, "bash runs the kustomization writer"

    subprocess.run([bash, str(WRITE_KUSTOMIZATION), str(tmp_path), "--namespace", "factory-two", "base"], check=True)

    written = _kustomization(tmp_path)
    assert written["namespace"] == "factory-two"
    assert written["replacements"] == _kustomization(ROOT / "single-node")["replacements"]


def test_every_kustomization_that_names_a_namespace_renames_the_admission_objects_after_it() -> None:
    over_base = [
        d for d in _tree()[1] if d.get("namespace") and any(r.endswith("/base") for r in d.get("resources", []))
    ]
    assert over_base
    for doc in over_base:
        targets = {
            (t["select"]["kind"], field) for r in doc["replacements"] for t in r["targets"] for field in t["fieldPaths"]
        }
        assert targets == {
            ("ValidatingAdmissionPolicy", "metadata.name"),
            ("ValidatingAdmissionPolicyBinding", "metadata.name"),
            ("ValidatingAdmissionPolicyBinding", "spec.policyName"),
            (
                "ValidatingAdmissionPolicyBinding",
                "spec.matchResources.namespaceSelector.matchLabels.[kubernetes.io/metadata.name]",
            ),
        }


def test_the_receivers_public_host_comes_from_its_public_url_alone() -> None:
    (replacement,) = _kustomization(ROOT / "components" / RECEIVER)["replacements"]
    targets = {
        (target["select"]["kind"], target["select"]["name"], field)
        for target in replacement["targets"]
        for field in target["fieldPaths"]
    }
    allowed_hosts = f"spec.template.spec.containers.[name={RECEIVER}].env.[name=FACTORY_ALLOWED_HOSTS].value"

    assert replacement["source"] == {
        "kind": "ConfigMap",
        "name": CONFIGURATION,
        "fieldPath": f"data.{RECEIVER_URL_SETTING}",
        "options": {"delimiter": "/", "index": 2},
    }
    assert targets == {
        ("Ingress", RECEIVER, "spec.rules.0.host"),
        ("Ingress", RECEIVER, "spec.tls.0.hosts.0"),
        ("Deployment", RECEIVER, allowed_hosts),
    }


def test_the_receivers_ingress_routes_only_the_hook_paths_to_its_service() -> None:
    (ingress,) = _of("Ingress")
    (service,) = [doc for doc in _of("Service") if doc["metadata"]["name"] == RECEIVER]
    (path,) = [path for rule in ingress["spec"]["rules"] for path in rule["http"]["paths"]]

    assert GITHUB_HOOK_PATH.startswith(path["path"])
    assert path["path"].count("/") == 2
    assert path["backend"]["service"] == {"name": RECEIVER, "port": {"name": service["spec"]["ports"][0]["name"]}}


def test_only_the_ingress_controllers_namespace_reaches_the_receiver_and_it_opens_no_egress() -> None:
    (policy,) = [doc for doc in _of("NetworkPolicy") if doc["metadata"]["name"] == RECEIVER]
    (rule,) = policy["spec"]["ingress"]
    (peer,) = rule["from"]

    assert set(peer) == {"namespaceSelector"}
    assert rule["ports"] == [{"protocol": "TCP", "port": 8090}]
    assert "egress" not in policy["spec"]


def _api_rights(*modules: ModuleType) -> set[tuple[str, str]]:
    """The (resource, verb) pairs the modules' API calls need, read from each call's method and path."""
    rights = set()
    for module in modules:
        names = {**vars(kube_api), **vars(module)}
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if not (
                isinstance(node, ast.Call)
                and getattr(node.func, "attr", "") in {"call", "_call"}
                and len(node.args) >= 2
            ):
                continue
            method, path = node.args[0], node.args[1]
            if not (isinstance(method, ast.Constant) and method.value in {"GET", *HTTP_VERBS}):
                continue
            parts = path.values if isinstance(path, ast.JoinedStr) else [path]
            text = "".join(
                part.value
                if isinstance(part, ast.Constant)
                else names[part.value.id]
                if isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name) and part.value.id in names
                else names[part.id]
                if isinstance(part, ast.Name)
                else "{name}"
                for part in parts
            )
            resource, _, item = text.split("/namespaces/{namespace}/", 1)[1].partition("/")
            verb = HTTP_VERBS.get(method.value) or ("get" if item else "list")
            rights.add((resource, verb))
    return rights


def _granted(*roles: str) -> set[tuple[str, str]]:
    return {
        (resource, verb)
        for doc in _of("Role")
        if doc["metadata"]["name"] in roles
        for rule in doc["rules"]
        for resource in rule["resources"]
        for verb in rule["verbs"]
    }


def test_the_worker_may_do_exactly_what_its_code_asks_of_the_api() -> None:
    assert _granted("worker-pods", "worker-runs") == _api_rights(job_placement, pod_roster)


def test_only_the_worker_and_the_secret_writer_mount_a_token_and_init_never() -> None:
    holders = {
        _role(container)
        for _spec, container in _containers()
        if any(mount["mountPath"] == str(kube_api.SERVICE_ACCOUNT_DIR) for mount in container.get("volumeMounts", []))
    }

    assert holders == {Role.WORKER, Role.SECRETS_WRITER}


def _api_port_peers(policy: Doc) -> list[str]:
    return [
        peer["ipBlock"]["cidr"]
        for rule in policy["spec"].get("egress", [])
        if any(port.get("port") == API_SERVER_PORT for port in rule.get("ports", []))
        for peer in rule.get("to", [])
        if "ipBlock" in peer
    ]


def _at(doc: Doc, pointer: str) -> object:
    node: object = doc
    for step in pointer.removeprefix("/").split("/"):
        node = node[int(step)] if isinstance(node, list) else cast("Doc", node)[step]
    return node


def test_no_policy_opens_the_api_port_to_every_address() -> None:
    assert [doc["metadata"]["name"] for doc in _of("NetworkPolicy") if EVERY_ADDRESS in _api_port_peers(doc)] == []


def test_every_policy_reaching_the_api_server_is_labelled_and_names_the_placeholder_at_the_patch_path() -> None:
    reaching = {doc["metadata"]["name"]: doc for doc in _of("NetworkPolicy") if _api_port_peers(doc)}
    labelled = {
        doc["metadata"]["name"]
        for doc in _of("NetworkPolicy")
        if doc["metadata"].get("labels", {}).get(API_SERVER_LABEL) == API_SERVER_LABEL_VALUE
    }

    assert labelled == set(reaching) == {"worker", "secret-writer"}
    assert {name: (_api_port_peers(doc), _at(doc, API_SERVER_ADDRESS_PATH)) for name, doc in reaching.items()} == {
        name: ([API_SERVER_PLACEHOLDER], API_SERVER_PLACEHOLDER) for name in reaching
    }


def test_one_instance_patch_names_the_api_server_s_address_in_every_labelled_policy(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash, "bash runs the kustomization writer"
    address = "203.0.113.7/32"

    subprocess.run([bash, str(WRITE_KUSTOMIZATION), str(tmp_path), "--api-server", address, "single-node"], check=True)

    (patch,) = _kustomization(tmp_path)["patches"]
    assert patch["target"] == {"kind": "NetworkPolicy", "labelSelector": f"{API_SERVER_LABEL}={API_SERVER_LABEL_VALUE}"}
    assert yaml.safe_load(patch["patch"]) == [{"op": "replace", "path": API_SERVER_ADDRESS_PATH, "value": address}]


def test_the_secret_writer_may_patch_exactly_the_secrets_it_stores_in() -> None:
    (role,) = [doc for doc in _of("Role") if doc["metadata"]["name"] == "secret-writer"]
    assert _granted("secret-writer") == _api_rights(kubernetes_store)
    assert role["rules"][0]["resourceNames"] == list(WRITTEN_SECRETS)
