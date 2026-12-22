"""Who "we" are on a forge, and the guard that keeps the factory off other people's tickets.

The factory may extend, fold into, or close a ticket
ONLY when the owner, the factory bot, or the CI workflows of a repo in the
owner's own namespace (``github-actions[bot]``) filed it. Everything else in
:mod:`teatree.core.issue_hygiene` is a write, so this module is the authority
every one of those writes asks first.

The self-set already existed three times over — ``user_identity_aliases``
(:func:`teatree.core.backend_factory._resolved_identities`), the per-host
map of the logins the worker's own forge tokens authenticate as
(:mod:`teatree.hooks.foreign_mr_cli`, :mod:`teatree.core.review.review_candidate`), and each host's
``current_user()`` (:func:`teatree.loop.scanner_factory_broadcast_claims._self_forge_identities`).
Three derivations of one question drift; this is the one the hygiene facade
consumes, and it adds **no new setting** — it unions what already exists.
Whether a merge request is ours to take, fix or review as our own is
:meth:`MergeRequestAuthor.who_wrote`, which reads the same sources.

It deliberately unions in no colleague handle: widening *self* to a colleague would let the factory
rewrite a colleague's ticket description, which is the precise harm Rule 5 exists to prevent.

Every unresolved answer fails CLOSED. An author-less payload, an unreadable
issue, an ``{"error": ...}`` response and a forge exception are all "not provably
ours", which means refused — never "probably ours, go ahead".
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlparse

from teatree.core import overlay_loader
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.overlay_url import get_overlay_for_url
from teatree.deployment_mode import DeploymentMode, current
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

# (container key, login key) per forge payload shape: GitLab issues nest the
# author under ``author.username``, GitHub under ``user.login``.
_AUTHOR_PATHS = (("author", "username"), ("user", "login"))

# The login GitHub Actions files issues under: on a repo we own, those workflows are ours.
_WORKFLOW_BOT_LOGIN = "github-actions[bot]"
NOT_SELF_AUTHORED_REASON = "not authored by the owner, the factory bot, or our own repo's workflows"


class ExternalIssueRefusedError(Exception):
    """Raised when a mutating issue operation targets a ticket we did not file.

    Carries the resolved *author* (empty when the forge would not say) so a
    caller can report *why* it refused without re-reading the issue.
    """

    def __init__(self, issue_url: str, author: str, reason: str) -> None:
        self.issue_url = issue_url
        self.author = author
        self.reason = reason
        shown = author or "(unknown)"
        super().__init__(f"refusing to modify {issue_url}: authored by {shown} — {reason}")


def issue_author_login(issue: object) -> str:
    """The author login on an issue payload, across both forge shapes, or ``""``.

    ``""`` means "the payload does not prove an author" — a missing key, a
    non-dict author node, or a blank login. Callers treat that as external.
    """
    if not isinstance(issue, dict):
        return ""
    for container, key in _AUTHOR_PATHS:
        node = issue.get(container)
        if not isinstance(node, dict):
            continue
        login = node.get(key)
        if isinstance(login, str) and login.strip():
            return login.strip()
    return ""


def _configured_aliases(overlay: str = "") -> tuple[str, ...]:
    """The owner's declared cross-forge handles (``user_identity_aliases``) as *overlay* derives them."""
    from teatree.config import get_effective_settings

    return tuple(get_effective_settings(overlay or None).user_identity_aliases)


def declared_identities_for_url(url: str) -> tuple[str, ...]:
    """The logins derived as our own bots for *url*'s forge host, as written.

    The URL-keyed face of the ONE derived-identities read
    (:func:`teatree.hooks.foreign_mr_cli.declared_self_identities_raw`), so a bot
    declared once is honoured by the push gate, review-candidate self-author
    skip, issue-hygiene guard, and review own-MR proof alike. An unparsable URL
    declares nothing, which refuses rather than widens.
    """
    from teatree.hooks.foreign_mr_cli import declared_self_identities_raw

    try:
        host = (urlparse(url).hostname or "").casefold()
    except ValueError:
        return ()
    return declared_self_identities_raw(host)


def _names(names: Iterable[object], *, exact_case: bool = False) -> frozenset[str]:
    written = [name if exact_case else name.strip() for name in names if isinstance(name, str) and name.strip()]
    return frozenset(written if exact_case else (name.casefold() for name in written))


