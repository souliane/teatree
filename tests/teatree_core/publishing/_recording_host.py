"""A recording stand-in for the forge a publish writes to."""

from typing import Any

from teatree.core.pr_message import PrMessage
from teatree.core.publishing.publish import PublishKind

SELF_LOGIN = "backend"


class FakeCodeHost:
    """A minimal ``CodeHostBackend`` double: just enough for ``require_self_authored_issue``."""

    def __init__(self, *, author: str) -> None:
        self._author = author

    def get_issue(self, issue_url: str) -> dict[str, Any]:
        return {"user": {"login": self._author}}

    def get_pr_author(self, *, pr_url: str) -> str:
        return self._author

    def current_user(self) -> str:
        return SELF_LOGIN


class RecordingHost:
    def __init__(
        self,
        *,
        appended: str = "",
        replaced_with: str | None = None,
        unreadable: bool = False,
        title: str = "fix: the change under test",
    ) -> None:
        self.writes: list[tuple[PublishKind, str, str]] = []
        self.live = ""
        self.title = title
        #: the real ``CodeHostPublishHost`` always carries its backend; ours confirms every issue is our own
        self.backend = FakeCodeHost(author=SELF_LOGIN)
        self._appended = appended
        self._replaced_with = replaced_with
        self._unreadable = unreadable

    def write(self, kind: PublishKind, target: str, text: str) -> str:
        self.writes.append((kind, target, text))
        if kind is PublishKind.PR_TITLE:
            self.title = text + self._appended
        else:
            self.live = text + self._appended
        return "handle-1"

    def read_back(self, kind: PublishKind, target: str, handle: str) -> str | None:
        if self._unreadable:
            return None
        if self._replaced_with is not None:
            return self._replaced_with
        return self.title if kind is PublishKind.PR_TITLE else self.live

    def read_pr_text(self, target: str) -> PrMessage | None:
        if self._unreadable:
            return None
        body = self._replaced_with if self._replaced_with is not None else self.live
        return PrMessage(title=self.title, body=body)
