"""t3 tool verify-gates -- the one CI-parity local gate command.

Registers onto the shared tool_app (side-effect import from cli/__init__,
mirroring comment_density_tools / test_shape_tools).

A plain ``prek run --all-files`` only fires the commit-stage hooks. The
push-stage gates (refuse-push-to-foreign-mr, doc-update-gate,
comment-density, ensure-pr) carry ``stages: [push]`` and are STRUCTURALLY
skipped -- yet CI re-runs them on the PR-vs-base diff. So a builder reporting
"local prek is green" can be honest about the commit-stage hooks while blind
to the exact push-stage gate CI fails on. The same holds for the
``stages: [manual]`` hooks CI runs as their own jobs (test-path-mirror,
test-shape): no commit or push run fires them.

This command runs the commit and push stages against the changed files where
filename-aware hooks allow it, then whichever of those manual-stage CI-job hooks
the config prek itself loads declares -- a readable config declaring none skips
that stage; a missing or unreadable one selects them all, so it cannot pass as
"none declared". A config lookup error leaves the run incomplete.
Every stage runs the prek the checkout's ``uv.lock`` pins: the one on PATH when it reports that version, else uvx's.
``always_run`` hooks still examine the whole tree. A config
change or an unresolvable diff falls back to ``--all-files``. Each stage has a
hard wall-clock deadline and a resource preflight, so refusal is visible rather
than a host-level OOM.

Note the stage name: prek's ``--hook-stage`` accepts the canonical
``pre-push`` value (the config's ``stages: [push]`` is the legacy alias prek
maps onto ``pre-push``). The literal ``--hook-stage push`` is rejected by prek.

It also DISCLOSES the tree it graded. The command takes no positional
target, so run from a main clone it measures the default branch rather than the
branch under review and still exits 0 -- a reviewer handing back that exit code
reports a green for a tree nobody asked about. So every run names the checkout,
sha and branch it measured, an explicit ``--expect-sha`` is a hard target check,
a clean main clone on its default branch is refused, and a green run names the
CI jobs no local hook covers so exit 0 cannot be read as "CI will be green".
"""

import math
import os
import shutil
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import typer

from teatree.config.control_database import REACH_SETTINGS
from teatree.core.admission import machine_load
from teatree.core.invocation_cwd import invocation_cwd
from teatree.core.quality_job_route import QualityJobRoute
from teatree.quality.changed_set import ChangedSetError, changed_paths
from teatree.quality.gate_receipt import write_gate_receipt
from teatree.utils.git_branch import current_branch, head_sha, resolve_diff_base
from teatree.utils.git_containment.checkout_content import QualityTool, refuse_checkout_content
from teatree.utils.git_default_branch import origin_head_branch
from teatree.utils.git_remote_ops import config_value
from teatree.utils.git_run import run, run_strict
from teatree.utils.install_headroom import free_bytes
from teatree.utils.locked_version import locked_version
from teatree.utils.prek_config import PREK_CONFIG_NAMES, UNPARSABLE, parsed_config, root_config
from teatree.utils.ram_scope import read_ram_headroom
from teatree.utils.run import CommandFailedError, TimeoutExpired, run_checked, run_streamed
from teatree.utils.run_scratch import run_scratch_dir

# The same key ``refuse-main-clone-commit.sh`` reads, so one declaration serves both.
_TARGET_BRANCH_CONFIG_KEY = "teatree.targetBranch"

# prek's ``--hook-stage`` flag expects the canonical stage name. The config's
# ``stages: [push]`` alias resolves to this; passing ``push`` verbatim errors.
_PUSH_STAGE = "pre-push"
_MANUAL_STAGE = "manual"
_MIN_DISK_MIB = 4096
_MIN_MEMORY_MIB = 2048
_MEMORY_FLOOR = "memory: "
_BYTES_PER_MIB = 1024 * 1024
_STAGE_DEADLINE_SECONDS = 600
# A first uvx run downloads the pinned prek.
_PINNED_PREK_TIMEOUT_SECONDS = 180
_PREK_MISSING = "prek not found on PATH. Install prek so the local gate set matches CI."
_PUSH_GATE_LOCK_WAIT_SECONDS = 1500
_MAX_LOAD_DEADLINE_FACTOR = 3.0
_MAX_SCOPED_FILES = 500
_CONFIG_NAMES = frozenset({"pyproject.toml", "uv.lock", *PREK_CONFIG_NAMES, "tach.toml"})


