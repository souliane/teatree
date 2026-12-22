"""Resolve the ``e2e in-tree`` run — the checkout's own Playwright lane.

Split out of ``e2e.py`` (mirroring the ``_e2e_discovery`` / ``_e2e_runners``
splits) so the command stays a thin typer surface over pure resolution.

``project`` runs the repo's own pytest suite and ``external`` runs a cloned
specs repo against a live stack. Neither reaches a browserless lane that lives
in the CONTRIBUTOR's checkout — a static-analysis or unit lane CI runs with no
browser, no BASE_URL and no credentials. Resolving it is three answers: which
checkout (the one the operator invoked from), which directory inside it (the
overlay's declared ``e2e_dir``), and which Playwright config (the overlay's
existing per-spec lane mapping, or an explicit ``--config``).
"""

import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from teatree.core.intake.resolve import _get_user_cwd
from teatree.core.management.commands._e2e_run_result import run_playwright_suite
from teatree.core.management.commands._playwright_reporter import config_option
from teatree.core.modelkit.e2e_lane import E2eLane
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError, read_or_refuse
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_overlay
from teatree.utils import git_run as git
from teatree.utils.git_containment.checkout_content import refuse_checkout_content

_LINE_SELECTOR = re.compile(r":\d+(?::\d+)?$")


class InTreeResolutionError(RuntimeError):
    """The run could not be resolved, so no Playwright process was started."""


class NotACheckoutError(InTreeResolutionError):
    def __init__(self, cwd: str) -> None:
        super().__init__(
            f"`e2e in-tree` runs the checkout it is invoked from, and {cwd} is not inside a git "
            "working tree. cd into the repo whose lane you want to run.",
        )


class MissingLaneDirError(InTreeResolutionError):
    def __init__(self, root: Path, e2e_dir: str) -> None:
        super().__init__(
            f"{root} has no '{e2e_dir}' directory. `e2e in-tree` runs the overlay's declared e2e dir "
            "(get_e2e_config()['e2e_dir']) inside the invoking checkout.",
        )


class SpecOutsideLaneDirError(InTreeResolutionError):
    def __init__(self, candidate: Path, run_dir: Path) -> None:
        super().__init__(
            f"{candidate} is outside the lane directory {run_dir} — pass a path inside it, "
            "or run from the checkout that owns the spec.",
        )


class NoLaneConfigError(InTreeResolutionError):
    def __init__(self, test_path: str, e2e_dir: str) -> None:
        super().__init__(
            f"No Playwright config resolved for {test_path or '<no spec path>'!r}. Without one Playwright "
            "loads the default config, whose global setup may log in and abort the run. Pass "
            f"--config <file> (relative to {e2e_dir}/), or a spec path the overlay maps to a lane config.",
        )


@dataclass(frozen=True)
class InTreeRun:
    run_dir: Path
    command: list[str]


def checkout_root(cwd: str) -> Path | None:
    toplevel = git.run(repo=cwd, args=["rev-parse", "--show-toplevel"])
    return Path(toplevel).resolve() if toplevel else None


def spec_filter(test_path: str, *, e2e_dir: str, run_dir: Path, suite_dir: str = "") -> str:
    """Re-base *test_path* onto the e2e dir Playwright runs from.

    Playwright matches a positional filter against paths relative to its own
    cwd, so the repo-relative form a CI job and ``git status`` both use
    (``e2e/suite/tests/x.spec.ts``) matches nothing until the e2e-dir prefix
    comes off.
    """
    cleaned = test_path.strip().removeprefix("./")
    if not cleaned:
        return ""
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        relative = cleaned.removeprefix(f"{e2e_dir.strip('/')}/")
        return relative.removeprefix(f"{suite_dir.strip('/')}/") if suite_dir else relative
    try:
        return candidate.resolve().relative_to(run_dir.resolve()).as_posix()
    except ValueError as exc:
        raise SpecOutsideLaneDirError(candidate, run_dir) from exc


def _registered_path(test_path: str, *, root: Path, e2e_dir: str, specs: tuple[str, ...]) -> str:
    if not specs:
        return test_path
    candidate = Path(_LINE_SELECTOR.sub("", test_path.strip()))
    if candidate.is_absolute():
        absolute = candidate.resolve()
        if not absolute.is_relative_to(root):
            raise SpecOutsideLaneDirError(absolute, root)
        return absolute.relative_to(root).as_posix()
    for path in (candidate, Path(e2e_dir) / candidate):
        if path.as_posix() in specs:
            return path.as_posix()
    suffix = f"/{candidate.as_posix()}"
    matches = tuple(spec for spec in specs if spec.endswith(suffix))
    if len(matches) > 1:
        msg = f"{test_path!r} matches several registered specs. Pass a repo-relative spec path."
        raise InTreeResolutionError(msg)
    return matches[0] if matches else test_path


def _is_suite_directory(test_path: str, *, root: Path, e2e_dir: str) -> bool:
    run_dir = (root / e2e_dir).resolve()
    relative = spec_filter(test_path, e2e_dir=e2e_dir, run_dir=run_dir)
    directory = (run_dir / relative).resolve()
    if not directory.is_dir():
        return False
    if not directory.is_relative_to(run_dir):
        raise SpecOutsideLaneDirError(directory, run_dir)
    return True


def resolve_run(*, test_path: str, config: str, overlay: OverlayBase) -> InTreeRun:
    cwd = _get_user_cwd()
    refuse_checkout_content(f"the in-tree e2e suite of {cwd}")
    root = checkout_root(cwd)
    if root is None:
        raise NotACheckoutError(cwd)

    e2e_dir = overlay.get_e2e_config().get("e2e_dir", "e2e")
    specs = read_or_refuse("the registered E2E paths", overlay.spec_paths) if test_path or not config else ()
    spec_key = _registered_path(test_path, root=root, e2e_dir=e2e_dir, specs=specs)
    if config and (
        not test_path or (spec_key not in specs and _is_suite_directory(test_path, root=root, e2e_dir=e2e_dir))
    ):
        settings = E2eLane(targets=frozenset())
    else:
        _, settings = overlay.execution_lane(spec_key)
    lane_dir = (Path(e2e_dir) / settings.suite_dir).as_posix()
    run_dir = root / lane_dir
    if not run_dir.is_dir():
        raise MissingLaneDirError(root, lane_dir)

    config_args = ["-c", config] if config else list(settings.playwright_args)
    if config_option(config_args) is None:
        raise NoLaneConfigError(test_path, lane_dir)

    spec = spec_filter(test_path, e2e_dir=e2e_dir, run_dir=run_dir, suite_dir=settings.suite_dir)
    command = ["npx", "playwright", "test", *config_args, *([spec] if spec else [])]
    return InTreeRun(run_dir=run_dir, command=command)


def run_in_tree(
    test_path: str, config: str, *, write: Callable[[str], object], write_error: Callable[[str], None]
) -> str:
    try:
        plan = resolve_run(test_path=test_path, config=config, overlay=get_overlay())
    except (InTreeResolutionError, EvidenceUnavailableError) as exc:
        write_error(str(exc))
        raise SystemExit(2) from exc
    write(f"  Running from: {plan.run_dir}")
    write(f"  Command: {shlex.join(plan.command)}")
    return run_playwright_suite(plan.command, cwd=plan.run_dir).report(write_error)
