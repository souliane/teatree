"""The single-node bootstrap, run as a dry run against stub commands: no root, no k3s, no network, no cluster."""

import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from teatree.config.control_database import MOUNTED_URL_ID
from teatree.deploy_layout import (
    API_SERVER_PLACEHOLDER,
    API_SERVER_PORT,
    DATABASE_IMAGE,
    KUBERNETES_DIR,
    POSTGRES_COMPONENT_DIR,
    SINGLE_NODE_BOOTSTRAP,
)
from teatree.secret_store.secret_mounts import FACTORY_SECRETS, PERSONAL_SECRETS_PREFIX, SET_UP_SECRETS
from tests._ci_workflows import tracked_files

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / SINGLE_NODE_BOOTSTRAP
IMAGE = "registry.example/teatree:1"
SECRET_ID = "factory-slack-bot-token"
SENTINEL = "not-a-real-value-5d1c"
PERSONAL = f"{PERSONAL_SECRETS_PREFIX}claude"
K3S_RELEASE = re.compile(r"v\d+\.\d+\.\d+\+k3s\d+")
EX_USAGE = 64
# The text tools the script uses, linked from this machine: the stubs are then the only other commands on PATH.
TEXT_TOOLS = ("awk", "cat", "cmp", "cut", "dirname", "grep", "head", "mktemp", "rm", "sed", "sort", "tr", "wc")
EX_DATAERR = 65
DATABASE_STATE = "var/lib/teatree-bootstrap/control-database"
DATABASE_SECRET = "factory-postgres"
PASSWORD_SENTINEL = "not-a-real-password-9e2a"
API_SERVER = "203.0.113.7"


def rendered(image: str) -> str:
    return f"""apiVersion: v1
kind: ConfigMap
metadata:
  name: factory-config
  namespace: teatree
---
apiVersion: v1
kind: Service
metadata:
  name: admin
  namespace: teatree
---
apiVersion: apps/v1
kind: Deployment
metadata:
  labels:
    app.kubernetes.io/name: teatree
  name: admin
  namespace: teatree
spec:
  template:
    spec:
      containers:
        - image: {image}
          name: admin
      volumes:
        - name: secrets-admin
          projected:
            sources:
              - secret:
                  items:
                    - key: {SECRET_ID}
                      path: {SECRET_ID}
                  name: {FACTORY_SECRETS}
              - secret:
                  name: {PERSONAL}
              - secret:
                  name: {SET_UP_SECRETS}
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny
  namespace: teatree
"""


def rendered_with_the_database(image: str) -> str:
    return f"""{rendered(image)}---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: postgres
  namespace: teatree
spec:
  template:
    spec:
      containers:
        - image: {DATABASE_IMAGE}
          name: postgres
"""


def reaching_the_api_server(host: Path, cidr: str) -> None:
    policy = f"""---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: worker
  namespace: teatree
spec:
  egress:
  - to:
    - ipBlock:
        cidr: {cidr}
"""
    (host / "rendered.yaml").write_text(rendered(IMAGE) + policy, encoding="utf-8")


def answering_endpoints(host: Path, endpoint: str) -> None:
    stub(
        host,
        {
            "k3s": SET_UP_HOST["k3s"].replace(
                " esac", f' *"get endpoints kubernetes"*) printf "%s" "{endpoint}" ;; esac'
            )
        },
    )


def with_the_database(host: Path) -> None:
    (host / "rendered.yaml").write_text(rendered_with_the_database(IMAGE), encoding="utf-8")


def with_the_database_set_up(host: Path) -> None:
    with_the_database(host)
    state = host / "root" / DATABASE_STATE
    state.mkdir(parents=True)
    (state / "password").write_text(PASSWORD_SENTINEL, encoding="utf-8")
    (state / MOUNTED_URL_ID).write_text(f"postgresql://teatree:{PASSWORD_SENTINEL}@postgres:5432/teatree", "utf-8")