def _resource_refusal(repo: Path) -> str:
    """Return the measured shortfall before a potentially expensive local gate run."""
    disk_free = free_bytes(repo)
    if disk_free is not None and disk_free // _BYTES_PER_MIB < _MIN_DISK_MIB:
        free_mib = disk_free // _BYTES_PER_MIB
        return f"disk: {free_mib} MiB free below {_MIN_DISK_MIB} MiB floor"
    memory_free = read_ram_headroom().available_mib
    if memory_free is not None and memory_free < _MIN_MEMORY_MIB:
        return f"{_MEMORY_FLOOR}{memory_free} MiB available below {_MIN_MEMORY_MIB} MiB floor"
    return ""


def _refuse_below_the_resource_floors(repo: Path, prek: Sequence[str]) -> None:
    """Exit incomplete below a floor; under the memory floor the cheap gates still run first."""
    refusal = _resource_refusal(repo)
    if not refusal:
        return
    _record(repo, "incomplete", refusal)
    typer.echo(f"verify-gates: INCOMPLETE — refusing to start: {refusal}. Reclaim resources and retry.", err=True)
    if refusal.startswith(_MEMORY_FLOOR):
        _record(repo, "incomplete", f"{refusal}; {_cheap_gates_under_the_memory_floor(repo, prek)}")
    raise typer.Exit(code=1)


def _cheap_gates_under_the_memory_floor(repo: Path, prek: Sequence[str]) -> str:
    """Run the import and lint gates a memory floor does not stop, and say how they ended."""
    scope_args, _ = _scope_args(repo)
    deadline = ["timeout", "--signal=TERM", "--kill-after=15s", f"{_stage_deadline_seconds(push_stage=False)}s"]
    typer.echo(f"== verify-gates: cheap gates ({', '.join(CHEAP_GATE_HOOKS)}) ==", err=True)
    exit_code = run_streamed([*deadline, *prek, "run", *CHEAP_GATE_HOOKS, *scope_args], check=False, cwd=repo)
    if exit_code == 0:
        return "cheap gates passed"
    typer.echo(f"verify-gates: FAILED cheap gate(s) among {', '.join(CHEAP_GATE_HOOKS)}.", err=True)
    return "cheap gates failed"


_EXPECT_SHA_ENV = "T3_VERIFY_GATES_EXPECT_SHA"

# Distinct from 1 (a gate failed) so a caller can tell "this tree is red" from
# "nothing was measured" -- the two produce opposite next actions.
_WRONG_TREE_EXIT = 2

#: CI jobs that NO commit- or push-stage hook runs, so a green here says nothing
#: about them.
UNCOVERED_CI_JOBS = (
    "test-shard",
    "test",
    "test-shuffle",
    "mutation-diff",
    "jscpd-scan",
    "selection-audit",
    "refresh-durations",
    "uv-audit",
    "sbom",
)

#: Import and lint hooks light enough to run when the memory floor refuses the heavy stages.
CHEAP_GATE_HOOKS = ("tach", "import-linter", "ruff-check", "ruff-format")

#: Hermetic ``stages: [manual]`` hooks CI runs as a job of the same name.
#: uv-audit (network) stays in UNCOVERED_CI_JOBS.
CI_JOB_MANUAL_HOOKS = ("test-path-mirror", "test-shape")


@dataclass(frozen=True, slots=True)
class MeasuredTree:
    """The checkout a verify-gates run actually graded."""

    toplevel: Path
    head_sha: str
    branch: str
    is_primary_clone: bool
    default_branch: str
    target_branch: str
    dirty: bool

    @property
    def on_integration_branch(self) -> bool:
        """Is HEAD the branch this clone exists to HOLD rather than develop on?

        A fork whose work lands on a long-lived integration branch declares it in
        git config under ``_TARGET_BRANCH_CONFIG_KEY``, and its clone sits there the
        way ours sits on the default — same structural non-target, same refusal.
        """
        return bool(self.branch) and self.branch in {self.default_branch, self.target_branch}

    @property
    def venue(self) -> str:
        return "main clone" if self.is_primary_clone else "worktree"

    def describe(self) -> str:
        dirty = ", dirty" if self.dirty else ""
        return f"{self.toplevel} @ {self.head_sha} ({self.branch}{dirty}, {self.venue})"


