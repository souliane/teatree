"""Per-path GitLab credentials: a push-only environment, then the identity the resolver chooses for the path."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from teatree.forge_client.pool import api as pooled_http
from teatree.forge_identity.agreements import active_exceptions
from teatree.forge_identity.forge_auth import GITLAB_HOST, ForgeLogin, exclusive_login, replace_privately
from teatree.forge_identity.introspect import UNREADABLE_ERRORS, api_get
from teatree.ops.models import GitLabProject
from teatree.utils.forge import FORGE_HOSTS, GIT_TOKEN_USERNAMES, PUSH_TOKEN_ENV
from teatree.utils.git_read_lane import READ_HELPER, read_helper
from teatree.utils.run import run_allowed_to_fail, run_checked

__all__ = ["GitHubLogin", "ProjectLogin", "generate_login", "learn_project_ids", "pooled_http", "push_helper"]

DEFAULT_HELPER = READ_HELPER


def learn_project_ids(tokens: Mapping[str, str]) -> list[str]:
    failures: list[str] = []
    for path, token in sorted(tokens.items()):
        try:
            project_id = int(api_get(f"projects/{quote(path, safe='')}", token).json()["id"])
        except UNREADABLE_ERRORS as exc:
            failures.append(f"{path}: its id could not be learnt ({type(exc).__name__})")
            continue
        GitLabProject.objects.learn(project_id, path)
    return failures


def generate_login(home: Path) -> bool:
    """The one git and glab login generator: the stored login and the per-project logins, written together."""
    with exclusive_login(home):
        written = ForgeLogin(home).materialise()
        ProjectLogin(home).materialise()
        GitHubLogin(home).materialise()
        return written


def push_helper(forge: str) -> str:
    """The git credential helper that logs a push in with the token its lane put in that forge's own variable."""
    variable = PUSH_TOKEN_ENV[forge]
    return (
        f'!f() {{ test "$1" = get && test -n "${variable}" && '
        f"printf 'username={GIT_TOKEN_USERNAMES[forge]}\\npassword=%s\\n' \"${variable}\"; }}; f"
    )


@dataclass(frozen=True, slots=True)
class GitHubLogin:
    """A GitHub remote logs in with its push lane's token, else with the App's read-only token; nothing is stored."""

    home: Path
    helper: str = DEFAULT_HELPER
    forge_url: str = f"https://{FORGE_HOSTS['github']}"

    def materialise(self) -> None:
        key = f"credential.{self.forge_url}.helper"
        with exclusive_login(self.home):
            run_allowed_to_fail(["git", "config", "--global", "--unset-all", key], expected_codes=None)
            run_checked(["git", "config", "--global", "--add", key, ""])
            run_checked(["git", "config", "--global", "--add", key, push_helper("github")])
            run_checked(["git", "config", "--global", "--add", key, read_helper(self.helper)])
            run_checked(["git", "config", "--global", f"credential.{self.forge_url}.useHttpPath", "true"])


@dataclass(frozen=True, slots=True)
class ProjectLogin:
    home: Path
    helper: str = DEFAULT_HELPER
    forge_url: str = f"https://{GITLAB_HOST}"

    @property
    def git_include(self) -> Path:
        return self.home / ".config" / "teatree" / "read-token-credentials.gitconfig"

    def materialise(self) -> None:
        records = active_exceptions()
        paths = {row.repo for row in records if row.actions & {"git_push", "hook_clone"}}
        hook_clones = {row.repo for row in records if "hook_clone" in row.actions}
        self._install({path: path not in hook_clones for path in sorted(paths)})

    def _install(self, paths: dict[str, bool]) -> None:
        with exclusive_login(self.home):
            run_allowed_to_fail(
                ["git", "config", "--global", "--unset-all", "--fixed-value", "include.path", str(self.git_include)],
                expected_codes=None,
            )
            if not paths:
                self.git_include.unlink(missing_ok=True)
                return
            sections = "".join(self._section(path, keep_store=keep) for path, keep in paths.items())
            replace_privately(self.git_include, sections)
            run_checked(["git", "config", "--global", "--add", "include.path", str(self.git_include)])

    def _section(self, path: str, *, keep_store: bool) -> str:
        helper = json.dumps(f'!f() {{ [ "$1" = get ] && exec {self.helper} {path} get; }}; f')
        push = json.dumps(push_helper("gitlab"))
        store = json.dumps('!f() { test "$1" = get && git credential-store get; }; f')
        fallback = f"\thelper = {store}\n" if keep_store else ""
        return "".join(
            f'[credential "{self.forge_url}/{path}{suffix}"]\n'
            f"\thelper =\n\thelper = {push}\n\thelper = {helper}\n{fallback}"
            for suffix in ("", ".git")
        )