# Every command the script may run that reads or changes the host, the network or a cluster; each logs its argv.
FRESH_HOST = {
    "uname": 'case "$1" in -s) echo Linux ;; -m) echo x86_64 ;; esac',
    "id": "echo 1000",
    "free": "echo 'Mem: 31000 0 0'",
    "df": "printf 'Filesystem 1024-blocks Used Available Capacity Mounted\\n/dev/x 1 1 190000000 1%% /\\n'",
    "kubectl": '[ "$1" = kustomize ] && cat "$RENDERED_FILE"',
    "systemctl": "exit 3",
    "sysctl": "exit 1",
    "iptables": "echo 'iptables v1.8.10 (nf_tables)'",
    "ufw": "exit 1",
    **dict.fromkeys(
        ("curl", "sha256sum", "modprobe", "ss", "getent", "install", "chown", "iptables-legacy-save", "k3s"), ""
    ),
}
SET_UP_HOST = {
    **FRESH_HOST,
    "id": "echo 0",
    "systemctl": "exit 0",
    "sysctl": (
        'case "$2" in fs.inotify.*) echo 512 ;; net.bridge.*) echo 1 ;; *route_localnet) echo 1 ;; *) exit 1 ;; esac'
    ),
    "ufw": (
        "printf 'Status: active\\n\\nTo Action From\\n6443/tcp ALLOW 10.42.0.0/16\\n10250/tcp ALLOW 10.42.0.0/16\\n'"
    ),
    "k3s": (
        'case "$*" in --version) echo "k3s version $K3S_VERSION (0)" ;; *" kustomize "*) cat "$RENDERED_FILE" ;;'
        ' *"create secret generic"*"--dry-run=client"*) echo "kind: Secret" ;; esac'
    ),
}
# What a run on the same inputs leaves on the host: the files the script writes, the k3s it installed, the copy.
SET_UP_FILES = {
    "etc/modules-load.d/teatree-k3s.conf": "br_netfilter\n",
    "etc/sysctl.d/90-teatree-k3s.conf": (
        "net.bridge.bridge-nf-call-iptables = 1\nnet.bridge.bridge-nf-call-ip6tables = 1\n"
        "fs.inotify.max_user_instances = 512\n"
    ),
    "etc/rancher/k3s/config.yaml": (
        f"# Written by {SINGLE_NODE_BOOTSTRAP}.\n"
        'write-kubeconfig-mode: "0600"\nsecrets-encryption: true\ndisable:\n  - traefik\n  - servicelb\n'
    ),
    "etc/rancher/k3s/k3s.yaml": "apiVersion: v1\n",
    "root/.kube/k3s.yaml": "apiVersion: v1\n",
    "sys/module/br_netfilter/.loaded": "",
}


@dataclass(frozen=True, slots=True)
class Run:
    status: int
    out: str
    err: str
    calls: str

    @property
    def planned(self) -> list[str]:
        return [line.removeprefix("bootstrap: would ") for line in self.out.splitlines() if " would " in line]


def pinned_version() -> str:
    return K3S_RELEASE.findall(SCRIPT.read_text(encoding="utf-8"))[0]


@pytest.fixture
def host(tmp_path: Path) -> Path:
    (tmp_path / "bin").mkdir()
    for tool in TEXT_TOOLS:
        found = shutil.which(tool)
        assert found, f"{tool} is on this machine"
        (tmp_path / "bin" / tool).symlink_to(found)
    (tmp_path / "root").mkdir()
    (tmp_path / "instance").mkdir()
    (tmp_path / "instance" / "kustomization.yaml").write_text("kind: Kustomization\n", encoding="utf-8")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / SECRET_ID).write_text(SENTINEL, encoding="utf-8")
    (tmp_path / "kubeconfig").write_text("", encoding="utf-8")
    (tmp_path / "rendered.yaml").write_text(rendered(IMAGE), encoding="utf-8")
    return tmp_path


def stub(host: Path, commands: dict[str, str]) -> None:
    for name, body in commands.items():
        path = host / "bin" / name
        path.write_text(f'#!/bin/sh\nprintf "%s\\n" "{name} $*" >>"$CALLS"\n{body}\n', encoding="utf-8")
        path.chmod(0o755)


def set_up(host: Path) -> None:
    stub(host, SET_UP_HOST)
    for name, text in SET_UP_FILES.items():
        (host / "root" / name).parent.mkdir(parents=True, exist_ok=True)
        (host / "root" / name).write_text(text, encoding="utf-8")
    (host / "root" / "var/lib/teatree-bootstrap").mkdir(parents=True)
    (host / "root" / "var/lib/teatree-bootstrap/k3s-installed").write_text(f"{pinned_version()} 0\n", encoding="utf-8")
    (host / "root" / "usr/local/bin").mkdir(parents=True)
    (host / "root" / "usr/local/bin/k3s").write_text("#!/bin/sh\n", encoding="utf-8")
    (host / "root" / "usr/local/bin/k3s").chmod(0o755)


