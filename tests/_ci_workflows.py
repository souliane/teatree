"""The repository's GitHub workflows as the CI tests read them: jobs, their needs and matrix, and their shell.

A job's text is its own ``run:`` steps plus every repository shell script those steps call, followed recursively, so a
step moved out of the YAML into ``scripts/ci/`` or ``dev/`` is still found by a test that searches the job's text.

Which jobs a kind of run creates is read from each job's ``if:`` through :data:`CONDITION_KINDS`, the closed list of
conditions the workflow may write. An unknown condition raises rather than reading as true or false: a sweep reading
fewer or more jobs than really run is the one outcome these helpers exist to prevent.
"""

import glob
import os
import re
import shlex
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import yaml

from teatree.deploy_layout import IMAGE_DOCKERFILES
from teatree.quality.hand_written_loc import attribute_generated

#: A unix socket path may hold 104 bytes on a BSD kernel and 108 on Linux; the deepest test socket adds 58 to it.
PYTEST_BASETEMP_BUDGET = 42

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = Path(".github/workflows")
CI_WORKFLOW = WORKFLOWS_DIR / "ci.yml"
PUBLISH_WORKFLOW = WORKFLOWS_DIR / "publish-image.yml"
#: Builds the two deploy images; only a run of the publish workflow on main pushes them.
IMAGE_BUILD_SCRIPT = "scripts/ci/build-images.sh"

#: The kinds of run the CI workflow serves.
PULL_REQUEST = "pull_request"
DOCS_PULL_REQUEST = "docs_pull_request"
MAIN = "main"
DAILY = "daily"
WEEKLY = "weekly"
DISPATCH = "dispatch"
KINDS = (PULL_REQUEST, DOCS_PULL_REQUEST, MAIN, DAILY, WEEKLY, DISPATCH)
_PULL_REQUESTS = frozenset({PULL_REQUEST, DOCS_PULL_REQUEST})
_HEAVY = frozenset(KINDS) - {DOCS_PULL_REQUEST, DAILY}
_DOCS_CONDITION = "github.event_name == 'pull_request' && needs.preflight.outputs.heavy == 'false'"

#: Every job condition the CI workflow may write, whitespace-folded, and the kinds of run it admits.
CONDITION_KINDS: dict[str, frozenset[str]] = {
    "": frozenset(KINDS),
    "needs.preflight.outputs.schedule != 'daily'": frozenset(KINDS) - {DAILY},
    "github.event_name == 'pull_request'": _PULL_REQUESTS,
    "needs.preflight.outputs.heavy == 'true'": _HEAVY,
    "github.event_name == 'pull_request' && needs.preflight.outputs.heavy == 'true'": frozenset({PULL_REQUEST}),
    _DOCS_CONDITION: frozenset({DOCS_PULL_REQUEST}),
    f"always() && needs.preflight.result == 'success' && {_DOCS_CONDITION}": frozenset({DOCS_PULL_REQUEST}),
    "!cancelled() && needs.build-image.result == 'success' && needs.preflight.outputs.heavy == 'true'": _HEAVY,
    "!cancelled() && (needs.preflight.result == 'failure' || needs.preflight.outputs.heavy == 'true')": _HEAVY,
    "!cancelled() && needs.preflight.outputs.refresh == 'true'": frozenset({WEEKLY, DISPATCH}),
    "needs.preflight.outputs.schedule == 'weekly' || github.event_name == 'workflow_dispatch'": frozenset(
        {WEEKLY, DISPATCH}
    ),
    "needs.preflight.outputs.schedule == 'weekly'": frozenset({WEEKLY}),
}

#: A condition that starts with it runs whatever its needs concluded; any other inherits their success.
_RUNS_PAST_ITS_NEEDS = ("!cancelled()", "always()")

_PULL_REQUEST_EVENTS = frozenset({"pull_request", "pull_request_target"})
#: Every job condition a workflow may write to keep a job off pull requests; any other may run on one.
NO_PULL_REQUEST_CONDITIONS = frozenset({"github.event_name != 'pull_request' && github.ref == 'refs/heads/main'"})


