"""Git hook installation preflight — an install that looks working but isn't.

A checkout whose ``.git/hooks`` holds only ``*.sample`` files runs every push
with the local gate layer absent: the foreign-MR gate
(``scripts/hooks/refuse-push-to-foreign-mr.sh``) never fires. Nothing errors — the push just sails through
ungated, which is the same silent-broken-install class as the PAT scopes.

The failure this exists to catch is not "the hooks were never installed" but
"they were installed into a DIFFERENT clone than the one work happens in": the
container's ``t3 setup`` installs into the container clone while commits and
pushes come from the host checkout. So the probe is per-CHECKOUT and
:func:`probe_checkouts` judges every checkout teatree commits from, not just the
installed one — a verdict drawn from one clone would have read green all day
while another pushed ungated.

Every worktree shares its checkout's git common dir, so verdicts collapse by
hooks dir: one probe (and one install) covers the whole family.

An explicitly-set ``core.hooksPath`` pointing somewhere other than the default
hooks dir is the operator's deliberate intent: it is reported, never stomped and
never counted as a gap.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from teatree.core import hook_quarantine
from teatree.core.prek_hook import is_root_bound_prek_hook
from teatree.utils.git_worktree_query import git_common_dir
from teatree.utils.prek_config import root_config
from teatree.utils.run import CommandFailedError, run_allowed_to_fail

# Absent either of these, a commit or a push runs with no local gate layer at all.
REQUIRED_HOOK_NAMES: tuple[str, ...] = ("pre-commit", "pre-push")

# One-line "what stops firing without this" per hook.
GATES_BY_HOOK: dict[str, str] = {
    "pre-commit": "the main-clone and migration-scoping commit gates",
    "pre-push": "the foreign-MR and bot-identity push guards",
}

INSTALL_COMMAND = "t3 setup"


@dataclass(frozen=True)
class GitHooksProbe:
    """Outcome of a git-hook installation probe on one checkout.

    ``missing`` is the required hook names that will not run this repo's gates —
    absent from the resolved hooks dir, or present but bound to another config
    (empty == fully installed). ``custom_hooks_path`` is a deliberate operator
    ``core.hooksPath`` override — set, it means the probe declined to judge that
    dir at all, so ``missing`` stays empty and nothing may be installed over it.
    ``indeterminate_reason`` is set when the checkout could not be inspected
    (not a repo, ``git`` unavailable) — a probe fault is never read as a gap.
    ``quarantined`` is three-valued: the pre-existing hooks parked out of
    ``prek install -f``'s way and NOT gating this clone, ``()`` for none, and
    ``None`` when the quarantine directory could not be read — which is a
    finding, never "nothing parked". ``common_dir`` anchors both the quarantine
    and the DEFAULT hooks dir a parked hook came from, which under a custom
    ``core.hooksPath`` is not ``hooks_dir``.
    """

    checkout: Path
    hooks_dir: Path | None = None
    missing: tuple[str, ...] = ()
    custom_hooks_path: str | None = None
    indeterminate_reason: str | None = None
    quarantined: tuple[Path, ...] | None = ()
    common_dir: Path | None = None

    @property
    def ok(self) -> bool:
        return not self.missing and self.indeterminate_reason is None

    @property
    def installable(self) -> bool:
        """True when this checkout's default hooks dir is ours to write into."""
        return self.indeterminate_reason is None and self.custom_hooks_path is None

    @property
    def parked(self) -> tuple[Path, ...] | None:
        """``quarantined``, folded to ``None`` when the checkout could not be inspected at all.

        A probe that never reached the quarantine did not find it empty.
        """
        return self.quarantined if self.indeterminate_reason is None else None


def _git(repo: Path, *args: str) -> tuple[int, str]:
    try:
        result = run_allowed_to_fail(["git", "-C", str(repo), *args], expected_codes=None)
    except (OSError, CommandFailedError) as exc:
        return 1, str(exc)
    return result.returncode, result.stdout.strip()