def bootstrap(host: Path, *arguments: str) -> Run:
    bash = shutil.which("bash")
    assert bash, "bash runs the bootstrap"
    calls = host / "calls.log"
    calls.write_text("", encoding="utf-8")
    environment = {
        "PATH": str(host / "bin"),
        "HOME": str(host),
        "KUBECONFIG": str(host / "kubeconfig"),
        "CALLS": str(calls),
        "RENDERED_FILE": str(host / "rendered.yaml"),
        "K3S_VERSION": pinned_version(),
    }
    ran = subprocess.run(
        [bash, str(SCRIPT), *arguments], env=environment, capture_output=True, text=True, check=False, timeout=60
    )
    return Run(ran.returncode, ran.stdout, ran.stderr, calls.read_text(encoding="utf-8"))


def dry_run(host: Path, *extra: str) -> Run:
    return bootstrap(
        host,
        "--dry-run",
        "--root",
        str(host / "root"),
        "--image",
        IMAGE,
        "--secrets-dir",
        str(host / "secrets"),
        "--instance-dir",
        str(host / "instance"),
        *extra,
    )


@pytest.mark.parametrize("left_out", ["--image", "--secrets-dir", "--instance-dir"])
def test_a_missing_input_is_refused_before_any_command_runs(host: Path, left_out: str) -> None:
    stub(host, FRESH_HOST)
    given = {"--image": IMAGE, "--secrets-dir": str(host / "secrets"), "--instance-dir": str(host / "instance")}
    del given[left_out]

    ran = bootstrap(host, "--dry-run", *(word for pair in given.items() for word in pair))

    assert (ran.status, ran.calls) == (EX_USAGE, "")
    assert f"missing input: {left_out}" in ran.err


def test_the_dry_run_on_a_fresh_host_plans_every_step_in_order_and_changes_nothing(host: Path) -> None:
    stub(host, FRESH_HOST)

    ran = dry_run(host)

    assert ran.status == 0, ran.err
    assert ran.planned == [
        "write /etc/modules-load.d/teatree-k3s.conf",
        "load the module br_netfilter",
        "set the sysctl net.bridge.bridge-nf-call-iptables to 1 (now '')",
        "set the sysctl net.bridge.bridge-nf-call-ip6tables to 1 (now '')",
        "set the sysctl fs.inotify.max_user_instances to 512 (now '')",
        "write /etc/sysctl.d/90-teatree-k3s.conf",
        "write /etc/rancher/k3s/config.yaml",
        f"download the k3s installer of {pinned_version()} and record its checksum",
        f"install k3s {pinned_version()}, verify the binary against sha256sum-amd64.txt of the release, then start it",
        "copy the cluster's kubeconfig to /root/.kube/k3s.yaml (mode 0600)",
        f"pull {IMAGE}",
        "create the namespace teatree",
        f"create the Secret {FACTORY_SECRETS} from 1 files",
        f"create the empty Secret {PERSONAL}",
        f"create the empty Secret {SET_UP_SECRETS}",
        "apply the network policies",
        "apply the configuration",
        "apply the workloads",
    ]
    assert "ufw allow from 10.42.0.0/16 to any port 6443 proto tcp" in ran.out
    assert "kubectl port-forward -n teatree service/admin 8000:8000" in ran.out
    assert {line.split()[0] for line in ran.calls.splitlines()} <= {
        "uname",
        "id",
        "free",
        "df",
        "kubectl",
        "systemctl",
        "sysctl",
        "iptables",
        "iptables-legacy-save",
        "ss",
        "ufw",
    }
    assert [line for line in ran.calls.splitlines() if line.startswith("kubectl")] == [
        f"kubectl kustomize {host / 'instance'}"
    ]


def test_a_fresh_host_without_kubectl_plans_the_instance_steps_it_cannot_render_yet(host: Path) -> None:
    stub(host, FRESH_HOST)
    (host / "bin" / "kubectl").unlink()

    ran = dry_run(host)

    assert ran.status == 0, ran.err
    assert ran.planned[-1].startswith("render the instance with the kubectl of k3s")
    assert ran.out.splitlines()[-1] == "bootstrap: done"


def test_the_same_inputs_print_the_same_plan(host: Path) -> None:
    stub(host, FRESH_HOST)

    assert dry_run(host) == dry_run(host)


def test_on_a_host_a_run_already_set_up_nothing_is_planned(host: Path) -> None:
    set_up(host)

    ran = dry_run(host)

    assert ran.status == 0, ran.err
    assert ran.planned == []
    assert "the configuration: unchanged" in ran.out
    assert f"Secret {PERSONAL}: present" in ran.out


def test_a_new_node_label_or_swap_setting_rewrites_the_configuration_and_restarts_k3s(host: Path) -> None:
    set_up(host)

    ran = dry_run(host, "--allow-swap", "--node-label", "teatree/role=all")

    assert ran.planned == ["write /etc/rancher/k3s/config.yaml", "restart k3s to read its new configuration"]


