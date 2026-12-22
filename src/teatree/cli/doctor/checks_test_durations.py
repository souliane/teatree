import typer


def check_test_durations_coverage() -> bool:
    """WARN, never FAIL, when too few test files are recorded for the shard split to be balanced.

    the watchdog DMs the owner every FAIL line of ``t3 doctor check --json``, and a
    shortfall clears only when someone re-records the file, so a FAIL here would be a standing
    nightly page for something no actor caused.
    """
    from teatree.cli.doctor.service import DoctorService
    from teatree.quality import durations_coverage, durations_file

    repo = DoctorService.find_teatree_repo()
    if repo is None:
        return True

    try:
        coverage = durations_coverage.measure_durations_coverage(repo)
    except durations_file.DurationsUnreadableError as exc:
        typer.echo(f"FAIL  Test-shard durations: {exc}")
        typer.echo(f"      Restore `{durations_file.DURATIONS_PATH.as_posix()}` from the last good commit.")
        return False

    if coverage is None:
        return True

    percent = f"{coverage.ratio:.1%}"
    if coverage.is_healthy:
        typer.echo(f"OK    Test-shard durations cover {percent} of the test files")
        return True

    typer.echo(
        f"WARN  Test-shard durations cover only {percent} of the test files "
        f"({coverage.covered_files}/{coverage.test_files}"
        f"{f', {coverage.orphan_keys} recorded key(s) name a deleted file' if coverage.orphan_keys else ''}) — "
        "the shard assignment weighs every unrecorded file as the mean recorded file, so the 12-way split is "
        "balanced only for the fraction it knows, and the shard that draws the slow ones reds "
        "whichever PR is in flight."
    )
    typer.echo(
        f"      Re-record `{durations_file.DURATIONS_PATH.as_posix()}` from the junit reports of recent main pipelines."
    )
    return True