@dataclass(frozen=True, slots=True)
class ForgeLogins:
    token_login: str = ""
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _ForgeSelf:
    """Who we are on the forge of one URL: the owner's handles, the bots derived ours, the login our token read."""

    owner: tuple[str, ...]
    bots: tuple[str, ...]
    token_login: str

    @classmethod
    def at(cls, url: str, *, overlay: str = "", login: str = "", aliases: Iterable[str] = ()) -> "_ForgeSelf":
        try:
            if url and not urlparse(url).hostname:
                return cls((), (), "")
            scope = overlay or (overlay_loader.infer_overlay_for_url(url) if url else "")
        except ValueError:
            return cls((), (), "")
        return cls((*_configured_aliases(scope), *aliases), declared_identities_for_url(url), login)

    def logins(self, *, exact_case: bool = False) -> frozenset[str]:
        return _names((*self.owner, *self.bots, self.token_login), exact_case=exact_case)

    @property
    def mode(self) -> DeploymentMode | None:
        try:
            return current()
        except ValueError:
            return None

    @property
    def names_the_owner(self) -> bool:
        return bool(self.token_login.strip()) and (bool(_names(self.owner)) or self.mode is DeploymentMode.PERSONAL)

    def who_wrote(self, author: str, *, exact_case: bool = False) -> "MergeRequestAuthor":
        login = author if exact_case else author.strip().casefold()
        if not login.strip() or (exact_case and login != login.strip()):
            return MergeRequestAuthor.UNKNOWN
        if login in _names(self.owner, exact_case=exact_case):
            return MergeRequestAuthor.OWNER
        if login in self.logins(exact_case=exact_case):
            match self.mode:
                case DeploymentMode.PERSONAL:
                    return MergeRequestAuthor.OWNER
                case DeploymentMode.COMPANY:
                    return MergeRequestAuthor.FACTORY
                case None:
                    return MergeRequestAuthor.UNKNOWN
        return MergeRequestAuthor.SOMEONE_ELSE if self.names_the_owner else MergeRequestAuthor.UNKNOWN


class MergeRequestAuthor(StrEnum):
    OWNER = "owner"
    FACTORY = "factory"
    SOMEONE_ELSE = "someone_else"
    UNKNOWN = "unknown"

    @property
    def ours(self) -> bool:
        return self in {self.OWNER, self.FACTORY}

    @property
    def ownership(self) -> bool | None:
        return None if self is self.UNKNOWN else self.ours

    @classmethod
    def who_wrote(
        cls,
        url: str,
        author: str,
        *,
        overlay: str = "",
        login: str | ForgeLogins = "",
        exact_case: bool = False,
    ) -> "MergeRequestAuthor":
        """Classify a forge author using the owner's handles and this host's known identities."""
        names = ForgeLogins(login) if isinstance(login, str) else login
        us = _ForgeSelf.at(url, overlay=overlay, login=names.token_login, aliases=names.aliases)
        return us.who_wrote(author, exact_case=exact_case)

    @staticmethod
    def namespace_is_ours(url: str) -> bool:
        """Whether the repository *url* names sits in the namespace of a login that counts as us there."""
        return repo_in_own_namespace(url, self_identity_set(url))

    @staticmethod
    def our_login(host: CodeHostBackend | None, url: str = "") -> str:
        """The login *host*'s token signs in as, or ``""`` when it cannot say: a narrower self counts fewer ours."""
        if host is None:
            return ""
        try:
            login = host.current_user()
            return login if isinstance(login, str) else ""
        except Exception:
            logger.warning("self-identity: current_user() failed for %s", url, exc_info=True)
            return ""


@dataclass(frozen=True, slots=True)
class OwnPrProof:
    """Whether a pull request is ours, and what proves it.

    An unresolved identity carries ``own=None`` and confirms nothing. A colleague requires both the
    authenticated account and an identity for the owner.
    """

    own: bool | None
    confirmed: bool
    identities: frozenset[str]
    #: The author the proof is about; empty while the forge does not name one.
    author: str = ""

    @property
    def provably_ours(self) -> bool:
        return self.own is True

    @property
    def provably_a_colleagues(self) -> bool:
        return self.own is False and self.confirmed

    @classmethod
    def for_author(
        cls, url: str, author: str, *, login: str, overlay: str = "", aliases: Iterable[str] = ()
    ) -> "OwnPrProof":
        """The proof for *url* written by *author* (``""`` when unreadable), *login* being our token's own."""
        us = _ForgeSelf.at(url, login=login, overlay=overlay, aliases=aliases)
        wrote = us.who_wrote(author)
        confirmed = wrote is not MergeRequestAuthor.UNKNOWN
        return cls(own=wrote.ownership, confirmed=confirmed, identities=us.logins(), author=author.strip())


def self_identity_set(issue_url: str, *, host: CodeHostBackend | None = None) -> set[str]:
    """Every case-folded login that counts as us for *issue_url*.

    The union of the owner's aliases, the bots declared for that forge host, and
    — when *host* is given — the login its own token authenticates as. A host
    that cannot name itself narrows the set rather than raising: a narrower self
    set refuses more, which is the safe direction.
    """
    return set(_ForgeSelf.at(issue_url, login=MergeRequestAuthor.our_login(host, issue_url)).logins())


def ours_or_unnamed(notes: list[RawAPIDict], url: str, *, host: CodeHostBackend) -> list[RawAPIDict]:
    """*notes* on *url* but those someone else wrote; every one of them while our own login cannot be read."""
    if not MergeRequestAuthor.our_login(host, url):
        return notes
    ours = self_identity_set(url, host=host)
    return [note for note in notes if issue_author_login(note).casefold() in {"", *ours}]


