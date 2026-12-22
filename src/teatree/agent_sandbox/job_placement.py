"""A run placed in a Job of its own: started for the run on the run's own folder, deleted when the run ends."""

import logging
import os
import socket
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from teatree.agent_sandbox import cgroup_memory, trust
from teatree.agent_sandbox.demand import run_sockets_root
from teatree.agent_sandbox.kube_api import (
    PODS,
    TEMPLATE_NAME,
    WORKER_POD_SETTING,
    Document,
    KubeApi,
    KubeApiError,
    document_at,
    entries_at,
    text_at,
)
from teatree.agent_sandbox.output_tail import OutputTail
from teatree.agent_sandbox.own_places import READS_SETTING, OwnPlaces
from teatree.agent_sandbox.placement import (
    IMMEDIATELY,
    INSTANCE_SETTING,
    LEASE_PREFIX,
    SESSION_SETTING,
    TIMED_OUT_STATUS,
    CaptureLimits,
    NoIdleSlotError,
    RunLostError,
    RunRefusedError,
    RunRequest,
    RunTerms,
    RunTimedOutError,
    Seat,
    SlotLostMidRunError,
    exit_status_of,
    greeted,
    hand_over,
    request_of,
)
from teatree.agent_sandbox.run_directories import new_run_name, run_directory, sweep_finished
from teatree.agent_sandbox.runner import RUN_NAME_SETTING, SOCKET_NAME
from teatree.utils.git_containment.keying import DEFAULT_CWD_ROOT, checkouts_root
from teatree.utils.git_worktree import keep_all_registered

logger = logging.getLogger(__name__)

RUN_LABEL = "teatree/agent-run"
LEASE_LABEL = "teatree/run-lease"
INSTANCE_LABEL = "teatree/instance"
NODE_LABEL = "kubernetes.io/hostname"
LEASE_OWNER_ANNOTATION = "teatree/run-lease-owner"
JOB_NAME_LABEL = "batch.kubernetes.io/job-name"
FINISHED_TTL_SECONDS = 300
POLL_SECONDS = 0.2
JOBS = "/apis/batch/v1/namespaces/{namespace}/jobs"
TEMPLATE = f"/api/v1/namespaces/{{namespace}}/podtemplates/{TEMPLATE_NAME}"
LOST_REASONS = frozenset({"Evicted", "Preempting", "DeadlineExceeded", "NodeShutdown", "Terminated"})
#: The pod template's own annotations naming a large run's size: its CPU request, its memory request and limit, and
#: its disk limit; its disk request stays the template container's own.
LARGE_CPU_ANNOTATION = "teatree/large-run-cpu"
LARGE_MEMORY_ANNOTATION = "teatree/large-run-memory"
LARGE_STORAGE_ANNOTATION = "teatree/large-run-ephemeral-storage"
LARGE_SIZE_ANNOTATIONS = (LARGE_CPU_ANNOTATION, LARGE_MEMORY_ANNOTATION, LARGE_STORAGE_ANNOTATION)
STORAGE = "ephemeral-storage"


def _refusal_in(spec: object) -> str:
    for volume in entries_at(spec, "volumes"):
        sources = [source for source in entries_at(volume, "projected", "sources") if isinstance(source, dict)]
        kinds = {*(volume if isinstance(volume, dict) else ()), *(kind for source in sources for kind in source)}
        if kinds & {"secret", "serviceAccountToken"}:
            return f"the {TEMPLATE_NAME} pod template mounts {text_at(volume, 'name')!r} from a secret or a token"
    for container in [*entries_at(spec, "containers"), *entries_at(spec, "initContainers")]:
        secret_vars = [
            text_at(var, "name")
            for var in entries_at(container, "env")
            if document_at(var, "valueFrom", "secretKeyRef")
        ]
        if secret_vars or any(document_at(source, "secretRef") for source in entries_at(container, "envFrom")):
            names = ", ".join(secret_vars) or "envFrom"
            return f"the {TEMPLATE_NAME} pod template sets {names} in {text_at(container, 'name')!r} from a secret"
    return ""