class MissingWorkflowError(FileNotFoundError):
    def __init__(self, path: Path) -> None:
        super().__init__(f"{path} is read by the CI tests but does not exist")


class UnknownConditionError(ValueError):
    def __init__(self, job: str, condition: str) -> None:
        super().__init__(f"job {job!r} has `if: {condition}`, which CONDITION_KINDS does not model - add it there")


def load_workflow(path: Path = CI_WORKFLOW, repo: Path = REPO_ROOT) -> dict:
    """The workflow's mapping; YAML 1.1 reads the bare key ``on`` as ``True``, so it is put back under ``on``."""
    if not (repo / path).is_file():
        raise MissingWorkflowError(repo / path)
    workflow = yaml.safe_load((repo / path).read_text(encoding="utf-8"))
    if True in workflow:
        workflow["on"] = workflow.pop(True)
    return workflow


def workflow_paths(repo: Path = REPO_ROOT) -> list[Path]:
    return sorted(
        path.relative_to(repo) for extension in ("*.yml", "*.yaml") for path in (repo / WORKFLOWS_DIR).glob(extension)
    )


def jobs(workflow: dict) -> dict[str, dict]:
    return dict(workflow["jobs"])


def needs(job: dict) -> list[str]:
    declared = job.get("needs", [])
    return [declared] if isinstance(declared, str) else list(declared)


def condition(job: dict) -> str:
    return " ".join(str(job.get("if", "")).split())


def admitted_kinds(name: str, job: dict) -> frozenset[str]:
    text = condition(job)
    if text not in CONDITION_KINDS:
        raise UnknownConditionError(name, text)
    return CONDITION_KINDS[text]


def created_jobs(workflow: dict, kind: str) -> set[str]:
    """The jobs a run of *kind* creates: its condition admits the kind, and its needs ran unless it runs past them."""
    every = jobs(workflow)

    @cache
    def runs(name: str) -> bool:
        job = every[name]
        if kind not in admitted_kinds(name, job):
            return False
        return condition(job).startswith(_RUNS_PAST_ITS_NEEDS) or all(runs(need) for need in needs(job))

    return {name for name in every if runs(name)}


def triggers(workflow: dict) -> set[str]:
    declared = workflow["on"]
    return {declared} if isinstance(declared, str) else set(declared)


def runs_on_pull_requests(workflow: dict, job: dict) -> bool:
    return bool(triggers(workflow) & _PULL_REQUEST_EVENTS) and condition(job) not in NO_PULL_REQUEST_CONDITIONS


def permissions(workflow: dict, job: dict) -> dict[str, str]:
    """What the job's token may do: its own block when it has one, else the workflow's."""
    return dict(job.get("permissions", workflow.get("permissions", {})))


def steps(job: dict) -> list[dict]:
    return job.get("steps", [])


def run_text(job: dict) -> str:
    return "\n".join(str(step["run"]) for step in steps(job) if "run" in step)


_SCRIPT_CALL = re.compile(r"(?:^|[\s;&|(])(?:bash |sh |\./)?((?:scripts|dev)/[\w./-]+\.sh)\b")


def followed_text(text: str, repo: Path = REPO_ROOT) -> str:
    """*text* plus every repository shell script it calls, and every script those call."""
    seen: set[str] = set()
    pending = _SCRIPT_CALL.findall(text)
    while pending:
        path = pending.pop()
        if path in seen or not (repo / path).is_file():
            continue
        seen.add(path)
        body = (repo / path).read_text(encoding="utf-8")
        text += "\n" + body
        pending += _SCRIPT_CALL.findall(body)
    return text


def job_text(job: dict, repo: Path = REPO_ROOT) -> str:
    """The job's shell as it runs: its ``run:`` steps and the repository scripts they call, followed."""
    return followed_text(run_text(job), repo)


def uses(workflow: dict) -> list[str]:
    return [step["uses"] for job in jobs(workflow).values() for step in steps(job) if "uses" in step]


def _expand_braces(pattern: str) -> list[str]:
    innermost = re.search(r"\{([^{}]*)\}", pattern)
    if innermost is None:
        return [pattern]
    head, tail = pattern[: innermost.start()], pattern[innermost.end() :]
    return [expanded for option in innermost[1].split(",") for expanded in _expand_braces(head + option + tail)]