def confirmed_self_identity_set(url: str, *, host: CodeHostBackend, overlay: str = "") -> set[str] | None:
    """:func:`self_identity_set` for a caller that reads "not us" as a colleague, or ``None`` when it names no owner.

    There a narrower set is the unsafe direction, so the host's own login must read, and a token
    that is one of our declared bots needs an alias naming the owner beside it.
    """
    us = _ForgeSelf.at(url, login=MergeRequestAuthor.our_login(host, url), overlay=overlay)
    return set(us.logins()) if us.names_the_owner else None


def issue_author_is_self(author: str, identities: Iterable[str]) -> bool:
    """Whether *author* is one of *identities*, comparing case-folded.

    A blank author is never self — an unprovable author is external.
    """
    if not author or not author.strip():
        return False
    return author.strip().casefold() in {name.strip().casefold() for name in identities if name and name.strip()}


def issue_is_self_authored(issue: object, issue_url: str, identities: set[str]) -> bool:
    author = issue_author_login(issue)
    return issue_author_is_self(author, identities) or (
        author.casefold() == _WORKFLOW_BOT_LOGIN and repo_in_own_namespace(issue_url, identities)
    )


def is_registered_issue_admin(author: str, issue_url: str) -> bool:
    """Whether the author matches an active GitLab admin of the issue's overlay."""
    if not author:
        return False
    try:
        if urlparse(issue_url).hostname != "gitlab.com":
            return False
        lookup = get_overlay_for_url(issue_url).is_admin_login
        return bool(lookup(author)) if lookup is not None else False
    except Exception:
        logger.warning("self-identity: could not read the operator registry for %s", issue_url, exc_info=True)
        return False


def require_self_authored_issue(*, host: CodeHostBackend, issue_url: str) -> RawAPIDict:
    """Re-read *issue_url* and return it, or raise :class:`ExternalIssueRefusedError`.

    The re-read is the point. A candidate fetched during discovery is not
    authority to write: an issue can be transferred, imported, or re-authored
    between the scan and the mutation, so every mutating facade method asks
    again immediately before its write and uses THIS payload (returned here, so
    the caller writes against the same body it was authorised on).
    """
    try:
        fresh = host.get_issue(issue_url)
    except Exception as exc:  # an unreadable issue is refused, never assumed ours
        raise ExternalIssueRefusedError(issue_url, "", f"could not read the issue ({exc})") from exc
    if not isinstance(fresh, dict) or fresh.get("error"):
        detail = fresh.get("error") if isinstance(fresh, dict) else "non-dict response"
        raise ExternalIssueRefusedError(issue_url, "", f"the forge did not return the issue ({detail})")
    author = issue_author_login(fresh)
    identities = self_identity_set(issue_url, host=host)
    if not (issue_is_self_authored(fresh, issue_url, identities) or is_registered_issue_admin(author, issue_url)):
        raise ExternalIssueRefusedError(issue_url, author, NOT_SELF_AUTHORED_REASON)
    return fresh


def require_self_authored_pr(*, host: CodeHostBackend, pr_url: str, observed_author: str | None = None) -> str:
    """Check the author from a fresh request payload, or read the author from the forge when omitted.

    Same rule as :func:`require_self_authored_issue`: a pull request a colleague wrote is theirs to
    retitle, so an unreadable author is refused rather than assumed ours.
    """
    author = observed_author
    if author is None:
        try:
            author = host.get_pr_author(pr_url=pr_url)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            raise ExternalIssueRefusedError(pr_url, "", f"could not read the pull request ({exc})") from exc
    us = _ForgeSelf.at(pr_url, login=MergeRequestAuthor.our_login(host, pr_url))
    if not (
        us.who_wrote(author).ours
        or (author.casefold() == _WORKFLOW_BOT_LOGIN and repo_in_own_namespace(pr_url, us.logins()))
    ):
        raise ExternalIssueRefusedError(pr_url, author, NOT_SELF_AUTHORED_REASON)
    return author


def repo_in_own_namespace(url: str, identities: Iterable[str]) -> bool:
    """Whether the repository *url* names sits in a namespace that is one of *identities*."""
    try:
        namespace = urlparse(url).path.strip("/").split("/", 1)[0]
    except ValueError:
        return False
    return issue_author_is_self(namespace, identities)


__all__ = [
    "NOT_SELF_AUTHORED_REASON",
    "ExternalIssueRefusedError",
    "MergeRequestAuthor",
    "OwnPrProof",
    "confirmed_self_identity_set",
    "declared_identities_for_url",
    "issue_author_is_self",
    "issue_author_login",
    "issue_is_self_authored",
    "repo_in_own_namespace",
    "require_self_authored_issue",
    "require_self_authored_pr",
    "self_identity_set",
]
