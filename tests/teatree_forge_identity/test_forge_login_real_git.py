"""Real git against a local remote: a push carries what the resolver granted, never the ambient token."""

import os
import subprocess
from datetime import date
from pathlib import Path
from unittest.mock import patch

from teatree.forge_identity.agreements import ExceptionRecord
from teatree.forge_identity.forge_read_login import ProjectLogin
from teatree.forge_identity.lanes import push_lane
from teatree.forge_writer.fingerprint import fingerprint
from teatree.ops.models import ForgeWrite
from tests._factory_store_fakes import fake_venue
from tests._forge_identity_kit import PRODUCT, IdentityCase
from tests._git_login_kit import isolated_git
from tests._local_git_remote_kit import LocalRemote

PUSH = "push-granted-token-5c2e"
AMBIENT = "ambient-env-token-1f9d"
_AMBIENT_HELPER = '!f() { test "$1" = get && printf "username=oauth2\\npassword=%s\\n" "$GITLAB_TOKEN"; }; f'
_PATH_HELPER = '#!/bin/sh\n[ "$2" = get ] && printf "username=oauth2\\npassword=%s\\n" "$GITLAB_TOKEN"\nexit 0\n'
_IDENTITY = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "core.hooksPath=/dev/null")


class TestRealGitAgainstALocalRemote(IdentityCase):
    def setUp(self) -> None:
        super().setUp()
        self.venue = self.enterContext(fake_venue())
        self.enterContext(isolated_git(self.venue.home))
        self.remote = self.enterContext(LocalRemote(self.venue.root, PRODUCT, readers={AMBIENT}, writers={PUSH}))
        subprocess.run(
            ["git", "config", "--global", f"credential.{self.remote.origin}.helper", _AMBIENT_HELPER], check=True
        )
        helper = self.venue.root / "path-helper"
        helper.write_text(_PATH_HELPER, encoding="utf-8")
        helper.chmod(0o755)
        pushed_here = ExceptionRecord(PRODUCT, frozenset({"git_push"}), date.max, "operator", "temporary", "ref")
        with patch("teatree.forge_identity.forge_read_login.active_exceptions", return_value=(pushed_here,)):
            ProjectLogin(self.venue.home, helper=str(helper), forge_url=self.remote.origin).materialise()

    def git(self, *args: str, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
        base = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.venue.home),
            "XDG_CONFIG_HOME": str(self.venue.home / ".config"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GITLAB_TOKEN": AMBIENT,
        }
        return subprocess.run(["git", *args], cwd=cwd, env=base | env, capture_output=True, text=True, check=False)

    def test_a_push_carries_the_credential_the_resolver_granted_and_the_grant_is_recorded(self) -> None:
        work = self.venue.root / "work"
        assert self.git("clone", "-q", self.remote.url, "work", cwd=self.venue.root).returncode == 0
        self.git(*_IDENTITY, "commit", "--allow-empty", "-qm", "a change", cwd=work)

        with (
            patch.dict(os.environ, {"FACTORY_ROLE": "worker"}),
            patch("teatree.utils.repo_argument.git_read", return_value=f"https://gitlab.com/{PRODUCT}.git"),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=PUSH),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            lane = push_lane(work, "gitlab")
        pushed = self.git("push", "-q", "origin", "HEAD:refs/heads/feature", cwd=work, **lane.env)

        assert pushed.returncode == 0, pushed.stderr
        assert set(self.remote.passwords_shown("git-receive-pack")) == {PUSH}
        landed = subprocess.run(
            ["git", "-C", str(self.remote.bare), "rev-parse", "refs/heads/feature"], capture_output=True, check=False
        )
        assert landed.returncode == 0
        recorded = ForgeWrite.objects.get(kind="git_push", project_path=PRODUCT)
        assert (recorded.identity_kind, recorded.rung, recorded.fingerprint) == (
            "user_fallback",
            4,
            fingerprint(PUSH),
        )
        assert PUSH not in str(recorded.__dict__)
