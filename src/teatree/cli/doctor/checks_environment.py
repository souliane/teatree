"""``_check_*`` probes for clone/install/venv hygiene invoked by `t3 doctor check`.

Each helper is narrow (single concern, single ``typer.echo`` path) and returns
``bool`` for pass/fail aggregation by :func:`teatree.cli.doctor.run_checks.run_doctor_checks`.
"""

from pathlib import Path

import typer

from teatree.cli.doctor.crashed_check import crashed_check
from teatree.setting_prefix import retired_names_refusal


def _check_no_retired_setting_names() -> bool:
    if refusal := retired_names_refusal():
        typer.echo(f"FAIL  {refusal}")
        return False
    return True


def _check_entrypoint_is_primary_clone() -> bool:
    """FAIL when the running ``t3`` entrypoint is anchored to a worktree.

    The installed long-lived ``t3`` must import ``teatree`` from the primary
    clone. A stale editable ``.pth`` anchored to a worktree makes the resident
    code resolve a per-worktree isolated DB (``paths.DATA_DIR_AUTO_ISOLATED``
    is then ``True``) while the loop and canonical state live in the true
    canonical DB — work silently vanishes. This is a hard FAIL, not a WARN,
    naming the offending worktree, both DB paths, and the remediation.

    Reads the live :mod:`teatree.paths` attributes (resolved at that module's
    import time from the entrypoint's on-disk location), so it reports the
    state of the process actually running ``t3 doctor``.
    """
    import teatree
    from teatree import paths

    if not paths.DATA_DIR_AUTO_ISOLATED:
        return True
    # ``teatree.__file__`` is ``<source-root>/src/teatree/__init__.py``; the source
    # root is its third parent (matches ``paths.teatree_source_root``).
    repo_root = Path(teatree.__file__).resolve().parents[2]
    typer.echo(
        f"FAIL  Entrypoint is anchored to a worktree, not the primary clone: {repo_root}. "
        f"The installed t3 resolves the isolated data dir {paths.DATA_DIR} instead of the canonical "
        f"one — logs and handoff files silently diverge. Run `t3` from "
        f"the factory's installed tree, not from a worktree, then re-run `t3 doctor check`.",
    )
    return False


def _check_skills() -> bool:
    ok = True
    claude_skills = Path.home() / ".claude" / "skills"
    if claude_skills.is_dir():
        from teatree.skill_support.schema import validate_directory

        errors, warnings = validate_directory(claude_skills)
        for warning in warnings:
            typer.echo(f"WARN  {warning}")
        for error in errors:
            typer.echo(f"FAIL  {error}")
            ok = False
        if not errors:
            skill_count = sum(1 for d in claude_skills.iterdir() if d.is_dir() and (d / "SKILL.md").is_file())
            typer.echo(f"OK    {skill_count} skill(s) validated")
    return ok


def _check_stale_uv_venv() -> bool:
    """Detect + clean an empty uv-built ``.venv`` in a Pipfile-managed clone.

     A clone carrying a ``Pipfile`` that also holds an in-project ``.venv`` built
     by uv with nothing installed is a wrong-toolchain artifact — it shadows
     pipenv's managed venvs and poisons both ``uv run`` and ``pipenv run``. Walks
     every repo the other repo-scoped doctor gates audit (:func:`~teatree.cli.doctor.known_repos.collect_repos`),
     removes each offending ``.venv``, and WARNs. A *successful* removal is a WARN
     that keeps the run GREEN (the problem is fixed; a WARN is surfacing-only and
     is not extracted into the watchdog's FAIL-line DM). A removal that FAILS is a
     hard FAIL — the poisoned venv persists, so it must not be silent success.
    Removal makes the next run a no-op (idempotent).
    """
    import shutil

    from teatree.cli.doctor.known_repos import collect_repos
    from teatree.utils.venv_artifacts import find_stale_uv_venv

    ok = True
    for _name, repo in collect_repos():
        try:
            stale = find_stale_uv_venv(repo)
            if stale is None:
                continue
            shutil.rmtree(stale)
            typer.echo(
                f"WARN  Removed empty uv-built .venv shadowing pipenv in {repo} ({stale.name}). "
                "It poisoned both `uv run` and `pipenv run`; pipenv will rebuild its own venv."
            )
        except OSError as exc:
            typer.echo(
                f"FAIL  Could not remove empty uv-built .venv in {repo}: {exc}. "
                "Delete it manually (`rm -rf .venv`), then re-run `t3 doctor check`."
            )
            ok = False
    return ok


def _check_venv_interpreter_is_this_host() -> bool:
    """FAIL when a repo's ``.venv`` records an interpreter this host cannot run.

    A ``.venv`` inside a bind mount is written by whichever side ran ``uv`` last, so it
    can come to record the other side's interpreter. Nothing then reports a broken
    environment: the next ``uv run`` silently DELETES and rebuilds it, and on the mount
    that removal can fail half-done (``Directory not empty``) and leave a truncated
    install that still imports — the repoint surfaces as unrelated gates going red. A
    FAIL rather than a WARN because this check deliberately does not repair: the repair
    (``uv sync`` at the workspace root) is the very operation that destroys the
    environment when it is run without intent.
    """
    import sys

    from teatree.cli.doctor.known_repos import collect_repos
    from teatree.utils.venv_artifacts import foreign_venv_interpreter

    ok = True
    for _name, repo in collect_repos():
        reason = foreign_venv_interpreter(repo / ".venv", platform=sys.platform)
        if reason is None:
            continue
        typer.echo(
            f"FAIL  {repo}/.venv was built for another host — {reason}. `uv run` will not "
            "repair it, it will DELETE and rebuild it, and on a bind mount that can fail "
            "half-done and leave a truncated environment that still imports. Rebuild it "
            "deliberately with `uv sync` at the workspace root (retry if the VM still holds "
            "a file), then re-run `t3 doctor check`."
        )
        ok = False
    return ok


