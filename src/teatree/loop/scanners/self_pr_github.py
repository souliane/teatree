"""The open pull requests the self-review login opened on GitHub, for the self-review scanner.

Read with the bot's token, else the App's read token, never a person's pick. Anything unreadable refuses the pass.
"""

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from teatree.core.backend_registry import get_backend_provider
from teatree.core.intake.forge_payload import author_of
from teatree.core.merge import CodeHostQuery
from teatree.core.overlay_ownership import owns_forge_item
from teatree.loop.scanners.base import classify_http_error
from teatree.loop.scanners.self_pr_types import UNSETTLED_CHECK_VERDICTS, PrSummary, self_review_login
from teatree.types import RawAPIDict, ScannerError
from teatree.utils.pr_ref import PrRef

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class GitHubSelfPrApi:
    bot_token: str = field(default="", repr=False)

    def list_open_self_prs(self, *, slug: str) -> list[PrSummary]:
        try:
            return self._read(self._backend(slug), slug=slug)
        except ScannerError:
            raise
        except Exception as exc:
            raise ScannerError(
                scanner="self_pr_review",
                error_class=classify_http_error(exc),
                detail=f"GitHub self-PR read failed for {slug!r}: {type(exc).__name__}: {exc}",
            ) from exc

    def _backend(self, slug: str) -> "CodeHostBackend":
        from teatree.backends.github.replay_reads import read_token

        if not (token := read_token(slug, bot_token=self.bot_token)):
            message = f"no GitHub read token for {slug!r}"
            raise ValueError(message)
        return get_backend_provider().build_github_host(token=token)

    def _read(self, host: "CodeHostBackend", *, slug: str) -> list[PrSummary]:
        if not (author := self_review_login(host)):
            message = f"GitHub current user is unreadable for {slug!r}"
            raise ValueError(message)
        summaries: list[PrSummary] = []
        for raw in host.list_prs(repo=slug, state="open", author=author):
            if not (login := author_of(raw)):
                message = f"GitHub pull request search returned an entry without an author for {slug!r}"
                raise ValueError(message)
            if login.casefold() != author.casefold() or not owns_forge_item(raw):
                continue
            if (summary := self._summary(host, slug=slug, author=author, raw=raw)) is not None:
                summaries.append(summary)
        return summaries

    @staticmethod
    def _summary(host: "CodeHostBackend", *, slug: str, author: str, raw: RawAPIDict) -> PrSummary | None:
        number, url = raw.get("number"), raw.get("html_url")
        if not isinstance(number, int) or not isinstance(url, str) or not url:
            message = f"GitHub pull request search returned an incomplete entry for {slug!r}"
            raise ValueError(message)
        # The search result names no head; the pull request itself does.
        if not (head := host.fetch_live_head_sha(slug=slug, pr_id=number)):
            message = f"GitHub pull request #{number} of {slug!r} has no readable head"
            raise ValueError(message)
        paths = tuple(
            dict.fromkeys(
                path
                for entry in host.get_pr_diff(repo=slug, pr_iid=number)
                if isinstance(entry, dict)
                for path in (entry.get("filename"), entry.get("previous_filename"))
                if isinstance(path, str) and path
            )
        )
        if not paths:
            logger.warning("GitHub pull request #%s in %s has no readable changed paths; skipping review", number, slug)
            return None
        draft = raw.get("draft") is True
        ref = PrRef(slug=slug, pr_id=number, host_kind="github")
        unsettled = (
            not draft and CodeHostQuery(ref=ref, backend=host).required_checks_status() in UNSETTLED_CHECK_VERDICTS
        )
        return PrSummary(
            slug=slug,
            number=number,
            head_sha=head,
            is_draft=draft,
            changed_files=paths,
            url=url,
            title=str(raw.get("title") or ""),
            author=author.casefold(),
            checks_unsettled=unsettled,
        )