def read_measured_tree(repo: str = ".") -> MeasuredTree | None:
    """The checkout at *repo*, or ``None`` when it is not a git tree."""
    try:
        toplevel = Path(run_strict(repo=repo, args=["rev-parse", "--show-toplevel"]))
        sha = head_sha(repo=repo)
        git_dir = Path(run_strict(repo=repo, args=["rev-parse", "--absolute-git-dir"]))
    except (CommandFailedError, OSError):
        return None
    return MeasuredTree(
        toplevel=toplevel,
        head_sha=sha,
        branch=current_branch(repo=repo),
        # A linked worktree's ``.git`` is a FILE pointing into the clone's admin
        # dir, so only the primary checkout's git dir IS ``<toplevel>/.git``.
        is_primary_clone=git_dir == toplevel / ".git",
        default_branch=origin_head_branch(repo) or "main",
        target_branch=config_value(repo, _TARGET_BRANCH_CONFIG_KEY).strip(),
        # Untracked-insensitive: ``prek run --all-files`` grades TRACKED files, so a
        # scratch file nobody added changes nothing about what was measured.
        dirty=bool(run(repo=repo, args=["status", "--porcelain", "--untracked-files=no"])),
    )


def wrong_tree_refusal(tree: MeasuredTree, *, expected: str, allow_main_clone: bool) -> str:
    """Why *tree* must not be graded, or ``""`` when it may be."""
    if expected:
        # Naming the sha IS saying which tree you meant, so the main-clone
        # refusal below has nothing left to add.
        # git emits lowercase; a sha pasted from a forge UI may not be.
        if tree.head_sha.lower().startswith(expected.lower()):
            return ""
        return (
            f"verify-gates: this tree is at {tree.head_sha}, NOT the target {expected} — nothing "
            "measured. cd into the ticket worktree, or "
            "`t3 review checkout <pr-url> --sha <head>`."
        )
    if allow_main_clone or tree.dirty or not (tree.is_primary_clone and tree.on_integration_branch):
        return ""
    return (
        f"verify-gates: refusing to grade the main clone on {tree.branch} @ {tree.head_sha} — that "
        "measures the default branch, not a PR, and its exit 0 is not a green-proof for anything "
        "under review. Grade the ticket worktree, pass --expect-sha <head>, or --allow-main-clone."
    )


def _prek_available() -> bool:
    return shutil.which("prek") is not None


def _timeout_available() -> bool:
    return shutil.which("timeout") is not None


def _scope_args(repo: Path) -> tuple[list[str], str]:
    """Use the branch/working-tree diff for filename hooks; uncertainty means FULL."""
    try:
        changed = changed_paths(resolve_diff_base(str(repo)), cwd=repo)
    except ChangedSetError as exc:
        return ["--all-files"], f"diff unavailable ({exc}); full tree"
    paths = sorted(
        {
            entry.path
            for entry in changed.entries
            if entry.status not in {"D", "R", "C", "T"} and (repo / entry.path).is_file()
        }
    )
    if not paths or len(paths) > _MAX_SCOPED_FILES:
        return ["--all-files"], "empty/oversize diff; full tree"
    if any(Path(path).name in _CONFIG_NAMES or path.endswith((".toml", ".lock", ".cfg", ".ini")) for path in paths):
        return ["--all-files"], "toolchain/config changed; full tree"
    if any(entry.status in {"D", "R", "C", "T"} for entry in changed.entries):
        return ["--all-files"], "delete/rename/type-change; full tree"
    return ["--files", *paths], f"{len(paths)} changed file(s); always-run hooks remain whole-tree"


def _record(repo: Path, state: str, reason: str) -> None:
    try:
        write_gate_receipt(repo, state=state, reason=reason)
    except OSError:
        # No receipt is itself an INCOMPLETE PR verdict. Keep the gate result
        # visible even on a read-only or malformed git admin directory.
        typer.echo("verify-gates: could not write the local gate receipt; PR will show INCOMPLETE.", err=True)


