"""Where transcripts live, and the one listing of them the dream pass and both sweeps share.

Every file carries the session it belongs to, so an age rule can measure the whole session's
last activity rather than one file's: a long-running session keeps its old sub-agent files.
Curated memory is never listed and a symlink is never followed or listed. A run pod's store
folder is one conversation, so all of it is one session, and the dream pass never reads it.
"""

import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

#: Both roots task-output transcripts land under; the split is temporal residue.
TASK_OUTPUT_TMP_BASES: tuple[str, ...] = ("/tmp", "/var/tmp")  # noqa: S108 — fixed agent-controlled paths
SESSION_DIR = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
#: Where the worker mounts the store whose one conversation folder each run pod mounts as its CLI's projects folder.
RUN_SESSIONS_DIR = Path("/run/factory-agent-sessions")


class TranscriptKind(StrEnum):
    MAIN = "main"
    SUBAGENT = "subagent"
    TASK_OUTPUT = "task_output"
    SESSION_FILE = "session_file"
    RUN_CONVERSATION = "run_conversation"


#: The kinds the dream pass reads; every other listed file can only expire.
DREAMABLE_KINDS: frozenset[TranscriptKind] = frozenset(
    {TranscriptKind.MAIN, TranscriptKind.SUBAGENT, TranscriptKind.TASK_OUTPUT}
)


class TranscriptRoot(StrEnum):
    """The root a file was listed under; with the relative path it is a cursor's key, so a moved HOME keeps it."""

    PROJECTS = "claude-projects"
    TASK_OUTPUT = "claude-task-output"
    RUN_SESSIONS = "claude-run-sessions"


def default_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def default_task_output_roots() -> list[Path]:
    uid = os.geteuid()
    roots: dict[Path, Path] = {}
    for base in TASK_OUTPUT_TMP_BASES:
        candidate = Path(base) / f"claude-{uid}"
        if candidate.is_dir():
            roots.setdefault(candidate.resolve(), candidate)
    return list(roots.values())


@dataclass(frozen=True, slots=True)
class TranscriptRoots:
    """Where transcripts live: Claude project sessions, task outputs and, where mounted, the run pods' store."""

    projects_dir: Path
    task_output_roots: tuple[Path, ...] = ()
    run_sessions_dir: Path | None = None

    @classmethod
    def default(cls) -> "TranscriptRoots":
        return cls(
            projects_dir=default_projects_dir(),
            task_output_roots=tuple(default_task_output_roots()),
            run_sessions_dir=RUN_SESSIONS_DIR if RUN_SESSIONS_DIR.is_dir() else None,
        )


@dataclass(frozen=True, slots=True)
class TranscriptFile:
    """One listed file: where it is, which session it belongs to, and what its stat said."""

    path: Path
    kind: TranscriptKind
    root: TranscriptRoot
    relative: str
    session: str
    mtime: float
    size: int
    inode: int

    @property
    def dreamable(self) -> bool:
        return self.kind in DREAMABLE_KINDS

    @property
    def conversation(self) -> str:
        """The session id a resume names: a run store folder's name, else the session's own id."""
        return self.session.rpartition("/")[2]


@dataclass(frozen=True, slots=True)
class _Candidate:
    path: Path
    kind: TranscriptKind
    root: TranscriptRoot
    base: Path
    session: str


