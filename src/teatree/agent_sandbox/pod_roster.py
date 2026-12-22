"""The other pods that mount the checkout volume this pod reclaims, each of which owes a process table.

The answer comes from the Kubernetes API on every call, never from a list kept here: a pod the factory adds later is a
peer the moment it mounts the volume. What cannot be compared or read is raised, never answered with a shorter roster.
"""

import os
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import takewhile
from pathlib import Path, PurePosixPath

from teatree.agent_sandbox.kube_api import PODS, KubeApi, document_at, entries_at, text_at
from teatree.config import clone_root, worktree_root
from teatree.core.cleanup.peer_tables import own_pod_name
from teatree.core.runtime_host import KUBERNETES_HOST_VARIABLE

FINISHED_PHASES = frozenset({"Succeeded", "Failed"})
INITIALISED_PHASE = "Running"
SIDECAR_RESTART_POLICY = "Always"


class PeerRosterError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class VolumeMount:
    claim: str
    sub_path: str
    mount_path: Path
    expanded: bool = False

    def overlaps(self, other: "VolumeMount") -> bool:
        """Both show some of the same files; the whole claim (no sub-path) overlaps every sub-path of it."""
        mine, theirs = PurePosixPath(self.sub_path), PurePosixPath(other.sub_path)
        return self.claim == other.claim and (mine == theirs or mine in theirs.parents or theirs in mine.parents)

    def shows_the_same_paths_as(self, other: "VolumeMount") -> bool:
        """Whether a file both show has one path in both pods, the two mounts equal or one a folder of the other."""
        if self.claim != other.claim or self.expanded or other.expanded:
            return False
        inner, outer = sorted((self, other), key=lambda mount: len(PurePosixPath(mount.sub_path).parts), reverse=True)
        folder, sub_path = PurePosixPath(inner.sub_path), PurePosixPath(outer.sub_path)
        return folder.is_relative_to(sub_path) and inner.mount_path == outer.mount_path / folder.relative_to(sub_path)

    def describe(self) -> str:
        where = f"{self.claim}/{self.sub_path} at {self.mount_path}"
        return f"{where} through a subPathExpr" if self.expanded else where


def _volume_mount(claim: str, mount: object) -> VolumeMount:
    mount_path = Path(text_at(mount, "mountPath"))
    if literal := text_at(mount, "subPath"):
        return VolumeMount(claim, literal, mount_path)
    parts = PurePosixPath(text_at(mount, "subPathExpr")).parts
    folders = tuple(takewhile(lambda part: "$(" not in part, parts))
    return VolumeMount(claim, "/".join(folders), mount_path, expanded=len(folders) < len(parts))


def _mounts_of(pod: object, containers: Sequence[object]) -> list[VolumeMount]:
    claims = {
        text_at(volume, "name"): text_at(volume, "persistentVolumeClaim", "claimName")
        for volume in entries_at(pod, "spec", "volumes")
    }
    return [
        _volume_mount(claims[name], mount)
        for container in containers
        for mount in entries_at(container, "volumeMounts")
        if claims.get(name := text_at(mount, "name"))
    ]


def _initialisers(pod: object) -> list[object]:
    return entries_at(pod, "spec", "initContainers")


def _running_containers(pod: object) -> list[object]:
    sidecars = [init for init in _initialisers(pod) if text_at(init, "restartPolicy") == SIDECAR_RESTART_POLICY]
    return [*entries_at(pod, "spec", "containers"), *sidecars]


def _containers_over(pod: object, own: Sequence[VolumeMount]) -> list[object]:
    return [
        container
        for container in _running_containers(pod)
        if any(ours.overlaps(theirs) for theirs in _mounts_of(pod, [container]) for ours in own)
    ]


def _require_one_process_namespace(pod: object, containers: Sequence[object]) -> None:
    if len(containers) > 1 and document_at(pod, "spec", "shareProcessNamespace") is not True:
        names = ", ".join(text_at(container, "name") for container in containers)
        msg = (
            f"pod {text_at(pod, 'metadata', 'name')} runs containers {names} over the checkouts without "
            "shareProcessNamespace, so the one process table its publisher writes cannot cover them all"
        )
        raise PeerRosterError(msg)


def _holds_checkouts(mount: VolumeMount, roots: Sequence[Path]) -> bool:
    path = mount.mount_path
    return any(path == root or path in root.parents or root in path.parents for root in roots)


def _still_initialising_over(pod: object, own: Sequence[VolumeMount]) -> bool:
    if text_at(pod, "status", "phase") == INITIALISED_PHASE:
        return False
    return any(ours.overlaps(theirs) for theirs in _mounts_of(pod, _initialisers(pod)) for ours in own)


def peers_among(api: KubeApi, pod: str, roots: Sequence[Path]) -> tuple[str, ...]:
    """The pods other than *pod* that are not finished and mount any part of what *pod* mounts at *roots*."""
    own_pod = api.call("GET", f"{PODS}/{pod}")
    own = [mount for mount in _mounts_of(own_pod, _running_containers(own_pod)) if _holds_checkouts(mount, roots)]
    if not own:
        msg = f"pod {pod} mounts no persistent volume at {', '.join(map(str, roots))}, so its peers cannot be named"
        raise PeerRosterError(msg)
    _require_one_process_namespace(own_pod, _containers_over(own_pod, own))
    peers: list[str] = []
    for other in entries_at(api.call("GET", PODS), "items"):
        name = text_at(other, "metadata", "name")
        if name == pod or text_at(other, "status", "phase") in FINISHED_PHASES:
            continue
        sharing = _containers_over(other, own)
        _require_one_process_namespace(other, sharing)
        shared = [(ours, theirs) for theirs in _mounts_of(other, sharing) for ours in own if ours.overlaps(theirs)]
        if unequal := next(
            ((ours, theirs) for ours, theirs in shared if not ours.shows_the_same_paths_as(theirs)), None
        ):
            ours, theirs = unequal
            msg = (
                f"pod {name} mounts {theirs.describe()}, and pod {pod} mounts {ours.describe()}, "
                "so the paths its processes hold cannot be compared with this pod's"
            )
            raise PeerRosterError(msg)
        if shared or _still_initialising_over(other, own):
            peers.append(name)
    return tuple(sorted(peers))


def peer_pods() -> tuple[str, ...] | None:
    """The overlay's answer to the process table's roster: ``None`` outside a cluster, where no pod shares anything."""
    if not os.environ.get(KUBERNETES_HOST_VARIABLE):
        return None
    return peers_among(KubeApi.in_cluster(os.environ), own_pod_name(), (clone_root(), worktree_root()))
