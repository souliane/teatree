"""A stand-in Kubernetes API: a created Job starts a real runner on the run's own folder, as its pod would."""

import copy
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar, Unpack
from urllib.parse import parse_qs, urlparse

import pytest

from teatree.agent_sandbox import demand, kube_api, protocol
from teatree.agent_sandbox.kube_api import TEMPLATE_NAME, KubeApi
from teatree.agent_sandbox.run_directories import run_directory
from teatree.agent_sandbox.runner import serve_one_run
from teatree.utils.staged_socket import bind_staged
from tests._agent_sandbox_kit import Slot, SlotOptions, idle_slot
from tests._control_plane import CONTROL_PLANE, measured_places

NAMESPACE = "factory"
_VANISHING_POD_SECONDS = 5.0
JOB_NAME_LABEL = "batch.kubernetes.io/job-name"
TEMPLATE = {
    "metadata": {"labels": {"app.kubernetes.io/component": "agent-run"}},
    "spec": {
        "containers": [
            {
                "name": "run",
                "image": "example-factory",
                "volumeMounts": [{"name": "run-folder", "mountPath": "/run/factory-agent-runner"}],
            }
        ],
        "serviceAccountName": "agent-run",
    },
}


@dataclass(slots=True)
class FakeCluster:
    slot: Slot
    jobs: dict[str, dict] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    pod_status: dict[str, object] = field(default_factory=lambda: {"phase": "Running"})
    refuse_with: int | None = None
    worker_node: str | None = "node-a"
    pods: str = "serve"
    template: dict = field(default_factory=lambda: copy.deepcopy(TEMPLATE))
    #: The pod template object's own annotations, where an instance declares a large run's size.
    annotations: dict[str, str] = field(default_factory=dict)
    api: KubeApi | None = None
    vanishing: list[threading.Thread] = field(default_factory=list)

    def run_folder(self, job: dict) -> Path:
        directory = run_directory(self.slot.root, job["metadata"]["name"])
        directory.mkdir(exist_ok=True)
        return directory

    def start_pod(self, job: dict) -> None:
        if self.pods == "serve":
            name = job["metadata"]["name"]
            config = replace(self.slot.config, slot_dir=self.run_folder(job), run_name=name)
            runner = threading.Thread(target=serve_one_run, args=(config, self.slot.environment), daemon=True)
            self.slot.pod_runners.append(runner)
            runner.start()
        elif self.pods == "vanish":
            self.vanishing_pod(job)

    def vanishing_pod(self, job: dict) -> None:
        listener = bind_staged(self.run_folder(job) / "runner.sock", backlog=1)
        listener.settimeout(_VANISHING_POD_SECONDS)

        def answer_then_vanish() -> None:
            with listener:
                try:
                    conn, _address = listener.accept()
                except TimeoutError:
                    return
                with conn:
                    conn.settimeout(_VANISHING_POD_SECONDS)
                    try:
                        protocol.send_frame(
                            conn, {"hello": protocol.HELLO, "nonce": "00", "run": job["metadata"]["name"]}
                        )
                        protocol.close_all(protocol.recv_frame(conn, max_fds=3)[1])
                    except (OSError, protocol.FrameError):
                        return

        self.vanishing.append(threading.Thread(target=answer_then_vanish, daemon=True))
        self.vanishing[-1].start()

    def read(self, path: str, selector: str) -> tuple[int, object]:
        if path == f"/api/v1/namespaces/{NAMESPACE}/podtemplates/{TEMPLATE_NAME}":
            return 200, {
                "kind": "PodTemplate",
                "metadata": {"annotations": self.annotations},
                "template": self.template,
            }
        if path == f"/api/v1/namespaces/{NAMESPACE}/pods":
            return 200, {"items": self.pods_of(selector.removeprefix(f"{JOB_NAME_LABEL}="))}
        if path == f"/api/v1/namespaces/{NAMESPACE}/pods/worker-pod" and self.worker_node is not None:
            return 200, {"spec": {"nodeName": self.worker_node}, "status": {"podIP": "127.0.0.1"}}
        if path == f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs":
            return 200, {"items": [job for name, job in self.jobs.items() if name not in self.deleted]}
        return 404, {"message": f"no {path}"}

    def pods_of(self, job_name: str) -> list[dict]:
        if job_name not in self.jobs or job_name in self.deleted:
            return []
        return [
            {"metadata": {"name": f"{job_name}-pod", "labels": {JOB_NAME_LABEL: job_name}}, "status": self.pod_status}
        ]


class ClusterHandler(BaseHTTPRequestHandler):
    cluster: ClassVar[FakeCluster]

    def log_message(self, *_args: object) -> None:
        return

    def _answer(self, status: int, body: object) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _refused(self) -> bool:
        if self.cluster.refuse_with is None and self.headers.get("Authorization") == "Bearer run-token":
            return False
        self._answer(self.cluster.refuse_with or 401, {"kind": "Status", "message": "jobs.batch is forbidden"})
        return True

    def do_GET(self) -> None:
        if not self._refused():
            url = urlparse(self.path)
            self._answer(*self.cluster.read(url.path, parse_qs(url.query).get("labelSelector", [""])[0]))

    def do_POST(self) -> None:
        if not self._refused():
            job = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.cluster.jobs[job["metadata"]["name"]] = job
            self.cluster.start_pod(job)
            self._answer(201, job)

    def do_DELETE(self) -> None:
        if not self._refused():
            self.cluster.deleted.append(urlparse(self.path).path.rsplit("/", 1)[-1])
            self._answer(200, {"kind": "Status", "status": "Success"})


@contextmanager
def fake_cluster(slot: Slot, token_dir: Path) -> Iterator[FakeCluster]:
    cluster = FakeCluster(slot)
    server = ThreadingHTTPServer(("127.0.0.1", 0), type("Handler", (ClusterHandler,), {"cluster": cluster}))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    token = token_dir / "token"
    token.write_text("run-token\n")
    cluster.api = KubeApi(f"http://127.0.0.1:{server.server_address[1]}", NAMESPACE, token, ca_path=None)
    try:
        yield cluster
    finally:
        server.shutdown()
        server.server_close()
        for pod in cluster.vanishing:
            pod.join(_VANISHING_POD_SECONDS * 2)


@contextmanager
def running_pods(
    token_dir: Path, monkeypatch: pytest.MonkeyPatch, **options: Unpack[SlotOptions]
) -> Iterator[FakeCluster]:
    """The worker's environment for the pod route, with a pod started on the seat's directory for every run."""
    with idle_slot(**options) as slot, fake_cluster(slot, token_dir) as fake:
        monkeypatch.setattr(KubeApi, "in_cluster", classmethod(lambda _cls, _env: fake.api))
        monkeypatch.setattr(kube_api.socket, "gethostname", lambda: "worker-pod")
        for name, value in {
            "HOSTNAME": "worker-pod",
            **CONTROL_PLANE,
            demand.RUN_SOCKETS_DIR_SETTING: str(slot.root),
            "FACTORY_AGENT_TRUST_PRIVATE_KEY": str(slot.keys.private),
            "FACTORY_AGENT_BRIDGE_DIR": str(token_dir / "bridge"),
        }.items():
            monkeypatch.setenv(name, value)
        measured_places(monkeypatch, 1)
        yield fake