def _checkout_directories(repo: Path, toplevel: Path) -> Iterator[Path]:
    start, checkout = repo.resolve(), toplevel.resolve()
    for directory in (start, *start.parents):
        if not directory.is_relative_to(checkout):
            return
        yield directory


def _prek_config(repo: Path, toplevel: Path) -> Path | None:
    for directory in _checkout_directories(repo, toplevel):
        if config := root_config(directory):
            return config
    return None


def _reports(prek: Sequence[str], version: str, repo: Path) -> str:
    """What *prek* says its version is when it is not *version*; ``""`` when it runs that version."""
    try:
        reported = run_checked([*prek, "--version"], cwd=repo, timeout=_PINNED_PREK_TIMEOUT_SECONDS).stdout.strip()
    except (OSError, CommandFailedError, TimeoutExpired) as exc:
        return str(exc)
    return "" if reported.split()[:2] == ["prek", version] else repr(reported)


def _pinned_prek(repo: Path, toplevel: Path) -> tuple[list[str], str]:
    """The prek that runs the version the checkout's uv.lock pins, PATH's or else uvx's, and why there is none."""
    if not _timeout_available():
        return [], "GNU `timeout` is required for a bounded run."
    locks = (directory / "uv.lock" for directory in _checkout_directories(repo, toplevel))
    lock = next((path for path in locks if path.is_file()), None)
    try:
        version = locked_version(lock, "prek") if lock is not None else None
    except (OSError, ValueError) as exc:
        return [], f"could not verify prek against {lock}: {exc}"
    if version is None:
        return (["prek"], "") if _prek_available() else ([], _PREK_MISSING)
    reports = []
    for prek in (["prek"], ["uvx", "--from", f"prek=={version}", "prek"]):
        if not (reported := _reports(prek, version, repo)):
            return prek, ""
        reports.append(reported)
    on_path, from_uvx = reports
    return [], f"{lock} pins prek {version}, but the runner on PATH reports {on_path} and uvx gave {from_uvx}"


def _declared_manual_hooks(config: Path) -> tuple[str, ...]:
    """The CI_JOB_MANUAL_HOOKS *config* runs at the manual stage; all of them when it cannot be read."""
    try:
        parsed = parsed_config(config.name, config.read_text(encoding="utf-8"))
        default_stages = parsed.get("default_stages") or [_MANUAL_STAGE]
        hooks = [hook for entry in parsed["repos"] for hook in entry.get("hooks") or []]
        declared = {hook["id"] for hook in hooks if _MANUAL_STAGE in (hook.get("stages") or default_stages)}
    except (OSError, UnicodeDecodeError, *UNPARSABLE, AttributeError, KeyError, TypeError):
        return CI_JOB_MANUAL_HOOKS
    return tuple(hook for hook in CI_JOB_MANUAL_HOOKS if hook in declared)


def _stage_deadline_seconds(*, push_stage: bool, load_factor: float = 1.0) -> int:
    work = math.ceil(_STAGE_DEADLINE_SECONDS * load_factor)
    return work + (_PUSH_GATE_LOCK_WAIT_SECONDS if push_stage else 0)


def _stage_commands(
    scope_args: list[str], repo: Path, toplevel: Path, prek: Sequence[str]
) -> tuple[list[tuple[str, list[str]]], str]:
    deadline = ["timeout", "--signal=TERM", "--kill-after=15s", f"{_stage_deadline_seconds(push_stage=False)}s"]
    push_deadline = ["timeout", "--signal=TERM", "--kill-after=15s", f"{_stage_deadline_seconds(push_stage=True)}s"]
    stages = [
        ("commit", [*deadline, *prek, "run", *scope_args]),
        ("pre-push (CI-parity gates)", [*push_deadline, *prek, "run", *scope_args, "--hook-stage", _PUSH_STAGE]),
    ]
    lookup_problem = ""
    try:
        config = _prek_config(repo, toplevel)
    except OSError as exc:
        lookup_problem = f"could not locate the hook config: {exc}"
        config = None
    manual_hooks = _declared_manual_hooks(config) if config else CI_JOB_MANUAL_HOOKS
    # prek exits 1 on a selector no declared hook matches, and runs EVERY manual hook when given none.
    if not manual_hooks:
        typer.echo(
            f"verify-gates: manual (CI-job hooks) skipped — {config} declares none of "
            f"{', '.join(CI_JOB_MANUAL_HOOKS)} at that stage.",
            err=True,
        )
        return stages, lookup_problem
    manual = [*deadline, *prek, "run", *manual_hooks, *scope_args, "--hook-stage", _MANUAL_STAGE]
    return [*stages, ("manual (CI-job hooks)", manual)], lookup_problem