@cache
def _glob_regex(pattern: str) -> re.Pattern[str]:
    translated = (
        glob.translate(alternative, recursive=True, include_hidden=True) for alternative in _expand_braces(pattern)
    )
    return re.compile("|".join(translated))


def path_matches(pattern: str, path: str) -> bool:
    """Shell-style globbing with ``**`` and ``{a,b}``, as a named path glob is meant."""
    return _glob_regex(pattern).fullmatch(path) is not None


@cache
def tracked_files(repo: Path = REPO_ROOT) -> list[str]:
    listing = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=repo,
        env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        capture_output=True,
        text=True,
        check=True,
    )
    return listing.stdout.split("\0")[:-1]


@cache
def generated_files(repo: Path = REPO_ROOT) -> frozenset[str]:
    """The tracked files `.gitattributes` marks `merge=generated`: what the hooked generators write."""
    return frozenset(attribute_generated(repo, tracked_files(repo)))


_DOCKER_FROM = re.compile(
    r"^[ \t]*FROM[ \t]+(?:--platform=\S+[ \t]+)?(\S+?)(?:[ \t]+AS[ \t]+(\S+))?[ \t]*$",
    re.MULTILINE | re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class DockerfileStage:
    base: str
    name: str | None
    instructions: str


_HEREDOC_OPENER = re.compile(r"^[ \t]*(?:RUN|COPY|ADD)\b", re.IGNORECASE)
_HEREDOC = re.compile(r"<<(-?)([\"']?)([A-Za-z_]\w*)\2")


def _without_heredoc_bodies(dockerfile: str) -> str:
    kept: list[str] = []
    open_heredocs: list[tuple[bool, str]] = []
    for line in dockerfile.splitlines(keepends=True):
        if open_heredocs:
            strips_tabs, word = open_heredocs[0]
            if (line.rstrip("\n").lstrip("\t") if strips_tabs else line.rstrip("\n")) == word:
                open_heredocs.pop(0)
            continue
        kept.append(line)
        if _HEREDOC_OPENER.match(line):
            open_heredocs = [(dash == "-", word) for dash, _quote, word in _HEREDOC.findall(line)]
    return "".join(kept)


def dockerfile_stages(dockerfile: str) -> list[DockerfileStage]:
    parts = _DOCKER_FROM.split(_without_heredoc_bodies(dockerfile))
    return [
        DockerfileStage(base, name, instructions)
        for base, name, instructions in zip(parts[1::3], parts[2::3], parts[3::3], strict=True)
    ]


def dockerfile_copies(
    repo: Path = REPO_ROOT, dockerfiles: Iterable[str] = IMAGE_DOCKERFILES
) -> list[tuple[list[str], str]]:
    """Each build-context COPY of the Dockerfiles as its sources and destination; a `--from=` stage copy is left out."""
    copies: list[tuple[list[str], str]] = []
    for name in dockerfiles:
        for line in (repo / name).read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
            if line.startswith("COPY ") and "--from=" not in line:
                *sources, destination = [token for token in shlex.split(line)[1:] if not token.startswith("--")]
                copies.append((sources, destination))
    return copies


def dockerfile_copy_sources(repo: Path = REPO_ROOT, dockerfiles: Iterable[str] = IMAGE_DOCKERFILES) -> list[str]:
    """The build-context paths the Dockerfiles COPY, a multi-stage `--from=` copy excluded."""
    return [source for sources, _destination in dockerfile_copies(repo, dockerfiles) for source in sources]


def image_path_of(path: str, dockerfile: str) -> str:
    """Where the image *dockerfile* builds holds the repository file *path*; ``""`` when no COPY carries it."""
    for sources, destination in dockerfile_copies(REPO_ROOT, [dockerfile]):
        for source in sources:
            if source.endswith("/") and path.startswith(source):
                return destination + path.removeprefix(source)
            if source == path:
                return destination + Path(path).name if destination.endswith("/") else destination
    return ""
