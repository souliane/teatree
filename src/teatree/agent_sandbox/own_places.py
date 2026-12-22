"""The parts of the workspace volume one run's pod mounts: its own ticket's folder and the clone behind its checkouts.

A checkout names its clone in a ``.git`` file the run may write, so the clone counts only when it registered that
checkout itself. The clone is mounted read-only and its git directory writable, since a commit is stored there; the
worker first locks each registration in it, so a prune in the pod keeps the checkouts it cannot see.

A run that starts in a clone cuts its worktrees in that clone's folder below :data:`FROM_A_CLONE`. One that starts in
no folder of the workspace, as the coordinator does, is given none. The admission policy holds every mount to
:data:`OWN_PATH` and never to :data:`SHARED_PATH`.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NotRequired, TypedDict

from teatree.agent_sandbox.placement import RunRefusedError

VOLUME: Final = "workspace"
TICKETS: Final = "t3-workspaces"
#: A folder or file under the volume's workspace, its names without ``..``.
OWN_PATH: Final = "^workspace(/[.]?[A-Za-z0-9_][A-Za-z0-9._~@+=-]*)+$"
#: The folders that hold every ticket's folder.
SHARED_PATH: Final = "^workspace/t3-workspaces(/[^/]+)?$"
#: Where a run that starts in a clone cuts its worktrees, one folder per clone.
FROM_A_CLONE: Final = ".from-clone"
#: The clones a run reads beside where it starts: a plan of several repositories.
READS_SETTING: Final = "FACTORY_AGENT_READS"
_POINTER: Final = "gitdir: "


class VolumeMount(TypedDict):
    name: str
    mountPath: str
    subPath: str
    readOnly: NotRequired[bool]


def _within(path: Path, folders: set[Path]) -> bool:
    return any(path.is_relative_to(folder) for folder in folders)


@dataclass(frozen=True, slots=True)
class OwnPlaces:
    """What a run started in *cwd* is given of the workspace at *root*."""

    root: Path
    cwd: Path
    reads: tuple[Path, ...] = ()

    def mounts(self) -> list[VolumeMount]:
        """The volume mounts, outermost first; a run that starts in no folder of the workspace writes none."""
        writable = self.writable()
        clones = {clone for clone in (*self._clones(), *self._read()) if not _within(clone, writable)}
        writable |= {clone / ".git" for clone in clones if clone not in self._read()}
        return [self._mount(path, read_only=path in clones) for path in sorted(writable | clones)]

    def writable(self) -> set[Path]:
        """Where the run works: its ticket's folder, or its clone and the folder its worktrees are cut in."""
        if self.root not in self.cwd.parents or self._holds_every_ticket():
            return set()
        folder = self._folder()
        if (folder / ".git").is_dir():
            cut_in = self.root / TICKETS / FROM_A_CLONE / folder.name
            cut_in.mkdir(parents=True, exist_ok=True)
            return {folder, cut_in}
        return {folder}

    def clones_handed_over(self) -> set[Path]:
        """The clones whose git directory the run may write, and with it each registration they hold."""
        return {*self._clones(), *(folder for folder in self.writable() if (folder / ".git").is_dir())}

    def _on_the_volume(self, path: Path) -> str:
        """Where *path* lies on the volume, whatever the folder is called that shows the volume's workspace here."""
        return str(Path(VOLUME) / path.relative_to(self.root))

    def _holds_every_ticket(self) -> bool:
        return re.fullmatch(SHARED_PATH, self._on_the_volume(self.cwd)) is not None

    def _read(self) -> set[Path]:
        return {clone for clone in self.reads if self.root in clone.parents and (clone / ".git").is_dir()}

    def _mount(self, path: Path, *, read_only: bool) -> VolumeMount:
        sub_path = self._on_the_volume(path)
        if not re.fullmatch(OWN_PATH, sub_path) or re.fullmatch(SHARED_PATH, sub_path):
            msg = f"a run is given its own ticket's folder, and {path} is not one: start it in its checkout"
            raise RunRefusedError(msg)
        mount: VolumeMount = {"name": VOLUME, "mountPath": str(path), "subPath": sub_path}
        return {**mount, "readOnly": True} if read_only else mount

    def _checkout(self) -> Path | None:
        below = [path for path in (self.cwd, *self.cwd.parents) if self.root in path.parents]
        return next((path for path in below if (path / ".git").exists()), None)

    def _folder(self) -> Path:
        """The ticket's folder for a checkout in one, else the checkout itself, else where the run starts."""
        checkout = self._checkout()
        if checkout is None:
            return self.cwd
        tickets = self.root / TICKETS
        folder = checkout.parent
        # A ticket's folder lies below the folder of its overlay.
        in_a_ticket = folder.is_relative_to(tickets) and len(folder.relative_to(tickets).parts) > 1
        return folder if in_a_ticket else checkout

    def _clones(self) -> Iterator[Path]:
        if not self.writable():
            return
        folder = self._folder()
        inside = folder.iterdir() if folder.is_dir() else ()
        for checkout in {folder, *(path for path in inside if path.is_dir() and not path.is_symlink())}:
            if (clone := self._clone_of(checkout)) is not None:
                yield clone

    def _clone_of(self, checkout: Path) -> Path | None:
        """The clone that registered *checkout* as its worktree, or ``None`` when *checkout* is none of a clone here."""
        pointer = checkout / ".git"
        if pointer.is_symlink() or not pointer.is_file():
            return None
        named = pointer.read_text(encoding="utf-8", errors="replace").strip()
        registration = Path(named.removeprefix(_POINTER)).resolve()
        git_directory = registration.parent.parent
        registered = registration / "gitdir"
        if registration.parent.name != "worktrees" or git_directory.name != ".git" or not registered.is_file():
            return None
        known = Path(registered.read_text(encoding="utf-8", errors="replace").strip())
        registered_here = known.name == ".git" and known.parent.resolve() == checkout.resolve()
        return git_directory.parent if registered_here and self.root in git_directory.parents else None
