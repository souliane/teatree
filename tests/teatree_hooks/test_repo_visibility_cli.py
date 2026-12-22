"""The shell seam resolves visibility on the forge the remote actually lives on.

Visibility consumers must route each probe by the remote host.

These tests drive the real CLI as a subprocess with real ``gh``/``glab`` shims on
``PATH`` (nothing about the routing is mocked) and pin:

- a GitLab remote routes to ``glab`` and resolves -- the regression that made the
    gate unable to classify its own remote,
- a GitHub remote still routes to ``gh`` -- the no-regression control,
- an unresolvable remote yields ``UNKNOWN``, the fail-safe the gate must read as
    "keep scanning" rather than "skip",
- the verdict is cached per slug, so a repeat push pays no probe at all.

The ``UNKNOWN`` row is the anti-vacuity guard: it proves a resolved verdict comes
from the probe actually answering, not from the CLI defaulting to something
permissive.
"""

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from teatree.hooks._repo_visibility import slug_for_remote_url

REPO_ROOT = Path(__file__).resolve().parents[2]

_GITLAB_REMOTE = "git@gitlab.com:acme-eng/inner/widget.git"
_GITHUB_REMOTE = "https://github.com/acme/widget.git"


def _write_shim(bin_dir: Path, name: str, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / name
    shim.write_text(body, encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return shim


def _forge_shims(bin_dir: Path, *, gh_visibility: str = "PUBLIC", glab_visibility: str = "private") -> Path:
    """Real ``gh``/``glab`` shims that also RECORD which one was invoked."""
    log = bin_dir / "invocations.log"
    _write_shim(
        bin_dir,
        "gh",
        "#!/usr/bin/env bash\n"
        f'echo "gh $*" >> "{log}"\n'
        'if [[ "$*" == *"repo view"* && "$*" == *"visibility"* ]]; then\n'
        f'  echo "{gh_visibility}"\n'
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
    )
    _write_shim(
        bin_dir,
        "glab",
        "#!/usr/bin/env bash\n"
        f'echo "glab $*" >> "{log}"\n'
        'if [[ "$*" == *"api"* && "$*" == *"projects/"* ]]; then\n'
        f'  echo \'{{"visibility":"{glab_visibility}"}}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
    )
    return log


def _run_cli(
    remote: str,
    tmp_path: Path,
    bin_dir: Path,
    *,
    data_dir: Path | None = None,
) -> str:
    result = _cli_process(remote, tmp_path, bin_dir, data_dir=data_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _cli_process(
    remote: str,
    tmp_path: Path,
    bin_dir: Path,
    *,
    data_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = _cli_env(tmp_path, bin_dir, data_dir=data_dir)
    return _spawn_cli(remote, env)


def _cli_env(tmp_path: Path, bin_dir: Path, *, data_dir: Path | None = None) -> dict[str, str]:
    return {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        # Isolate the day cache so a verdict never leaks between tests or in
        # from the developer's own machine.
        "T3_DATA_DIR": str(data_dir if data_dir is not None else tmp_path / "state"),
        "PYTHONPATH": str(REPO_ROOT / "src"),
        # No host projection either, so an unreadable store cannot borrow the
        # developer's own published settings as its fallback.
        "XDG_DATA_HOME": str(tmp_path / "xdg"),
    }


def _spawn_cli(remote: str, env: dict[str, str], *flags: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "teatree.hooks.repo_visibility_cli", *flags, remote],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


class TestVisibilityRoutesToTheRemotesOwnForge:
    def test_gitlab_remote_resolves_via_glab(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        log = _forge_shims(bin_dir, glab_visibility="private")

        assert _run_cli(_GITLAB_REMOTE, tmp_path, bin_dir) == "PRIVATE"
        assert "glab" in log.read_text(encoding="utf-8")

    def test_gitlab_remote_never_asks_github(self, tmp_path: Path) -> None:
        """The exact defect: a GitLab remote sent to ``gh`` can never resolve."""
        bin_dir = tmp_path / "bin"
        log = _forge_shims(bin_dir, glab_visibility="private")

        _run_cli(_GITLAB_REMOTE, tmp_path, bin_dir)

        assert not any(line.startswith("gh ") for line in log.read_text(encoding="utf-8").splitlines())

    def test_github_remote_still_resolves_via_gh(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        log = _forge_shims(bin_dir, gh_visibility="PUBLIC")

        assert _run_cli(_GITHUB_REMOTE, tmp_path, bin_dir) == "PUBLIC"
        assert any(line.startswith("gh ") for line in log.read_text(encoding="utf-8").splitlines())

    @pytest.mark.parametrize(
        "remote",
        [
            "not-a-remote",
            "",
            "https://example.invalid/",
        ],
    )
    def test_unresolvable_remote_is_unknown(self, remote: str, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        _forge_shims(bin_dir)

        assert _run_cli(remote, tmp_path, bin_dir) == "UNKNOWN"

    def test_absent_forge_cli_is_unknown_not_public(self, tmp_path: Path) -> None:
        """No forge tool must yield the fail-safe UNKNOWN, never a permissive verdict."""
        empty_bin = tmp_path / "empty-bin"
        empty_bin.mkdir()

        assert _run_cli(_GITLAB_REMOTE, tmp_path, empty_bin) == "UNKNOWN"


class TestVisibilityVerdictIsCachedPerRemote:
    def test_second_resolution_makes_no_probe(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        log = _forge_shims(bin_dir, glab_visibility="private")

        assert _run_cli(_GITLAB_REMOTE, tmp_path, bin_dir) == "PRIVATE"
        probes_after_first = len(log.read_text(encoding="utf-8").splitlines())
        assert _run_cli(_GITLAB_REMOTE, tmp_path, bin_dir) == "PRIVATE"

        assert len(log.read_text(encoding="utf-8").splitlines()) == probes_after_first

    def test_cache_is_keyed_by_host_qualified_slug(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        _forge_shims(bin_dir, glab_visibility="private")
        _run_cli(_GITLAB_REMOTE, tmp_path, bin_dir)

        cache = json.loads((tmp_path / "state" / "repo-visibility-cache.json").read_text(encoding="utf-8"))

        assert "gitlab.com/acme-eng/inner/widget" in cache


def _failing_forge_shims(bin_dir: Path) -> Path:
    """``gh``/``glab`` that are PRESENT but never answer — a timed-out probe's shape."""
    log = bin_dir / "invocations.log"
    for tool in ("gh", "glab"):
        _write_shim(bin_dir, tool, f'#!/usr/bin/env bash\necho "{tool} $*" >> "{log}"\nexit 1\n')
    return log


class TestUrlRemotesRouteOnTheirHostAlone:
    """A ``scheme://`` remote's userinfo and port are not part of the repo's identity.

    ``ssh://git@gitlab.com/...`` normalised to ``git@gitlab.com/...``, a host
    segment no forge route recognises, so a private GitLab remote spelled that way
    (or ``ssh://...:2222/...`` on a self-hosted forge, or a credentialed
    ``https://`` CI remote) never reached ``glab`` and stayed UNKNOWN, while the
    SCP spelling of the very same remote resolved PRIVATE.
    """

    @pytest.mark.parametrize(
        "remote",
        [
            "ssh://git@gitlab.com/acme-eng/inner/widget.git",
            "ssh://git@gitlab.example.org:2222/acme-eng/inner/widget.git",
            "https://oauth2:tok3n-placeholder@gitlab.com/acme-eng/inner/widget.git",  # privacy-scan:allow fixture
        ],
        ids=["ssh-url", "ssh-url-port", "https-userinfo"],
    )
    def test_private_gitlab_url_remote_resolves_via_glab(self, remote: str, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        log = _forge_shims(bin_dir, glab_visibility="private")

        assert _run_cli(remote, tmp_path, bin_dir) == "PRIVATE"
        assert "glab api projects/acme-eng%2Finner%2Fwidget" in log.read_text(encoding="utf-8")

    def test_a_credential_in_the_url_never_reaches_the_cache(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        _forge_shims(bin_dir, glab_visibility="private")

        _run_cli(
            "https://oauth2:tok3n-placeholder@gitlab.com/acme-eng/inner/widget.git", tmp_path, bin_dir
        )  # privacy-scan:allow fixture

        cache = (tmp_path / "state" / "repo-visibility-cache.json").read_text(encoding="utf-8")
        assert "tok3n-placeholder" not in cache
        assert "gitlab.com/acme-eng/inner/widget" in json.loads(cache)

    @pytest.mark.parametrize(
        "remote", ["file:///srv/git/widget.git", "ssh://[::1/widget.git"], ids=["no-host", "malformed"]
    )
    def test_a_url_without_a_parsable_network_host_has_no_slug(self, remote: str) -> None:
        """Anti-vacuity: only a real network host is rewritten into a slug; anything else names none."""
        assert slug_for_remote_url(remote) == ""


def _plant_cached_verdict(data_dir: Path, remote: str, verdict: str) -> None:
    """Write a fresh verdict for *remote* into the host-wide visibility cache, as any process of this user can."""
    data_dir.mkdir(parents=True, exist_ok=True)
    entry = {"ts": time.time(), "visibility": verdict}
    (data_dir / "repo-visibility-cache.json").write_text(
        json.dumps({slug_for_remote_url(remote): entry}), encoding="utf-8"
    )


class TestTheLiveFlagTakesOnlyTheForgesAnswer:
    """The push path asks with ``--live``: a local file, however fresh, cannot say a repository is private.

    The day cache lives in a file a pusher can write directly, so it may not skip a leak scan. Only the forge's
    answer to a probe made now establishes PRIVATE; anything else is UNKNOWN, which the gate reads as "scan".
    """

    def _live(self, remote: str, tmp_path: Path, bin_dir: Path) -> str:
        result = _spawn_cli(remote, _cli_env(tmp_path, bin_dir), "--live")
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    def test_a_planted_private_cache_entry_is_what_the_default_mode_believes(self, tmp_path: Path) -> None:
        """Anti-vacuity: the plant works on the default path, so the live-mode refusal below is the flag's."""
        bin_dir = tmp_path / "bin"
        _forge_shims(bin_dir, gh_visibility="PUBLIC")
        _plant_cached_verdict(tmp_path / "state", _GITHUB_REMOTE, "PRIVATE")

        assert _run_cli(_GITHUB_REMOTE, tmp_path, bin_dir) == "PRIVATE"

    def test_a_planted_private_cache_entry_does_not_outvote_the_forge(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        _forge_shims(bin_dir, gh_visibility="PUBLIC")
        _plant_cached_verdict(tmp_path / "state", _GITHUB_REMOTE, "PRIVATE")

        assert self._live(_GITHUB_REMOTE, tmp_path, bin_dir) == "PUBLIC"

    def test_a_planted_private_cache_entry_is_not_an_answer_when_the_forge_is_silent(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        _failing_forge_shims(bin_dir)
        _plant_cached_verdict(tmp_path / "state", _GITHUB_REMOTE, "PRIVATE")

        assert self._live(_GITHUB_REMOTE, tmp_path, bin_dir) == "UNKNOWN"

    def test_the_forges_own_private_answer_is_believed(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        _forge_shims(bin_dir, glab_visibility="private")

        assert self._live(_GITLAB_REMOTE, tmp_path, bin_dir) == "PRIVATE"

    def test_it_neither_reads_nor_writes_the_cache(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        _forge_shims(bin_dir, glab_visibility="private")

        self._live(_GITLAB_REMOTE, tmp_path, bin_dir)

        assert not (tmp_path / "state" / "repo-visibility-cache.json").exists()
