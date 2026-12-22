"""The forge writer's token for the GitHub App's own pull requests: minted per repository, for pull requests alone.

A pull request is opened or edited as the App only on a repository its owner confirmed in the installation ledger,
under a token narrowed to that one repository and to pull requests, and an edit only of a pull request the App's
own bot opened; any doubt is a named refusal, never a fallback to another login.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from teatree.backends.github.api import api_get
from teatree.backends.github.app_auth import TOKENS, AppAuthError, InstallationTokens, TokenRequest, app_slug
from teatree.core.models import GitHubAppInstallation
from teatree.forge_writer.policy import Admitted, AppPullRequestFields, app_payload, authored_by
from teatree.forge_writer.transport import NoWriteTokenError
from teatree.secret_store.secret_registry import GITHUB_APP_KEY
from teatree.utils.forge_repository import canonical_github_repository, github_repository_name
from teatree.utils.mounted_secrets import mounted_payload
from teatree.utils.run import CommandFailedError

APP_ACCOUNT: Final = "factory GitHub App"
_PULL_REQUESTS: Final = (("pull_requests", "write"),)
_UNREADABLE: Final = (AppAuthError, CommandFailedError, TypeError)


class AppTokenRefusalError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class AppDestination:
    app_id: int
    path: str
    token: str = field(repr=False)


@dataclass(slots=True)
class AppPullRequestTokens:
    tokens: InstallationTokens = TOKENS
    _refusals: dict[str, str] = field(default_factory=dict)
    _slugs: dict[int, str] = field(default_factory=dict)

    @staticmethod
    def path_for(project_ref: str) -> str:
        return canonical_github_repository(project_ref)

    def token_for(self, project_ref: str) -> str:
        try:
            return self.destination(project_ref).token
        except NoWriteTokenError:
            return ""

    def destination(self, project_ref: str) -> AppDestination:
        try:
            return self._minted(project_ref)
        except AppTokenRefusalError as exc:
            self._refusals[project_ref] = str(exc)
            raise NoWriteTokenError(str(exc)) from exc
        except _UNREADABLE as exc:
            msg = f"the GitHub App's token for {project_ref} was not minted ({type(exc).__name__})"
            self._refusals[project_ref] = msg
            raise NoWriteTokenError(msg) from exc

    def prepare(
        self, admitted: Admitted, method: str, payload: object, *, destination: AppDestination | None = None
    ) -> AppPullRequestFields:
        """The fields the App writes; an edit only of a pull request its own bot opened, or a refusal."""
        del method
        fields = app_payload(admitted, payload)
        if admitted.kind != "mr_edit":
            return fields
        try:
            minted = destination if destination is not None else self._minted(admitted.project_ref)
            pull = api_get(f"repos/{minted.path}/{admitted.item}", token=minted.token)
            bot = {"login": f"{self._slug(minted.app_id)}[bot]", "type": "Bot"}
        except (AppTokenRefusalError, *_UNREADABLE) as exc:
            msg = f"the pull request's author could not be read ({type(exc).__name__}), so the App does not edit it"
            raise NoWriteTokenError(msg) from exc
        if not authored_by(pull, author_key="user", account=bot):
            msg = "the GitHub App edits only a pull request its own bot opened"
            raise NoWriteTokenError(msg)
        return fields

    def _minted(self, project_ref: str) -> AppDestination:
        owner, _, name = project_ref.partition("/")
        installations = GitHubAppInstallation.objects.filter(account_login__iexact=owner, suspended_at__isnull=True)
        if (installation := installations.first()) is None:
            msg = f"the GitHub App has no active installation on {owner}"
            raise AppTokenRefusalError(msg)
        request = TokenRequest(installation.installation_id, _PULL_REQUESTS, repositories=(name,))
        minted = self.tokens.token(installation.app_id, self._key(), request)
        repository = api_get(f"repos/{project_ref}", token=minted.token)
        if not isinstance(repository, dict) or repository.get("id") not in installation.active_repo_ids:
            msg = f"{project_ref} is not a repository its owner confirmed for the GitHub App"
            raise AppTokenRefusalError(msg)
        if not (path := github_repository_name(repository)):
            msg = f"GitHub did not confirm the repository name for {project_ref}"
            raise AppTokenRefusalError(msg)
        return AppDestination(installation.app_id, path, minted.token)

    @staticmethod
    def _key() -> str:
        if not (key := mounted_payload(GITHUB_APP_KEY.ids.cluster)):
            msg = f"{GITHUB_APP_KEY.ids.cluster} is not mounted in the forge writer"
            raise AppTokenRefusalError(msg)
        return key

    def _slug(self, app_id: int) -> str:
        if app_id not in self._slugs:
            self._slugs[app_id] = app_slug(app_id, self._key(), now=datetime.now(UTC))
        return self._slugs[app_id]

    def refusal_reason(self, project_ref: str) -> str:
        return self._refusals.pop(project_ref, "")

    @staticmethod
    def refresh_soon() -> None:
        return None

    @staticmethod
    def label() -> str:
        return APP_ACCOUNT


APP_PULL_REQUEST_TOKENS: Final = AppPullRequestTokens()