def _run_stages(stages: list[tuple[str, list[str]]], repo: Path, env: dict[str, str]) -> tuple[list[str], list[str]]:
    failed: list[str] = []
    incomplete: list[str] = []
    for label, cmd in stages:
        load1, cores = machine_load.read_load_and_cores()
        load_factor = min(_MAX_LOAD_DEADLINE_FACTOR, max(1.0, load1 / max(cores, 1)))
        is_push_stage = label.startswith("pre-push")
        deadline = _stage_deadline_seconds(push_stage=is_push_stage, load_factor=load_factor)
        measured_cmd = [*cmd[:3], f"{deadline}s", *cmd[4:]]
        stage_env = (
            {**env, "T3_PUSH_GATE_LOCK_WAIT_SECONDS": str(_PUSH_GATE_LOCK_WAIT_SECONDS)} if is_push_stage else env
        )
        typer.echo(f"== verify-gates: {label} ==", err=True)
        typer.echo(f"verify-gates: load {load1:.1f}/{cores}; deadline {deadline}s", err=True)
        # ``check=False`` inherits stdio and lets us collect both stage results.
        result = run_streamed(measured_cmd, check=False, cwd=repo, env=stage_env)
        if result in {124, 137}:
            lock_wait = _PUSH_GATE_LOCK_WAIT_SECONDS if is_push_stage else 0
            incomplete.append(f"{label} (load {load1:.1f}/{cores}, deadline {deadline}s, lock wait {lock_wait}s)")
        elif result != 0:
            failed.append(label)
    return failed, incomplete


def _stage_env(private_root: str) -> dict[str, str]:
    env = os.environ.copy()
    for name in (*REACH_SETTINGS, "DATABASE_URL"):
        env.pop(name, None)
    env["XDG_DATA_HOME"] = private_root
    env["T3_CONTROL_DB_DIR"] = str(Path(private_root) / "control-db")
    return env


def _run_in_private_data_home(stages: list[tuple[str, list[str]]], repo: Path) -> tuple[list[str], list[str]]:
    with run_scratch_dir("t3-verify-gates-") as private_root:
        return _run_stages(stages, repo, _stage_env(str(private_root)))