def _check_project_venv_editable_pths() -> bool:
    """FAIL when a project ``.venv`` teatree knows of carries a ``.pth`` naming a gone dir.

    An editable install that landed in a SHARED venv dangles once its checkout is reaped,
    and every import through that venv then breaks with ``ModuleNotFoundError``. Report-only:
    a project venv's ``.pth`` set is its own ``uv sync``'s to rebuild, never this check's.
    """
    from teatree.cli.doctor.known_repos import collect_repos
    from teatree.utils.editable_pth import SitePackages, host_root_for_checkout

    repos = [repo for _name, repo in collect_repos()]
    roots = dict.fromkeys([*repos, *(host for repo in repos if (host := host_root_for_checkout(repo)) is not None)])
    ok = True
    for root in roots:
        try:
            site = SitePackages.of_project(root)
            dangling = site.dangling_entries() if site is not None else ()
        except OSError as exc:
            typer.echo(f"WARN  Could not read the .pth files of {root}/.venv: {exc}")
            continue
        for pth, missing in dangling:
            typer.echo(
                f"FAIL  {pth}: {missing} does not exist — an editable install left this venv naming a "
                f"reaped checkout, so imports through it fail. Repair: uv sync --directory {root} --reinstall"
            )
            ok = False
    return ok


def _configured_review_skill_gaps() -> list[str]:
    """A FAIL line per configured review skill that resolves to no installed skill.

    Enumerates every registered overlay's effective ``architectural_review_skill``
    (only when the always-on cadence is not disabled for that overlay),
    ``review_skill`` (only when the project opted in by setting it non-empty — but an
    EMPTY primary alongside configured alternates is itself a FAIL, since an alternate
    substitutes for a primary and cannot stand in for one nobody set), and
    each ``review_skill_alternates`` entry, then confirms each name resolves to an
    installed ``SKILL.md`` in the canonical skill set — the same enumeration
    :mod:`teatree.skill_support.ref_validator` uses for dangling references. A name
    that will actually be dispatched but resolves to nothing is a renamed or
    missing skill, caught at the live config site rather than the ``agents/*.md`` sites the reference validator
    already covers.
    """
    from teatree.config import discover_overlays, get_effective_settings
    from teatree.skill_support.demands import ARCHITECTURAL_REVIEW_SKILL
    from teatree.skill_support.ref_validator import canonical_skill_names, default_search_dirs, resolves_to_canonical

    canonical = canonical_skill_names(default_search_dirs())
    overlay_names: list[str | None] = [entry.name for entry in discover_overlays()] or [None]
    gaps: list[str] = []
    for overlay_name in overlay_names:
        settings = get_effective_settings(overlay_name)
        primary = settings.review_skill.strip()
        alternates = [name.strip() for name in settings.review_skill_alternates if name.strip()]
        configured: list[tuple[str, str]] = [("review_skill", primary)]
        configured.extend(("review_skill_alternates", name) for name in alternates)
        configured.append(("architectural_review_skill", ARCHITECTURAL_REVIEW_SKILL))
        scope = overlay_name or "(active overlay)"
        if not primary and alternates:
            gaps.append(
                f"FAIL  Configured review_skill is EMPTY (overlay {scope}) while review_skill_alternates "
                f"names {', '.join(repr(name) for name in alternates)} — an alternate substitutes for a "
                f"primary reviewer. Without one, dispatch ignores the alternates. "
                f"Fix: set `review_skill` for this overlay, or clear its alternates, then re-run "
                f"`t3 doctor check`."
            )
        for label, skill in configured:
            if skill and not resolves_to_canonical(skill, canonical):
                gaps.append(
                    f"FAIL  Configured {label}={skill!r} (overlay {scope}) resolves to no installed skill — "
                    f"the review discipline that depends on it dispatches empty. Fix: re-run `t3 setup`, "
                    f"which installs both the manifest-declared skills and everything the overlays' "
                    f"declared skill sources publish, then re-run `t3 doctor check`."
                )
    return gaps


def _check_configured_review_skills() -> bool:
    """FAIL when a configured review-skill name doesn't resolve to an installed skill.

    The gap :func:`_check_skills` leaves: it validates only skills that ARE present
    under ``~/.claude/skills`` and is silent when the directory is absent, so a
    ``review_skill`` / ``architectural_review_skill`` configured to a name no skill
    is installed for passes unseen until dispatch. Check the effective values here.

    A read that crashes is a FAIL.
    """
    try:
        gaps = _configured_review_skill_gaps()
    except Exception as exc:  # noqa: BLE001 — a doctor check must never crash the run
        return crashed_check("Configured-review-skill", exc)
    for gap in gaps:
        typer.echo(gap)
    return not gaps
