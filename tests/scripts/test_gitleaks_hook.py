"""Tests for ``scripts/hooks/gitleaks.py``.

The hook hands the process to gitleaks, which runs git ITSELF — so the wrapper
cannot pass ``--src-prefix`` the way a script calling ``git diff`` directly can.
The only seam left is git's env-config protocol, and what it defends is the
allowlist: gitleaks keys a finding to the ``+++ b/<path>`` header and strips one
leading component, so under ``diff.noprefix=true`` it eats a real directory and
an anchored ``.gitleaks.toml`` path never matches. Measured on the live staged
tree: 7 findings against 0, one env away.

CI never sees this — a fresh container has no global git config — so the defect
is invisible to every lane and fires only on a developer's machine.
"""

import contextlib
import errno
import hashlib
import http.client
import importlib.util
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from tests._scoped_sleep import sleep_recorded

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "hooks" / "gitleaks.py"

_spec = importlib.util.spec_from_file_location("gitleaks_hook", SCRIPT)
assert _spec is not None
assert _spec.loader is not None
gitleaks_hook = importlib.util.module_from_spec(_spec)
sys.modules["gitleaks_hook"] = gitleaks_hook
_spec.loader.exec_module(gitleaks_hook)

force_standard_diff_prefixes = gitleaks_hook.force_standard_diff_prefixes

STAGED_FILE = "scripts/sonar_check.sh"


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True, env=env).stdout


def _env_without_inherited_git_config() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG")}


def _seed_repo(repo: Path, rel_path: str, body: str) -> None:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@e.st")
    _git(repo, "config", "user.name", "t")
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    _git(repo, "add", rel_path)


class TestDiffPrefixesAreForced:
    @pytest.mark.parametrize("noprefix", ["true", "false"])
    def test_header_keeps_its_b_prefix_whatever_the_local_git_config(self, tmp_path: Path, noprefix: str) -> None:
        r"""Regression: ``diff.noprefix`` must not shift the path gitleaks allowlists.

        This is the whole defect. With the prefix absent, gitleaks' one-component
        strip removes ``overlay/`` and the file reaches the allowlist as
        ``scripts/sonar_check.sh`` — against an anchored
        ``^scripts/sonar_check\.sh$`` that never matches, so a legitimate
        suppression silently stops applying and the commit gate blocks on findings
        it was configured to ignore.
        """
        _seed_repo(tmp_path, STAGED_FILE, 'curl -u "$SONAR_TOKEN":\n')
        _git(tmp_path, "config", "diff.noprefix", noprefix)

        env = _env_without_inherited_git_config()
        force_standard_diff_prefixes(env)

        assert f"+++ b/{STAGED_FILE}" in _git(tmp_path, "diff", "--cached", env=env)

    def test_a_callers_own_git_config_entries_survive(self) -> None:
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "t"}
        force_standard_diff_prefixes(env)

        assert env["GIT_CONFIG_KEY_0"] == "user.name"
        assert env["GIT_CONFIG_VALUE_0"] == "t"
        assert env["GIT_CONFIG_COUNT"] == "4"
        assert {env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_KEY_2"], env["GIT_CONFIG_KEY_3"]} == {
            "diff.noprefix",
            "diff.srcPrefix",
            "diff.dstPrefix",
        }

    def test_an_unparseable_count_does_not_wedge_the_gate(self) -> None:
        """A malformed inherited count must not raise — that would kill the secret gate."""
        env = {"GIT_CONFIG_COUNT": "not-a-number"}
        force_standard_diff_prefixes(env)

        assert env["GIT_CONFIG_COUNT"] == "3"

    def test_a_negative_count_still_leaves_every_forced_key_readable(self) -> None:
        """The malformed count that PARSES is the dangerous one.

        It yields a valid-looking config git reads without complaint, while the key written
        below index 0 sits outside the range the new count declares — so the wrapper's whole
        purpose, forcing ``diff.noprefix=false``, is dropped in silence instead of loudly.
        """
        env = {"GIT_CONFIG_COUNT": "-1"}
        force_standard_diff_prefixes(env)

        readable = {env[f"GIT_CONFIG_KEY_{index}"] for index in range(int(env["GIT_CONFIG_COUNT"]))}
        assert readable == {"diff.noprefix", "diff.srcPrefix", "diff.dstPrefix"}