@pytest.mark.parametrize("prepare", [lambda host: stub(host, FRESH_HOST), set_up])
def test_no_secret_value_reaches_the_output_or_a_command_line(host: Path, prepare: Callable[[Path], None]) -> None:
    prepare(host)

    ran = dry_run(host)

    assert f"secrets: {SECRET_ID} ({len(SENTINEL)} bytes)" in ran.out
    assert SENTINEL not in ran.out + ran.err + ran.calls


def test_an_instance_that_runs_another_image_is_refused_before_it_is_applied(host: Path) -> None:
    stub(host, FRESH_HOST)
    (host / "rendered.yaml").write_text(rendered("teatree"), encoding="utf-8")

    ran = dry_run(host)

    assert ran.status == EX_DATAERR
    assert f"every container must run {IMAGE}" in ran.err


def test_a_host_tree_other_than_root_is_only_read_in_a_dry_run(host: Path) -> None:
    stub(host, FRESH_HOST)

    ran = bootstrap(
        host, "--root", str(host / "root"), "--uninstall", "--yes", "--instance-dir", str(host / "instance")
    )

    assert (ran.status, ran.calls) == (EX_USAGE, "")


def test_an_uninstall_without_yes_is_a_plan_that_keeps_a_k3s_it_did_not_install(host: Path) -> None:
    set_up(host)
    (host / "root" / "var/lib/teatree-bootstrap/k3s-installed").unlink()

    ran = bootstrap(host, "--uninstall", "--root", str(host / "root"), "--instance-dir", str(host / "instance"))

    assert ran.status == 0, ran.err
    assert "delete the namespace teatree" in ran.planned
    assert "k3s: not installed by this script; left in place" in ran.out
    assert not any("remove k3s" in step for step in ran.planned)


def test_the_k3s_release_is_pinned_once_in_the_tree() -> None:
    spelled = [
        path
        for path in tracked_files()
        if (REPO / path).is_file() and K3S_RELEASE.search((REPO / path).read_text(encoding="utf-8", errors="replace"))
    ]

    assert spelled == [SINGLE_NODE_BOOTSTRAP]
    assert len(K3S_RELEASE.findall(SCRIPT.read_text(encoding="utf-8"))) == 1


def test_the_secret_names_are_the_ones_the_manifests_mount() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    assert f'FACTORY_SECRETS_NAME="{FACTORY_SECRETS}"' in text
    assert f'PERSONAL_SECRETS_PREFIX="{PERSONAL_SECRETS_PREFIX}"' in text
    assert f'SET_UP_SECRETS_NAME="{SET_UP_SECRETS}"' in text


def test_the_cluster_s_database_gets_its_password_and_url_planned_before_the_instance_secret(host: Path) -> None:
    stub(host, FRESH_HOST)
    with_the_database(host)

    ran = dry_run(host)

    assert ran.status == 0, ran.err
    namespace = ran.planned.index("create the namespace teatree")
    assert ran.planned[namespace + 1 : namespace + 5] == [
        f"write the control database's password and URL under /{DATABASE_STATE} (mode 0600)",
        f"create the Secret {DATABASE_SECRET} from that password",
        f"add {MOUNTED_URL_ID}, the cluster's database server, to the Secret {FACTORY_SECRETS}",
        f"create the Secret {FACTORY_SECRETS} from 1 files",
    ]


def test_on_a_host_whose_database_secrets_exist_nothing_is_planned_and_no_password_is_shown(host: Path) -> None:
    set_up(host)
    with_the_database_set_up(host)

    ran = dry_run(host)

    assert ran.status == 0, ran.err
    assert ran.planned == []
    assert f"the Secret {DATABASE_SECRET}: unchanged" in ran.out
    assert "--from-file=password=" in ran.calls
    assert PASSWORD_SENTINEL not in ran.out + ran.err + ran.calls


def test_the_database_server_is_the_one_image_besides_the_instance_s(host: Path) -> None:
    stub(host, FRESH_HOST)
    (host / "rendered.yaml").write_text(
        rendered_with_the_database(IMAGE).replace(DATABASE_IMAGE, "postgres:16"), encoding="utf-8"
    )

    ran = dry_run(host)

    assert ran.status == EX_DATAERR
    assert "postgres:16" in ran.err


def test_without_the_database_component_or_a_url_the_operator_is_warned(host: Path) -> None:
    stub(host, FRESH_HOST)

    ran = dry_run(host)

    assert f"secrets: no {MOUNTED_URL_ID}" in ran.err