def verify_gates(
    expect_sha: str = typer.Option(
        "",
        "--expect-sha",
        envvar=_EXPECT_SHA_ENV,
        help="Full or abbreviated SHA this tree must be at; any other tree is refused.",
    ),
    *,
    repo: Path = typer.Option(invocation_cwd, "--repo", help="Repo root (default: where t3 was invoked)"),
    allow_main_clone: bool = typer.Option(
        False,
        "--allow-main-clone",
        help="Grade a clean main clone on its default branch (refused by default).",
    ),
) -> None:
    """Run the FULL CI-equivalent local gate set (commit, push and manual CI-job stages).

    Runs each prek stage under a load-aware deadline (600 seconds of work at
    idle, up to three times that under load; pre-push also allows the shared
    push-gate lock's 1500-second wait). Exits non-zero if ANY
    stage fails. The push-stage run is
    what catches the gates CI fails on but a bare ``prek run --all-files``
    cannot see (comment-density, doc-update, ensure-pr, the foreign-MR push
    guard). The manual stage runs the CI-job hooks (test-path-mirror, test-shape)
    declared by the nearest hook config at or above ``--repo`` within the checkout
    (``prek.toml``, ``.pre-commit-config.yaml`` or ``.pre-commit-config.yml``).
    A readable config declaring none skips this stage. A missing or unreadable config
    selects every one. A config lookup error leaves an incomplete receipt and exits 1.
    The full test suite runs in CI after the push.

    ``--repo`` defaults to :func:`~teatree.core.invocation_cwd.invocation_cwd`, not
    ``Path.cwd()``: run through the containerized host launcher, the process
    cwd is the image WORKDIR, not the worktree the operator stood in, so measuring
    ``Path.cwd()`` graded whatever checkout happened to be mounted at WORKDIR instead
    of refusing or measuring the invoking worktree.

    Report the measured SHA it prints TOGETHER WITH its exit code as the
    green-proof — an exit code alone does not say which tree earned it. Exits 2
    without grading anything when the tree is not a git checkout, is not the
    ``--expect-sha`` target, or is a clean main clone on its default branch.
    Its private data directory is removed when the run ends; SIGTERM or SIGHUP stops the running stage first.
    """
    main_clone = ("--allow-main-clone",) if allow_main_clone else ()
    routed = QualityJobRoute.run(QualityTool.VERIFY_GATES, repo, expect_sha=expect_sha, not_carried=main_clone)
    if routed is not None:
        routed.exit()
    refuse_checkout_content(f"the gates {repo} declares")
    tree = read_measured_tree(repo=str(repo))
    if tree is None:
        typer.echo(f"verify-gates: {repo} is not a git tree — nothing measured.", err=True)
        raise typer.Exit(code=_WRONG_TREE_EXIT)
    refusal = wrong_tree_refusal(tree, expected=expect_sha.strip(), allow_main_clone=allow_main_clone)
    if refusal:
        typer.echo(refusal, err=True)
        raise typer.Exit(code=_WRONG_TREE_EXIT)

    typer.echo(f"verify-gates: measuring {tree.describe()}", err=True)
    _record(repo, "incomplete", "run started but did not finish")
    prek, problem = _pinned_prek(repo, tree.toplevel)
    if problem:
        _record(repo, "incomplete", problem)
        typer.echo(f"verify-gates: INCOMPLETE — {problem}", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"verify-gates: grading with `{' '.join(prek)}`", err=True)

    _refuse_below_the_resource_floors(repo, prek)

    scope_args, scope_reason = _scope_args(repo)
    typer.echo(f"verify-gates: scope: {scope_reason}", err=True)
    stages, lookup_problem = _stage_commands(scope_args, repo, tree.toplevel, prek)
    if lookup_problem:
        typer.echo(f"verify-gates: INCOMPLETE — {lookup_problem}", err=True)
    failed, incomplete = _run_in_private_data_home(stages, repo)

    finished_tree = read_measured_tree(repo=str(repo))
    if finished_tree is None or finished_tree.head_sha != tree.head_sha or (not tree.dirty and finished_tree.dirty):
        _record(repo, "incomplete", "checkout changed during verification")
        typer.echo(
            f"verify-gates: INCOMPLETE — checkout changed while grading {tree.head_sha}; rerun on the final tree.",
            err=True,
        )
        raise typer.Exit(code=_WRONG_TREE_EXIT)

    problems = [lookup_problem] if lookup_problem else []
    if incomplete:
        problems.append(f"timed_out={','.join(incomplete)}")
        typer.echo(f"verify-gates: INCOMPLETE — timed out stage(s): {', '.join(incomplete)}", err=True)
    if failed:
        problems.append(f"failed={','.join(failed)}")
        typer.echo(f"verify-gates: FAILED stage(s): {', '.join(failed)} — measured {tree.head_sha}.", err=True)
    if problems:
        _record(repo, "incomplete", "; ".join(problems))
        raise typer.Exit(code=1)
    _record(repo, "green", "all gate stages passed")
    typer.echo(
        f"verify-gates: all gate stages green ({' + '.join(label for label, _ in stages)}) — measured {tree.head_sha}.",
        err=True,
    )
    typer.echo(
        f"verify-gates: NOT covered by any local hook: {', '.join(UNCOVERED_CI_JOBS)} — CI at the "
        "pushed SHA is the authority.",
        err=True,
    )


def register(app: typer.Typer) -> None:
    """Register this module's ``t3 tool`` command(s) onto *app* (called from ``cli/__init__``)."""
    app.command("verify-gates")(verify_gates)