DROPPED_CONNECTION = "Remote end closed connection without response"


class _ClosedThenServed:
    """The network boundary: *failures* dropped connections, then the real archive."""

    def __init__(self, payload: bytes, failures: int) -> None:
        self.payload = payload
        self.failures = failures
        self.attempts = 0

    def __call__(self, *_args: object, **_kwargs: object) -> contextlib.closing[io.BytesIO]:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise http.client.RemoteDisconnected(DROPPED_CONNECTION)
        return contextlib.closing(io.BytesIO(self.payload))


PINNED_BODY = b"#!/bin/sh\nexit 0\n"


def _tarball(body: bytes = PINNED_BODY) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        member = tarfile.TarInfo("gitleaks")
        member.size = len(body)
        archive.addfile(member, io.BytesIO(body))
    return buffer.getvalue()


PINNED_ARCHIVE = _tarball()


def _pin_the_archive(monkeypatch: pytest.MonkeyPatch, installer: object) -> None:
    slug = installer.platform_slug
    monkeypatch.setitem(gitleaks_hook.ARCHIVE_SHA256, slug, hashlib.sha256(PINNED_ARCHIVE).hexdigest())
    monkeypatch.setitem(gitleaks_hook.BINARY_SHA256, slug, hashlib.sha256(PINNED_BODY).hexdigest())


def test_install_is_atomic_when_the_cache_and_system_temp_directory_are_on_different_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installer = gitleaks_hook.PinnedGitleaks(gitleaks_hook.GITLEAKS_VERSION, tmp_path)
    release = _ClosedThenServed(PINNED_ARCHIVE, failures=0)
    _pin_the_archive(monkeypatch, installer)
    monkeypatch.setattr(gitleaks_hook.urllib.request, "urlopen", release)
    replace = os.replace

    def replace_across_mounts(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        if Path(source).is_relative_to(tmp_path) != Path(target).is_relative_to(tmp_path):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        replace(source, target)

    monkeypatch.setattr(os, "replace", replace_across_mounts)

    binary = installer.install()

    assert binary.read_bytes() == PINNED_BODY
    assert os.access(binary, os.X_OK)
    assert installer.install() == binary
    assert release.attempts == 1


class TestTheReleaseDownloadSurvivesADroppedConnection:
    """GitHub's release CDN closes connections under load, and one GET had to carry it.

    The lane this kills is ``stage: lint``, and GitLab skips every later stage behind a
    failed one — so a single dropped TCP connection does not just lose the secret scan,
    it hides the whole test stage, which then reads as "not run" rather than "red".
    """

    @pytest.fixture
    def pinned(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        installer = gitleaks_hook.PinnedGitleaks(gitleaks_hook.GITLEAKS_VERSION, tmp_path)
        _pin_the_archive(monkeypatch, installer)
        with sleep_recorded():
            yield installer

    def test_a_dropped_connection_is_retried_until_the_archive_arrives(
        self, pinned, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release = _ClosedThenServed(PINNED_ARCHIVE, failures=2)
        monkeypatch.setattr(gitleaks_hook.urllib.request, "urlopen", release)

        binary = pinned.install()

        assert release.attempts == 3
        assert os.access(binary, os.X_OK)

    def test_a_connection_that_never_opens_exits_with_a_message_naming_the_attempts(
        self, pinned, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        release = _ClosedThenServed(PINNED_ARCHIVE, failures=gitleaks_hook.DOWNLOAD_ATTEMPTS)
        monkeypatch.setattr(gitleaks_hook.urllib.request, "urlopen", release)

        with pytest.raises(SystemExit) as exc_info:
            pinned.install()

        assert release.attempts == gitleaks_hook.DOWNLOAD_ATTEMPTS
        assert str(gitleaks_hook.DOWNLOAD_ATTEMPTS) in str(exc_info.value)
        assert DROPPED_CONNECTION in str(exc_info.value)

    def test_a_retry_never_relaxes_the_pinned_digest(self, pinned, monkeypatch: pytest.MonkeyPatch) -> None:
        """Retrying is about reaching the release, never about accepting a different one."""
        release = _ClosedThenServed(_tarball(b"not the pinned binary\n"), failures=1)
        monkeypatch.setattr(gitleaks_hook.urllib.request, "urlopen", release)

        with pytest.raises(SystemExit, match="does not match pinned"):
            pinned.install()
