from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from teatree.failure_signatures import CAPABILITY_MISSING_MARKER
from teatree.forge_identity.handle import TokenHandle
from teatree.forge_writer.identity_kind import PERSON_IDENTITY_KIND
from teatree.forge_writes.request import WrittenAs
from teatree.utils.gitlab_project_path import canonical_project_path


class Action(StrEnum):
    READ = "read"
    HOOK_CLONE = "hook_clone"
    GIT_PUSH = "git_push"
    MR_WRITE = "mr_write"
    PIPELINE = "pipeline"
    APPROVE = "approve"
    MERGE = "merge"
    E2E_LOGIN = "e2e_login"


class Narrowing(StrEnum):
    BOT_ALONE = "bot_alone"
    READS_ONLY = "reads_only"


class Kind(StrEnum):
    BOT_ACCOUNT = "bot_account"
    TEST_LOGIN = "test_login"
    USER_FALLBACK = PERSON_IDENTITY_KIND


@dataclass(frozen=True, slots=True)
class Identity:
    kind: Kind
    account: str
    repo: str
    action: Action
    rung: int
    via: str = "direct"
    reason: str = ""
    fingerprint: str = ""
    expires_on: date | None = None
    token: TokenHandle | None = None
    forge: str = "gitlab"

    @property
    def label(self) -> str:
        detail = f"{self.kind} fp:{self.fingerprint}, until {self.expires_on}"
        return f"{self.action} on {self.repo} as {self.account} ({detail})"

    @property
    def written_as(self) -> WrittenAs:
        return WrittenAs(self.kind.value, self.account, self.rung, self.fingerprint)

    def credential(self) -> TokenHandle:
        if self.token is None:
            raise RefusalError(self.action, self.repo, "this identity exposes no direct credential")
        return self.token


class RefusalError(RuntimeError):
    def __init__(
        self, action: Action, repo: str, missing: str, tried: str = "identity policy", *, remedy: str = ""
    ) -> None:
        self.action, self.repo, self.missing, self.tried = action, repo, missing, tried
        self.names_a_project = repo.isdecimal() or bool(canonical_project_path(repo))
        if not self.names_a_project:
            self.remedy = ""
            super().__init__(f"{CAPABILITY_MISSING_MARKER} {action}: {missing}")
            return
        self.remedy = (
            remedy or "check `t3 teatree factory_secrets explain REPO ACTION` and the expiring exception record"
        )
        super().__init__(f"{CAPABILITY_MISSING_MARKER} {action} on {repo}: {missing}; tried {tried}; {self.remedy}")