def _real_dirs(parent: Path) -> Iterator[Path]:
    try:
        entries = sorted(parent.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            yield entry


def _project_candidates(projects_dir: Path) -> Iterator[_Candidate]:
    root = TranscriptRoot.PROJECTS
    if projects_dir.is_symlink():  # a root that points elsewhere lists files outside it
        return
    for project in _real_dirs(projects_dir):
        for path in sorted(project.glob("*.jsonl")):
            yield _Candidate(path, TranscriptKind.MAIN, root, projects_dir, f"{project.name}/{path.stem}")
        for session in _real_dirs(project):
            if not SESSION_DIR.match(session.name):
                continue
            key = f"{project.name}/{session.name}"
            for path in sorted(session.rglob("*")):
                is_subagent = path.parent == session / "subagents" and path.match("agent-*.jsonl")
                kind = TranscriptKind.SUBAGENT if is_subagent else TranscriptKind.SESSION_FILE
                yield _Candidate(path, kind, root, projects_dir, key)


def _task_output_candidates(task_root: Path) -> Iterator[_Candidate]:
    """``<root>/<project>/<session>/tasks/*.output``, walked through real directories only.

    A glob would follow a symlinked project, session or ``tasks`` directory and list files outside the root.
    """
    if task_root.is_symlink():
        return
    for project in _real_dirs(task_root):
        for session in _real_dirs(project):
            tasks = session / "tasks"
            if tasks.is_symlink() or not tasks.is_dir():
                continue
            for path in sorted(tasks.glob("*.output")):
                key = f"{project.name}/{session.name}"
                yield _Candidate(path, TranscriptKind.TASK_OUTPUT, TranscriptRoot.TASK_OUTPUT, task_root, key)


def _run_session_candidates(run_sessions_dir: Path) -> Iterator[_Candidate]:
    if run_sessions_dir.is_symlink():
        return
    for conversation in _real_dirs(run_sessions_dir):
        for path in sorted(conversation.rglob("*")):
            yield _Candidate(
                path, TranscriptKind.RUN_CONVERSATION, TranscriptRoot.RUN_SESSIONS, run_sessions_dir, conversation.name
            )


def contained(path: Path, base: Path) -> bool:
    """Whether *base* and every component of *path* below it are real directories (the file itself no symlink)."""
    if base.is_symlink():
        return False
    try:
        parts = path.relative_to(base).parts
    except ValueError:
        return False
    current = base
    for part in parts:
        current /= part
        try:
            if stat.S_ISLNK(current.lstat().st_mode):
                return False
        except OSError:
            return False
    return True


def _candidates(roots: TranscriptRoots) -> Iterator[_Candidate]:
    yield from _project_candidates(roots.projects_dir)
    for task_root in roots.task_output_roots:
        yield from _task_output_candidates(task_root)
    if roots.run_sessions_dir is not None:
        yield from _run_session_candidates(roots.run_sessions_dir)


def session_files_now(roots: TranscriptRoots, root: TranscriptRoot, session: str) -> list[Path]:
    """Every file the session *session* listed under *root* holds right now, created since a census included.

    Its main transcript, everything under its session directory, and its task outputs in every task-output root,
    or everything in its run store folder, walked through real directories only.
    """
    if root is TranscriptRoot.RUN_SESSIONS:
        return _run_conversation_files(roots.run_sessions_dir, session)
    project_name, _, session_name = session.partition("/")
    found: list[Path] = []
    project = roots.projects_dir / project_name
    if not roots.projects_dir.is_symlink() and project.is_dir() and not project.is_symlink():
        found.append(project / f"{session_name}.jsonl")
        session_dir = project / session_name
        if session_dir.is_dir() and not session_dir.is_symlink():
            found.extend(session_dir.rglob("*"))
    for task_root in roots.task_output_roots:
        tasks = task_root / project_name / session_name / "tasks"
        if task_root.is_symlink() or not contained(tasks, task_root) or not tasks.is_dir():
            continue
        found.extend(tasks.glob("*.output"))
    return [path for path in found if _regular_file(path)]


def _run_conversation_files(run_sessions_dir: Path | None, conversation: str) -> list[Path]:
    if run_sessions_dir is None:
        return []
    folder = run_sessions_dir / conversation
    if not contained(folder, run_sessions_dir) or not folder.is_dir():
        return []
    return [path for path in folder.rglob("*") if _regular_file(path)]


def _regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def transcript_files(roots: TranscriptRoots) -> Iterator[TranscriptFile]:
    """Every transcript and session file under *roots*, each stat'ed once."""
    for candidate in _candidates(roots):
        try:
            st = candidate.path.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        yield TranscriptFile(
            path=candidate.path,
            kind=candidate.kind,
            root=candidate.root,
            relative=str(candidate.path.relative_to(candidate.base)),
            session=candidate.session,
            mtime=st.st_mtime,
            size=st.st_size,
            inode=st.st_ino,
        )


__all__ = [
    "DREAMABLE_KINDS",
    "RUN_SESSIONS_DIR",
    "SESSION_DIR",
    "TASK_OUTPUT_TMP_BASES",
    "TranscriptFile",
    "TranscriptKind",
    "TranscriptRoot",
    "TranscriptRoots",
    "contained",
    "default_projects_dir",
    "default_task_output_roots",
    "session_files_now",
    "transcript_files",
]
