"""The repositories a forge-reading scanner may read and act inside."""

import logging
from dataclasses import dataclass, field
from functools import lru_cache

from teatree.config.repos_row import RepoAction
from teatree.loop.url_specificity import best_url_match_specificity, url_claimed
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

_SKIPPED_LINKS_REMEMBERED = 512


def review_url_admitted(url: str, allowed: tuple[str, ...], competing: tuple[str, ...]) -> bool:
    if refusal := review_grant_refusal(url):
        warn_skipped("review scan", url, refusal)
        return False
    return url_claimed(url, allowed, competing)


def review_grant_refusal(url: str) -> str:
    ref = pr_ref_from_url(url)
    if ref is None:
        return "review is refused: the URL names no pull request"
    return RepoAction.REVIEW.refusal(ref.slug, forge=ref.host_kind)


@lru_cache(maxsize=_SKIPPED_LINKS_REMEMBERED)
def warn_skipped(source: str, url: str, reason: str) -> None:
    logger.warning("%s: skipping %s, %s", source, url, reason)


@dataclass(slots=True)
class RepositoryScope:
    """An overlay's URL prefixes, where an empty set means the scope could not be resolved.

    An unresolved scope admits nothing: reading everything the credential can list
    would reach repositories no overlay claimed, and a scanner acts on what it reads.
    """

    prefixes: tuple[str, ...]
    scanner: str
    log: logging.Logger
    _refusal_reported: bool = field(default=False, init=False)

    def refuses(self) -> bool:
        if self.prefixes:
            return False
        if not self._refusal_reported:
            self.log.warning("%s: no repository scope resolved; scanning nothing", self.scanner)
            self._refusal_reported = True
        return True

    def admits(self, url: str) -> bool:
        return bool(url) and best_url_match_specificity(url, self.prefixes) > 0