def _with_its_own(spec: dict, env: Mapping[str, str], mounts: Sequence[Mapping[str, object]]) -> dict:
    """*spec* with the run's own *env* and its own parts of the workspace in each container."""
    added = [{"name": name, "value": value} for name, value in env.items()]
    containers = [
        {
            **container,
            "env": [*entries_at(container, "env"), *added],
            "volumeMounts": [*entries_at(container, "volumeMounts"), *mounts],
        }
        if isinstance(container, dict)
        else container
        for container in entries_at(spec, "containers")
    ]
    return {**spec, "containers": containers}


def _large_resources(pod_template: object, container: object) -> dict[str, dict[str, str]]:
    """A large run's resources, as the pod template declares them; its memory is reserved whole, never overcommitted."""
    cpu, memory, storage = (text_at(pod_template, "metadata", "annotations", key) for key in LARGE_SIZE_ANNOTATIONS)
    if not (cpu and memory and storage):
        msg = (
            f"a large run's place needs the {TEMPLATE_NAME} pod template to declare its size in the "
            f"{', '.join(LARGE_SIZE_ANNOTATIONS)} annotations"
        )
        raise RunRefusedError(msg)
    if not (scratch := text_at(container, "resources", "requests", STORAGE)):
        msg = f"a large run keeps the {TEMPLATE_NAME} pod template's {STORAGE} request, and its container names none"
        raise RunRefusedError(msg)
    return {
        "requests": {"cpu": cpu, "memory": memory, STORAGE: scratch},
        "limits": {"memory": memory, STORAGE: storage},
    }


def _sized_for_a_large_place(spec: dict, pod_template: object) -> dict:
    containers = [
        {**container, "resources": _large_resources(pod_template, container)}
        if isinstance(container, dict)
        else container
        for container in entries_at(spec, "containers")
    ]
    return {**spec, "containers": containers}


def lost_because(pod: object) -> str:
    """Identify pod disruption or a current memory kill of the run container for retry and reporting."""
    if (reason := text_at(pod, "status", "reason")) in LOST_REASONS:
        return reason
    for condition in entries_at(pod, "status", "conditions"):
        if text_at(condition, "type") == "DisruptionTarget" and text_at(condition, "status") == "True":
            return text_at(condition, "reason") or "DisruptionTarget"
    statuses = entries_at(pod, "status", "containerStatuses")
    only_container = len(statuses) == 1 and len(entries_at(pod, "spec", "containers")) <= 1
    for container in statuses:
        if (only_container or text_at(container, "name") == TEMPLATE_NAME) and (
            text_at(container, "state", "terminated", "reason") == "OOMKilled"
        ):
            return "OOMKilled"
    return ""