def test_the_database_names_are_the_ones_the_component_and_the_code_use() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    component = (REPO / POSTGRES_COMPONENT_DIR / "postgres.yaml").read_text(encoding="utf-8")

    assert f'DATABASE_IMAGE="{DATABASE_IMAGE}"' in text
    assert f'DATABASE_URL_ID="{MOUNTED_URL_ID}"' in text
    assert f'DATABASE_SECRET_NAME="{DATABASE_SECRET}"' in text
    assert f"name: {DATABASE_SECRET}" in component


def test_on_one_node_the_api_server_s_one_endpoint_replaces_the_placeholder(host: Path) -> None:
    set_up(host)
    answering_endpoints(host, f"{API_SERVER}|{API_SERVER_PORT}")
    reaching_the_api_server(host, API_SERVER_PLACEHOLDER)

    ran = dry_run(host)

    assert ran.status == 0, ran.err
    assert f"the API server's address: {API_SERVER}/32" in ran.out
    assert "the API server's endpoint" not in ran.err


@pytest.mark.parametrize(
    "endpoint",
    [f"{API_SERVER} 203.0.113.8|{API_SERVER_PORT}", f"{API_SERVER}|443", "|"],
    ids=["two-addresses", "another-port", "no-endpoint"],
)
def test_an_endpoint_that_is_not_one_address_on_the_api_port_leaves_the_placeholder_and_warns(
    host: Path, endpoint: str
) -> None:
    set_up(host)
    answering_endpoints(host, endpoint)
    reaching_the_api_server(host, API_SERVER_PLACEHOLDER)

    ran = dry_run(host)

    assert ran.status == 0, ran.err
    assert "reach no API server until the instance names its address" in ran.err
    assert "the API server's address:" not in ran.out


def test_an_address_the_instance_names_is_kept_and_no_endpoint_is_read(host: Path) -> None:
    set_up(host)
    answering_endpoints(host, f"{API_SERVER}|{API_SERVER_PORT}")
    reaching_the_api_server(host, "198.51.100.4/32")

    ran = dry_run(host)

    assert ran.status == 0, ran.err
    assert "get endpoints" not in ran.calls
    assert "the API server's address" not in ran.out
    assert "the API server's endpoint" not in ran.err


def test_the_api_server_values_are_the_ones_the_code_uses() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    assert f'API_SERVER_PLACEHOLDER="{API_SERVER_PLACEHOLDER}"' in text
    assert f"API_SERVER_PORT={API_SERVER_PORT}" in text


RUN_POD_TEMPLATE = REPO / KUBERNETES_DIR / "base/podtemplate-agent-run.yaml"


def test_the_run_pod_request_matches_the_template() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    template = yaml.safe_load(RUN_POD_TEMPLATE.read_text(encoding="utf-8"))
    request = template["template"]["spec"]["containers"][0]["resources"]["requests"]["memory"]

    assert request == "1Gi"
    assert "RUN_POD_REQUEST_MB=1024" in text


LARGE_CONFIG = 'data:\n  FACTORY_LARGE_RUN_PHASES: "e2e"\nkind: ConfigMap\n'
LARGE_SIZE = """---
apiVersion: v1
kind: PodTemplate
metadata:
  annotations:
    teatree/large-run-cpu: "2"
    teatree/large-run-memory: 12Gi
  name: agent-run
  namespace: teatree
"""


@pytest.mark.parametrize(
    ("memory", "size", "line"),
    [
        (31000, LARGE_SIZE, "one large run reserves 12288 MB"),
        (8000, LARGE_SIZE, "WARN one large run reserves 12288 MB but only 3904 MB remain"),
        (31000, "", "WARN large phases need a declared teatree/large-run-memory"),
        (4608, LARGE_SIZE, "WARN one run requests 1024 MB but only 512 MB remain"),
    ],
    ids=["room-for-a-build", "build-too-large", "no-size-declared", "ordinary-run-too-large"],
)
def test_bootstrap_reports_whether_one_run_fits_without_a_concurrency_setting(
    host: Path, memory: int, size: str, line: str
) -> None:
    stub(host, {**FRESH_HOST, "free": f"echo 'Mem: {memory} 0 0'"})
    instance = rendered(IMAGE).replace("kind: ConfigMap\n", LARGE_CONFIG, 1) + size
    (host / "rendered.yaml").write_text(instance, encoding="utf-8")

    ran = dry_run(host)

    assert ran.status == 0, ran.err
    assert "run pods: measured admission" in ran.out
    assert line in ran.out + ran.err