def _resolve(repo: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (repo / path).resolve()


def _is_installed_hook(path: Path) -> bool:
    """A hook git will run, gating THIS repo — presence and the execute bit prove neither.

    A shim `prek install` wrote from a subdirectory carries `--cd=<subdir>` and gates the
    repo on that subdirectory's config, so the repo's own hooks never fire. It is a real
    executable file, which is why a presence-only test reports it installed and the
    repair keyed off that verdict never runs.

    Each conjunct states a property this repo's gate HAS. Absence of a detected fault is
    not one of them: a file nothing can read exhibits no fault.
    """
    return path.is_file() and path.stat().st_mode & 0o111 != 0 and is_root_bound_prek_hook(path)


def probe_git_hooks(repo: Path) -> GitHooksProbe:
    """Probe whether *repo*'s checkout has the required git hooks installed.

    Resolves the git COMMON dir, so probing a worktree reports the shared state
    the whole family inherits.
    """
    try:
        common_dir = git_common_dir(repo)
    except OSError:
        # A missing `git` binary must read indeterminate: `GitHooksInstaller.install` does not
        # wrap this, and `t3 setup` runs under `set -e`, so the raise would kill container init.
        common_dir = None
    if common_dir is None:
        return GitHooksProbe(checkout=repo, indeterminate_reason=f"{repo} is not a git checkout (git rev-parse failed)")
    default_hooks_dir = (common_dir / "hooks").resolve()
    # The indeterminate return above never reached `pending()` at all, which is what `parked`
    # says on its behalf — its `()` is a default, not an answer.
    quarantined = hook_quarantine.pending(common_dir)

    _code, configured = _git(repo, "config", "--get", "core.hooksPath")
    if configured and _resolve(repo, configured) != default_hooks_dir:
        return GitHooksProbe(
            checkout=repo,
            hooks_dir=_resolve(repo, configured),
            custom_hooks_path=configured,
            quarantined=quarantined,
            common_dir=common_dir,
        )

    missing = tuple(name for name in REQUIRED_HOOK_NAMES if not _is_installed_hook(default_hooks_dir / name))
    return GitHooksProbe(
        checkout=repo,
        hooks_dir=default_hooks_dir,
        missing=missing,
        quarantined=quarantined,
        common_dir=common_dir,
    )


def expects_hooks(repo: Path) -> bool:
    """True when *repo* declares prek hooks — the honest "this repo wants gates" predicate."""
    return root_config(repo) is not None


def probe_checkouts(checkouts: Iterable[Path]) -> list[GitHooksProbe]:
    """Probe every prek-managed checkout in *checkouts*, one verdict per git hooks dir.

    Checkouts sharing a git common dir share a verdict, so the family collapses
    to one probe. A checkout that declares no prek config is skipped — it has no
    hooks to be missing. Order follows first appearance, so the caller's
    most-authoritative checkout leads the report.
    """
    probes: list[GitHooksProbe] = []
    seen: set[Path] = set()
    for checkout in checkouts:
        try:
            managed = expects_hooks(checkout)
        except OSError as exc:
            probes.append(GitHooksProbe(checkout=checkout, indeterminate_reason=str(exc)))
            continue
        if not managed:
            continue
        probe = probe_git_hooks(checkout)
        if probe.hooks_dir is not None:
            if probe.hooks_dir in seen:
                continue
            seen.add(probe.hooks_dir)
        probes.append(probe)
    return probes


def format_remediation(probe: GitHooksProbe) -> list[str]:
    """Remediation lines for each missing hook and each parked operator hook. Pure/print-free.

    Two independent findings, so two independent sections: a fully-installed clone can still
    be holding a pre-existing gate that is no longer running.

    An indeterminate probe yields nothing: ``_check_git_hooks_installed`` reads a line here as
    a hard doctor FAIL, and a checkout nothing could inspect has no finding to attribute.
    """
    if probe.indeterminate_reason is not None:
        return []
    return _missing_hook_lines(probe) + _quarantine_lines(probe)


def _missing_hook_lines(probe: GitHooksProbe) -> list[str]:
    if not probe.missing:
        return []
    lines = [
        (
            f"{probe.checkout} is not running its git hooks — {', '.join(probe.missing)} "
            f"absent or bound to another config in {probe.hooks_dir}:"
        )
    ]
    lines.extend(f"  {name} — carries {GATES_BY_HOOK[name]}" for name in probe.missing)
    lines.append(
        f"Every worktree sharing this git dir pushes ungated until they are installed. "
        f"Install them with: {INSTALL_COMMAND}"
    )
    return lines


def _quarantine_lines(probe: GitHooksProbe) -> list[str]:
    finding = hook_quarantine.parked_finding(probe.parked, probe.common_dir)
    return [] if finding is None else [f"{probe.checkout}: {finding}"]


__all__ = [
    "GATES_BY_HOOK",
    "INSTALL_COMMAND",
    "REQUIRED_HOOK_NAMES",
    "GitHooksProbe",
    "expects_hooks",
    "format_remediation",
    "probe_checkouts",
    "probe_git_hooks",
]
