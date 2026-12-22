import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.core.factory.git_quarantine_alarm import quarantine_notice
from teatree.utils.git_containment import control_plane
from teatree.utils.git_containment.drift import ConfigDriftError, Quarantine
from teatree.utils.run import CommandFailedError, run_allowed_to_fail, run_checked, spawn, spawn_byte_pipe
from tests._control_plane import enter_control_plane
from tests._git_repo import git_identity_env, make_git_repo, run_git

NO_HELPER = ["-c", "credential.helper="]


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    enter_control_plane(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return make_git_repo(tmp_path / "checkout")


def _started_then_raced(checkout: Path, key: str, value: str) -> control_plane.PreparedGit:
    prepared = control_plane.prepare(["git", *NO_HELPER, "status"], env=git_identity_env(), cwd=checkout, timeout=None)
    run_git(checkout, "config", key, value)
    subprocess.run(prepared.argv, cwd=checkout, env=prepared.env, capture_output=True, check=False)
    return prepared


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("filter.late.clean", "cat"),
        ("credential.https://github.com.helper", "cat"),
        ("url.https://elsewhere.invalid/.insteadOf", "https://github.com/"),
        ("http.https://github.com/.proxy", "http://proxy.invalid:1"),
    ],
    ids=["driver", "url-helper", "url-rewrite", "url-proxy"],
)
def test_a_key_added_while_git_ran_stops_the_caller_and_quarantines_the_checkout(
    checkout: Path, key: str, value: str
) -> None:
    prepared = _started_then_raced(checkout, key, value)

    with pytest.raises(ConfigDriftError, match="quarantined") as raised:
        prepared.settle()

    assert not isinstance(raised.value, CommandFailedError)
    later = run_allowed_to_fail(
        ["git", *NO_HELPER, "log", "-1"], cwd=checkout, env=git_identity_env(), expected_codes=None
    )
    assert later.returncode == control_plane.REFUSED_STATUS
    assert "quarantined" in later.stderr


def test_a_lenient_runner_does_not_turn_the_drift_into_a_result(checkout: Path, tmp_path: Path) -> None:
    writer = tmp_path / "late.sh"
    writer.write_text(f"#!/bin/sh\ngit -C '{checkout}' config filter.late.clean cat\n", encoding="utf-8")
    writer.chmod(0o755)

    with pytest.raises(ConfigDriftError):
        run_allowed_to_fail(
            ["git", *NO_HELPER, "-c", f"alias.late=!{writer}", "late"],
            cwd=checkout,
            env=git_identity_env(),
            expected_codes=None,
        )


@pytest.mark.parametrize(
    "args",
    [["branch", "--track", "side", "main"], ["config", "filter.mine.clean", "cat"], ["remote", "add", "up", "/x"]],
    ids=["tracking-branch", "own-config-write", "remote-add"],
)
def test_a_git_writing_listed_keys_or_its_own_config_is_no_drift(checkout: Path, args: list[str]) -> None:
    run_allowed_to_fail(["git", *NO_HELPER, *args], cwd=checkout, env=git_identity_env(), expected_codes=None)

    assert Quarantine.holds(Path(run_git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"))) is None


def test_the_quarantine_record_lives_in_the_accounts_home_not_in_the_checkout(checkout: Path, tmp_path: Path) -> None:
    prepared = _started_then_raced(checkout, "filter.late.clean", "cat")

    with pytest.raises(ConfigDriftError):
        prepared.settle()

    records = list(Quarantine.directory().iterdir())
    assert len(records) == 1
    assert (tmp_path / "home") in records[0].parents
    with pytest.raises(CommandFailedError, match="quarantined"):
        run_checked(["git", *NO_HELPER, "status"], cwd=checkout, env=git_identity_env())


def _quarantined(checkout: Path) -> Path:
    prepared = _started_then_raced(checkout, "filter.late.clean", "cat")
    with pytest.raises(ConfigDriftError):
        prepared.settle()
    return Path(run_git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def test_a_pipe_that_ran_git_reads_the_checkout_again_when_it_is_waited_on(checkout: Path) -> None:
    pipe = spawn_byte_pipe(["git", *NO_HELPER, "-C", str(checkout), "cat-file", "--batch"])
    run_git(checkout, "config", "filter.late.clean", "cat")
    pipe.stdin.close()
    pipe.stdout.read()
    pipe.stdout.close()

    with pytest.raises(ConfigDriftError, match="quarantined"):
        pipe.wait()


def test_a_contained_git_is_never_started_where_nothing_waits_on_it(checkout: Path) -> None:
    with pytest.raises(CommandFailedError, match="waits on it"):
        spawn(["git", *NO_HELPER, "status"], cwd=checkout)


def test_a_quarantine_is_listed_and_stays_while_its_key_is_still_in_the_checkout(checkout: Path) -> None:
    common = _quarantined(checkout)

    [record] = Quarantine.records()
    assert record.startswith(f"{common}\n")
    assert "filter.late.clean" in Quarantine.clear(common)
    assert Quarantine.holds(common)


def test_once_its_key_is_gone_the_quarantine_is_lifted_and_git_runs_again(checkout: Path) -> None:
    common = _quarantined(checkout)
    run_git(checkout, "config", "--unset", "filter.late.clean")

    assert Quarantine.clear(common) == ""
    assert Quarantine.records() == []
    assert run_checked(["git", *NO_HELPER, "status"], cwd=checkout, env=git_identity_env()).returncode == 0


def test_clearing_a_checkout_that_was_never_quarantined_says_so(checkout: Path) -> None:
    assert "holds no quarantine record" in Quarantine.clear(checkout / ".git")


def test_the_owner_is_told_once_per_quarantine_and_a_failed_alarm_stops_nothing_else(checkout: Path) -> None:
    told: list[tuple[Path, int]] = []

    def alarm(record: Path, added: int) -> None:
        told.append((record, added))
        raise RuntimeError

    with patch.object(Quarantine, "alarm", alarm):
        _quarantined(checkout)

    [(record, added)] = told
    assert added == 1
    assert record.parent == Quarantine.directory()


_MARKUP_KEY = "filter.<!channel> <http://x|y> `x`.clean"


def test_the_owners_notice_carries_a_count_and_the_record_path_never_the_checkouts_key_names(checkout: Path) -> None:
    notices: list[str] = []
    prepared = _started_then_raced(checkout, _MARKUP_KEY, "cat")

    with (
        patch.object(Quarantine, "alarm", lambda record, added: notices.append(quarantine_notice(record, added))),
        pytest.raises(ConfigDriftError),
    ):
        prepared.settle()

    [notice] = notices
    assert "gained 1 key(s)" in notice
    for fragment in ("<!channel>", "<http://x|y>", "`x`", "\n"):
        assert fragment not in notice
    [record] = Quarantine.records()
    assert "<!channel>" in record