@dataclass(frozen=True, slots=True)
class JobPlacement:
    root: Path
    private_key: Path
    api: KubeApi | None
    seat: Seat | None
    unreachable: str = ""
    instance: str = ""
    node: str = ""
    #: The next run's name when its caller reads the run's folder afterwards; else each run is named here.
    run_name: str = ""
    session: str = ""
    workspaces: Path = Path(DEFAULT_CWD_ROOT)
    reads: tuple[Path, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "JobPlacement":
        try:
            api, unreachable = KubeApi.in_cluster(env), ""
        except KubeApiError as exc:
            api, unreachable = None, str(exc)
        seat, instance = Seat.from_env(env), env.get(INSTANCE_SETTING, "")
        node = env.get(WORKER_POD_SETTING) or env.get("HOSTNAME", "")
        private_key, session = trust.TrustKeys.from_env(env).private, env.get(SESSION_SETTING, "")
        root = run_sockets_root(env)
        reads = tuple(Path(path).resolve() for path in env.get(READS_SETTING, "").split(os.pathsep) if path)
        return cls(
            root,
            private_key,
            api,
            seat,
            unreachable,
            instance,
            node,
            session=session,
            workspaces=checkouts_root(env),
            reads=reads,
        )

    def _call(
        self, method: str, path: str, *, body: Document | None = None, query: Mapping[str, str] | None = None
    ) -> Document:
        if self.api is None:
            raise KubeApiError(self.unreachable)
        return self.api.call(method, path, body=body, query=query)

    def reap_orphans(self, seat_holders: Callable[[], Mapping[str, str]]) -> None:
        for left in sweep_finished(self.root):
            logger.warning("a finished run's folder was not removed: %s", left)
        if not self.instance:
            logger.warning("the agent runs' Jobs are not reconciled: this worker names no instance")
            return
        try:
            selector = f"{RUN_LABEL}=true,{INSTANCE_LABEL}={self.instance}"
            jobs = entries_at(self._call("GET", JOBS, query={"labelSelector": selector}), "items")
            holders = seat_holders()
            for job in jobs:
                seat = f"{LEASE_PREFIX}{text_at(job, 'metadata', 'labels', LEASE_LABEL)}"
                if holders.get(seat) != text_at(job, "metadata", "annotations", LEASE_OWNER_ANNOTATION):
                    self._delete(text_at(job, "metadata", "name"))
        except KubeApiError as exc:
            logger.warning("the agent runs' Jobs could not be reconciled: %s", exc)

    def run(
        self, target: str, argv: Sequence[str], *, env: Mapping[str, str], cwd: Path, terms: RunTerms = IMMEDIATELY
    ) -> int:
        if self.seat is None:
            msg = "a run placed in a Job needs the seat the worker promised it, and this one carries none"
            raise RunRefusedError(msg)
        name = self.run_name or new_run_name()
        request = request_of(target, argv, env, cwd)
        directory = run_directory(self.root, name)
        try:
            self._start(self.seat, name, cwd)
        except KubeApiError as exc:
            raise NoIdleSlotError.under(self.root, because=str(exc)) from exc
        try:
            return self._run_in(name, directory, request, terms)
        finally:
            self._delete(name)

    def capture(
        self,
        target: str,
        argv: Sequence[str],
        *,
        cwd: Path,
        limits: CaptureLimits,
        env: Mapping[str, str] | None = None,
    ) -> tuple[int, str]:
        read_end, write_end = os.pipe()
        tail = OutputTail(read_end, limits.tail_bytes)
        try:
            with Path(os.devnull).open("rb") as nothing:
                terms = RunTerms(limits.wait_seconds, (nothing.fileno(), write_end, write_end), limits.run_seconds)
                try:
                    status = self.run(target, argv, env=env or {}, cwd=cwd, terms=terms)
                except RunTimedOutError:
                    status = TIMED_OUT_STATUS
        finally:
            os.close(write_end)
            output = tail.finish()
        return status, output

    def _start(self, seat: Seat, name: str, cwd: Path) -> None:
        self._call("POST", JOBS, body=self.job(seat, name, cwd))

    def job(self, seat: Seat, name: str, cwd: Path) -> Document:
        """The Job of a run in *cwd* on *seat* named *name*: the pod template plus what admission admits."""
        pod_template = self._call("GET", TEMPLATE)
        template = document_at(pod_template, "template")
        spec, metadata, labels = (
            document_at(template, *keys) for keys in (("spec",), ("metadata",), ("metadata", "labels"))
        )
        if refusal := _refusal_in(spec):
            raise RunRefusedError(refusal)
        if not (isinstance(spec, dict) and isinstance(metadata, dict) and isinstance(labels, dict)):
            msg = f"the {TEMPLATE_NAME} pod template has no spec, metadata or labels"
            raise RunRefusedError(msg)
        run_labels = {
            RUN_LABEL: "true",
            LEASE_LABEL: seat.number,
            **({INSTANCE_LABEL: self.instance} if self.instance else {}),
        }
        pod_labels = {**labels, **run_labels}
        sized = _sized_for_a_large_place(spec, pod_template) if seat.large else spec
        env = {RUN_NAME_SETTING: name, SESSION_SETTING: self.session or name, **seat.as_env()}
        places = OwnPlaces(self.workspaces.resolve(), cwd.resolve(), self.reads)
        for clone in places.clones_handed_over():
            keep_all_registered(str(clone))
        run_spec = {
            **_with_its_own(sized, env, places.mounts()),
            "nodeSelector": {**(document_at(spec, "nodeSelector") or {}), NODE_LABEL: self._worker_node()},
        }
        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": name,
                "labels": run_labels,
                "annotations": {LEASE_OWNER_ANNOTATION: seat.owner},
            },
            "spec": {
                "backoffLimit": 0,
                "ttlSecondsAfterFinished": FINISHED_TTL_SECONDS,
                "activeDeadlineSeconds": seat.seconds,
                "template": {
                    "metadata": {**metadata, "labels": pod_labels},
                    "spec": {**run_spec, "restartPolicy": "Never", "automountServiceAccountToken": False},
                },
            },
        }

    def _worker_node(self) -> str:
        """The node this worker's own pod runs on, so the run's pod lands beside its runner socket's folder."""
        if not self.node:
            msg = "the run cannot be kept on the worker's node: this worker does not know its own pod name"
            raise RunRefusedError(msg)
        if not (node := text_at(self._call("GET", f"{PODS}/{self.node}"), "spec", "nodeName")):
            msg = f"the run cannot be kept on the worker's node: its pod {self.node} names no node"
            raise RunRefusedError(msg)
        return node

    def _run_in(self, name: str, directory: Path, request: RunRequest, terms: RunTerms) -> int:
        conn, nonce = self._await_runner(name, directory, terms.wait_seconds)
        with conn:
            try:
                hand_over(conn, nonce, self.private_key, request, terms)
            except (OSError, RunRefusedError) as exc:
                if lost := self._lost(name):
                    raise NoIdleSlotError.under(self.root, because=f"the run's pod {name} was {lost}") from exc
                raise RunRefusedError(str(exc)) from exc
            try:
                status = exit_status_of(conn, terms.run_seconds)
            except (OSError, RunRefusedError, RunLostError) as exc:
                held = cgroup_memory.note(directory)
                if lost := self._lost(name):
                    because = f"the run's pod {name} was {lost}{held}"
                    raise SlotLostMidRunError.under(self.root, because=because) from exc
                if isinstance(exc, RunRefusedError):
                    raise
                msg = f"runner lost in pod {name} (container restarted?): {exc}{held}"
                raise RunLostError(msg) from exc
            if held := cgroup_memory.note(directory):
                logger.info("pod %s exited %d%s", name, status, held)
            return status

    def _await_runner(self, name: str, directory: Path, wait_seconds: float) -> tuple[socket.socket, bytes]:
        deadline = time.monotonic() + wait_seconds
        socket_path = directory / SOCKET_NAME
        while True:
            if answered := greeted(socket_path, run=name):
                return answered
            if time.monotonic() >= deadline:
                raise NoIdleSlotError.under(
                    self.root,
                    waited=wait_seconds,
                    because=f"the run's pod {name} is not listening: {self._state(name)}",
                )
            time.sleep(POLL_SECONDS)

    def _pods(self, name: str) -> list[object]:
        return entries_at(self._call("GET", PODS, query={"labelSelector": f"{JOB_NAME_LABEL}={name}"}), "items")

    def _state(self, name: str) -> str:
        try:
            pods = self._pods(name)
        except KubeApiError as exc:
            return str(exc)
        if not pods:
            return "no pod yet"
        pod = pods[0]
        reason = lost_because(pod) or text_at(pod, "status", "reason")
        return " ".join(filter(None, (text_at(pod, "status", "phase"), reason, text_at(pod, "status", "message"))))

    def _lost(self, name: str) -> str:
        try:
            pods = self._pods(name)
        except KubeApiError:
            return ""
        return next((reason for pod in pods if (reason := lost_because(pod))), "" if pods else "gone")

    def _delete(self, name: str) -> None:
        try:
            self._call("DELETE", f"{JOBS}/{name}", query={"propagationPolicy": "Background"})
        except KubeApiError as exc:
            logger.warning("the agent run's Job %s was not deleted: %s", name, exc)
