"""Parse a ``Closes/Fixes/Resolves #N`` footer out of a PR/MR body.

The foundation-layer home for the close-keyword parser so both the
orchestration-layer tick reconciler (:mod:`teatree.loop.pr_ticket_index`,
:mod:`teatree.loop.manual_pr_reconcile`) and the domain-layer forge-authoritative
PR-budget backstop (:mod:`teatree.core.gates.pr_budget_forge`) resolve a PR to its
ticket the same way. It cannot live in ``teatree.loop`` because ``teatree.core``
(domain) may not import ``teatree.loop`` (orchestration); ``teatree.utils`` is the
shared floor both layers already depend on. It also holds the one matcher of the namespaces that ban the footer, which
the publish scanner and the commit-trailer check of a push both read.
"""

import fnmatch
import re
from collections.abc import Iterable
from urllib.parse import urlparse

from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import issue_url_forms, repo_namespaced_key

# Matches ``Closes #123`` / ``Fixes: #456`` / ``Resolves #789`` (and the
# plural/past-tense variants the platforms recognise — ``closed``, ``fixed``,
# ``resolved``). Broader than the close-keyword set the ship pipeline emits
# because the parser must accept anything the forge auto-links. Anchored at
# a word boundary so ``preCloses#`` doesn't match.
CLOSE_KEYWORDS = r"close[sd]?|fix(?:e[sd])?|resolve[sd]?"

CLOSE_KEYWORD_RE = re.compile(
    rf"\b(?:{CLOSE_KEYWORDS})\b[\s:]*#(\d+)",
    re.IGNORECASE,
)

# The pattern the merge, ship and publish paths share to find and rewrite a closing keyword and its reference.
# The colon form matches GitLab's ``Closes: #N``; ``Closes : #N`` (space before the colon) does not auto-close there.
CLOSING_REFERENCE_RE = re.compile(
    rf"\b(?P<kw>{CLOSE_KEYWORDS})(?::\s*|\s+)"
    r"(?P<ref>(?:[\w./-]+)?#\d+|https?://\S*/(?:issues|work_items)/\d+)",
    re.IGNORECASE,
)


#: Every way a text refers to an issue: ``#N``, ``namespace/repo#N``, or the issue's link.
ISSUE_REF = r"(?P<ref>(?:[\w./-]+)?#\d+|https?://\S+/(?:issues|work_items)/\d+)"
_ISSUE_MENTION = re.compile(ISSUE_REF)


def names_issue(reference: str, *, issue_url: str, request: PrRef) -> bool:
    target, _ = issue_url_forms(issue_url)
    key = repo_namespaced_key(target).casefold()
    if not key or not request.host or request.host.casefold() != urlparse(target).netloc.casefold():
        return False
    if reference.startswith("#"):
        return (request.slug + reference).casefold() == key
    if reference.lower().startswith(("http://", "https://")):
        return issue_url_forms(reference)[0].casefold() == target.casefold()
    return reference.casefold() == key


def mentions_issue(body: str, *, issue_url: str, request: PrRef) -> bool:
    """Whether *body*, as *request*'s description, refers to the issue at all, closing or not."""
    return any(names_issue(m["ref"], issue_url=issue_url, request=request) for m in _ISSUE_MENTION.finditer(body))


def closes_issue_url(
    body: str,
    *,
    issue_url: str,
    request: PrRef,
    closing_urls: Iterable[str] | None = None,
    on_default: bool = True,
) -> bool:
    if not on_default:
        return False
    references = (
        closing_urls
        if closing_urls is not None
        else (
            match["ref"]
            for match in CLOSING_REFERENCE_RE.finditer(body)
            if not body[match.end() : match.end() + 1].isalnum()
        )
    )
    return any(names_issue(ref, issue_url=issue_url, request=request) for ref in references)


def parse_closes_ticket(description: str) -> str:
    """Return the first ``#N`` after a Closes/Fixes/Resolves keyword, else ``""``."""
    match = CLOSE_KEYWORD_RE.search(description)
    return match.group(1) if match else ""


def _normalise_repo(repo: str) -> str:
    """Reduce a repo identifier to its ``namespace/repo`` form.

    Accepts raw ``namespace/repo`` strings, full HTTPS URLs, and paths
    with extra trailing segments. fnmatch patterns are evaluated against
    this normalised form so a ``"eng-group/*"`` pattern matches both
    ``eng-group/product`` and ``https://gitlab.com/eng-group/product``.
    """
    if repo.startswith(("http://", "https://")):
        parsed = urlparse(repo)
        return parsed.path.lstrip("/")
    return repo


def namespace_is_banned(repo: str, patterns: list[str]) -> bool:
    """True when *repo* matches any fnmatch *pattern* on its leading segments.

    Matches both an exact ``namespace/repo`` and the leading-namespace
    form: a pattern of ``"eng-group/*"`` matches ``"eng-group/product"``
    and ``"eng-group/sub/product"`` because the latter's leading
    ``"eng-group/sub"`` is still under the banned namespace.
    """
    if not patterns:
        return False
    normalised = _normalise_repo(repo)
    parts = normalised.split("/")
    candidates = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    candidates.append(normalised)
    for pattern in patterns:
        for candidate in candidates:
            if fnmatch.fnmatchcase(candidate, pattern):
                return True
    return False
