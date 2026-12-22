import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Final

from django.db import models, transaction
from django.utils import timezone

from teatree.core.intake.github_events import INSTALLATION, INSTALLATION_REPOSITORIES
from teatree.core.models.github_app_repository import GitHubAppRepository
from teatree.core.models.incoming_event import IncomingEvent
from teatree.types import RawAPIDict

_APP_SIGNER = re.compile(r"integration-([0-9]{1,20})")
_REPO_KEY = re.compile(r"github:([0-9]{1,20})")
#: The App's own lifecycle deliveries, the only ones that name no repository; each event with the actions it takes.
LIFECYCLE_EVENTS: Final = {
    INSTALLATION: frozenset({"created", "deleted", "suspend", "unsuspend", "new_permissions_accepted"}),
    INSTALLATION_REPOSITORIES: frozenset({"added", "removed"}),
}
#: The installation a ``created`` delivery names is not recorded yet; it is how it becomes known.
_NAMES_A_NEW_INSTALLATION: Final = frozenset({"created"})
#: A suspended installation still takes these: one ends the suspension, the other removes the installation.
_TAKEN_WHILE_SUSPENDED: Final = frozenset({"unsuspend", "deleted"})


@dataclass(frozen=True, slots=True)
class Lifecycle:
    """What a repo-less App delivery says of itself: its event, its action and the installation it names."""

    event: str
    action: str
    installation_id: int

    @classmethod
    def of(cls, event: str, payload: RawAPIDict) -> "Lifecycle | None":
        """What a delivery naming no repository says of itself; ``None`` when it names no installation."""
        installation = payload.get("installation")
        found = installation.get("id") if isinstance(installation, dict) else None
        action = payload.get("action")
        if type(found) is not int or found < 1:
            return None
        return cls(event, action if isinstance(action, str) else "", found)


class GitHubAppInstallationQuerySet(models.QuerySet):
    @staticmethod
    def app_id_of(signer: str) -> int | None:
        match = _APP_SIGNER.fullmatch(signer)
        return int(match[1]) if match else None

    def observed(self, *, app_id: int, installation_id: int, account_login: str) -> "GitHubAppInstallation":
        installation, _ = self.update_or_create(
            app_id=app_id, installation_id=installation_id, defaults={"account_login": account_login}
        )
        return installation

    def opens_pull_requests_on(self, project_path: str) -> bool:
        """Whether an active installation on the repository's owner has a confirmed repository: the App opens PRs."""
        owner = project_path.partition("/")[0]
        return (
            bool(owner)
            and self.filter(
                account_login__iexact=owner, suspended_at__isnull=True, repositories__confirmed=True
            ).exists()
        )

    def admits(self, app_id: int, repo_id: int) -> bool:
        return self.filter(
            app_id=app_id, suspended_at__isnull=True, repositories__repo_id=repo_id, repositories__confirmed=True
        ).exists()

    def admits_delivery(self, *, source: str, signer: str, repo_key: str, lifecycle: Lifecycle | None = None) -> bool:
        """Whether a delivery is handled; an App delivery with no repository only as a lifecycle event of ours."""
        app_id = self.app_id_of(signer)
        if source != IncomingEvent.Source.GITHUB or app_id is None:
            return True
        if not repo_key:
            return lifecycle is not None and self._admits_lifecycle(app_id, lifecycle)
        repo = _REPO_KEY.fullmatch(repo_key)
        return repo is not None and self.admits(app_id, int(repo[1]))

    def admits_payload(self, *, source: str, signer: str, event: str, repo_key: str, payload: RawAPIDict) -> bool:
        """:meth:`admits_delivery` for a delivery as it arrived or as it was stored: its lifecycle read here."""
        lifecycle = None if repo_key else Lifecycle.of(event, payload)
        return self.admits_delivery(source=source, signer=signer, repo_key=repo_key, lifecycle=lifecycle)

    def _admits_lifecycle(self, app_id: int, lifecycle: Lifecycle) -> bool:
        if lifecycle.action not in LIFECYCLE_EVENTS.get(lifecycle.event, frozenset()):
            return False
        installation = self.filter(app_id=app_id, installation_id=lifecycle.installation_id).first()
        if installation is None:
            return lifecycle.action in _NAMES_A_NEW_INSTALLATION
        return installation.suspended_at is None or lifecycle.action in _TAKEN_WHILE_SUSPENDED


class GitHubAppInstallation(models.Model):
    """One installation of our App; a delivery is handled only for a repository the owner confirmed."""

    app_id = models.BigIntegerField()
    installation_id = models.BigIntegerField(unique=True)
    account_login = models.CharField(max_length=255, blank=True)
    suspended_at = models.DateTimeField(null=True, blank=True)

    if TYPE_CHECKING:
        repositories: models.Manager[GitHubAppRepository]

    objects = GitHubAppInstallationQuerySet.as_manager()

    class Meta:
        db_table = "teatree_github_app_installation"
        verbose_name_plural = "GitHub App installations"
        indexes: ClassVar = [models.Index(fields=["app_id"])]

    def __str__(self) -> str:
        return f"app {self.app_id} installation {self.installation_id} ({self.account_login})"

    @property
    def active_repo_ids(self) -> list[int]:
        return self._repo_ids(confirmed=True)

    @property
    def pending_repo_ids(self) -> list[int]:
        return self._repo_ids(confirmed=False)

    def _repo_ids(self, *, confirmed: bool) -> list[int]:
        return sorted(self.repositories.filter(confirmed=confirmed).values_list("repo_id", flat=True))

    def add_pending(self, repo_ids: Iterable[int]) -> None:
        rows = [GitHubAppRepository(installation=self, repo_id=repo_id) for repo_id in set(repo_ids)]
        GitHubAppRepository.objects.bulk_create(rows, ignore_conflicts=True)

    def confirm(self, repo_ids: Iterable[int], *, reported_by_github: Iterable[int]) -> list[int]:
        movable = set(repo_ids) & set(reported_by_github)
        with transaction.atomic():
            pending = self.repositories.filter(confirmed=False, repo_id__in=movable)
            confirmed = sorted(pending.values_list("repo_id", flat=True))
            pending.update(confirmed=True)
        return confirmed

    def narrow(self, repo_ids: Iterable[int]) -> None:
        self.repositories.filter(repo_id__in=list(repo_ids)).delete()

    def suspend(self) -> None:
        self.suspended_at = timezone.now()
        self.save(update_fields=["suspended_at"])

    def unsuspend(self) -> None:
        self.suspended_at = None
        self.save(update_fields=["suspended_at"])
