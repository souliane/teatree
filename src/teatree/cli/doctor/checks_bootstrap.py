"""Fresh-box bootstrap-hardening doctor checks.

Two gates that turn silent late failures on a freshly-provisioned or migrated
box into loud, up-front ones:

- :func:`_check_git_hooks_installed` — a checkout whose git hooks were never
    installed pushes with the whole local gate layer absent. A hard FAIL naming the
    missing hooks; a deliberate ``core.hooksPath`` override only WARNs.
- :func:`_check_provision_concurrency_from_host` — a stale small-box
    ``provision_max_concurrency`` pin throttling a more capable host. It only
    auto-clears a pin the ENTRYPOINT seeded (never an operator's deliberate one),
    and only under ``t3 doctor --repair`` — a plain ``t3 doctor`` never mutates.

An inspection error never aborts the whole doctor run: the hook check fails naming it, the
concurrency autofix warns.
"""

import typer

from teatree.cli.doctor.crashed_check import crashed_check


def _check_git_hooks_installed() -> bool:
    """FAIL when ANY checkout teatree commits from has no git hooks installed, or a parked one.

    A ``.git/hooks`` holding only ``*.sample`` files is a silent-broken install of
    the same class as the PAT scopes: every push from that checkout — and from
    every worktree sharing its git dir — runs with the local gate layer absent.
    The check spans every discovered checkout precisely because the real failure is
    hooks landing in one clone while work happens in another: judging only the
    installed clone reads green while another pushes ungated. A deliberate
    ``core.hooksPath`` override is reported, never failed on.

    A pre-existing hook parked out of ``prek install -f``'s way is the second finding, and
    it needs no code here: ``format_remediation`` reads the same quarantine the installer
    line does, so the repair and the verification cannot disagree about it.
    """
    from teatree.core.gates.git_checkouts import discover_checkouts
    from teatree.core.gates.git_hooks_preflight import format_remediation, probe_checkouts

    try:
        probes = probe_checkouts(discover_checkouts())
    except Exception as exc:  # noqa: BLE001 — a probe failure warns and passes, never blocks doctor
        return crashed_check("Git hooks", exc)

    ok = True
    for probe in probes:
        if probe.custom_hooks_path is not None:
            typer.echo(
                f"WARN  {probe.checkout}: core.hooksPath points at {probe.custom_hooks_path} — teatree leaves "
                f"that directory to you and cannot verify the commit/push gates are installed there."
            )
        remediation = format_remediation(probe)
        ok = ok and not remediation
        for line in remediation:
            typer.echo(f"FAIL  {line}")
    return ok


def _check_provision_concurrency_from_host(*, repair: bool = False) -> bool:
    """Surface — and under ``--repair`` clear — a stale entrypoint-seeded concurrency pin.

    A box migrated onto more cores must not silently keep an old box's
    hard-serialized ``provision_max_concurrency`` pin. When the DB carries a pin
    STRICTLY BELOW the host-derived auto value (``nCPU/2``, cgroup-aware):

    * a pin the ENTRYPOINT seeded and the operator never touched (``seeded_by
        == entrypoint`` AND ``value == seed_value``) is a stale-migration
        artifact — cleared under ``repair=True`` so the runtime auto-derives,
        WARNed otherwise;
    * a pin with any other provenance is an operator's deliberate choice —
        WARNed, NEVER deleted, regardless of ``repair``.

    A plain ``t3 doctor`` (``repair=False``) therefore NEVER mutates the DB. A pin
    at/above the host auto, or no pin, passes silently. Reads the ORM, so it runs
    post-``ensure_django``. Crash-proof. Always returns ``True`` — surfacing-only.
    """
    from teatree.core.models.config_setting import ENTRYPOINT_SEEDER, GLOBAL_SCOPE, ConfigSetting
    from teatree.utils.ram_probe import default_provision_concurrency

    try:
        row = ConfigSetting.objects.filter(scope=GLOBAL_SCOPE, key="provision_max_concurrency").first()
        if row is None:
            return True
        pinned = row.value
        if not isinstance(pinned, int) or isinstance(pinned, bool) or pinned <= 0:
            return True
        host_auto = default_provision_concurrency()
        if pinned >= host_auto:
            return True
        entrypoint_seeded = row.seeded_by == ENTRYPOINT_SEEDER and row.value == row.seed_value
        if not entrypoint_seeded:
            typer.echo(
                f"WARN  provision_max_concurrency={pinned} is pinned below this host's auto-derived "
                f"{host_auto} (nCPU/2), but the pin was NOT set by the deploy seed — it looks like a "
                f"deliberate operator choice, so it is left untouched. Clear it with "
                f"`t3 <overlay> config_setting clear provision_max_concurrency` if it is stale."
            )
            return True
        if repair:
            ConfigSetting.objects.clear("provision_max_concurrency")
            typer.echo(
                f"WARN  Cleared a stale entrypoint-seeded provision_max_concurrency={pinned} pin below this "
                f"host's auto-derived {host_auto} (nCPU/2) — it hard-serialized provisioning carried over "
                f"from a smaller box. Concurrency now auto-derives from the host; re-pin explicitly with "
                f"`t3 <overlay> config_setting set provision_max_concurrency <N>` if intended."
            )
        else:
            typer.echo(
                f"WARN  A stale entrypoint-seeded provision_max_concurrency={pinned} pin is below this host's "
                f"auto-derived {host_auto} (nCPU/2). Run `t3 doctor check --repair` to clear it so concurrency "
                f"auto-derives from the host."
            )
    except Exception as exc:  # noqa: BLE001 — a doctor check must never crash the run
        typer.echo(f"WARN  provision-concurrency check crashed: {exc.__class__.__name__}: {exc}")
    return True


def run_bootstrap_checks(*, repair: bool = False) -> bool:
    """Run every bootstrap-hardening check; return ``False`` iff a hard gate fails.

    Only the git-hooks gate affects the verdict — the concurrency autofix is
    surfacing-only and always passes. Every check runs
    before the verdict is returned, so one failure never masks another's output. Runs
    post-``ensure_django`` (the concurrency autofix reads the
    ORM). ``repair`` gates the concurrency autofix's one mutation: a plain
    ``t3 doctor`` (``repair=False``) inspects and WARNs but NEVER writes.
    """
    hooks_ok = _check_git_hooks_installed()
    _check_provision_concurrency_from_host(repair=repair)
    return hooks_ok


__all__ = [
    "_check_git_hooks_installed",
    "_check_provision_concurrency_from_host",
    "run_bootstrap_checks",
]
