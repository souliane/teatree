"""Repo-slug extraction from GitHub / GitLab issue & PR/MR web URL paths.

A *slug* is the host-relative project identifier: ``owner/repo`` on
GitHub, ``group/.../repo`` on GitLab. Both core and the forge backends use these
parsers to identify a project or a specific issue or pull request.
"""

import re
from dataclasses import dataclass
from html import unescape
from typing import NamedTuple, Self
from urllib.parse import parse_qs, quote, unquote, urldefrag, urlparse

from teatree.utils.git_remote import normalized_host
from teatree.utils.pr_ref import PrRef

#: The internal anchor every loop-made ticket sits on, told apart only by its URL fragment
#: (``#directive=``, ``#owner-ask=``, ``#slack=`` ...). It names no forge: ``.invalid`` never resolves.
SYNTHETIC_LOOP_UMBRELLA_URL = "https://t3.invalid/factory/loop/issues/1"

DIRECTIVE_IMPL_ANCHOR_PREFIX = f"{SYNTHETIC_LOOP_UMBRELLA_URL}#directive-impl="
_SLACK_CONVERSATION_ANCHOR_PREFIX = f"{SYNTHETIC_LOOP_UMBRELLA_URL}#slack="
_CONVERSATION_ANCHOR_PREFIX = f"{SYNTHETIC_LOOP_UMBRELLA_URL}#conversation="


_PLACEHOLDER_LINK_RE = re.compile(rf"https?://{re.escape(urlparse(SYNTHETIC_LOOP_UMBRELLA_URL).netloc)}[^\s)\]>]*")


class PlaceholderLink:
    """The internal loop anchor: a link that names no page anyone can open."""

    @staticmethod
    def in_text(text: str) -> str:
        """The placeholder link *text* carries, else ``""``."""
        return match.group(0) if (match := _PLACEHOLDER_LINK_RE.search(text)) else ""


def is_synthetic_loop_umbrella_url(issue_url: str) -> bool:
    """Whether *issue_url* anchors on the synthetic-loop umbrella, with or without a fragment."""
    return issue_url.partition("#")[0] == SYNTHETIC_LOOP_UMBRELLA_URL


def slack_conversation_anchor(*, channel: str, slack_ts: str) -> str:
    """The synthetic ``issue_url`` a Slack-originated conversation lane is keyed on.

    The fully-qualified anchor is the lane's identity — never the bare ``slack_ts``,
    which collides across channels. The trailing ``/dm`` is load-bearing:
    ``derive_issue_number`` reads trailing digits, so a fragment ending in the ts
    would stamp the Slack timestamp as a forge issue number.
    """
    return f"{_SLACK_CONVERSATION_ANCHOR_PREFIX}{channel}/{slack_ts}/dm"


def conversation_anchor(*, kind: str, key: str) -> str:
    if not kind or not key:
        msg = "conversation kind and key must be nonempty"
        raise ValueError(msg)
    if kind == "slack":
        channel, separator, slack_ts = key.partition("/")
        if not separator or not channel or not slack_ts or "/" in slack_ts:
            msg = "Slack conversation keys must be channel/timestamp"
            raise ValueError(msg)
        return slack_conversation_anchor(channel=channel, slack_ts=slack_ts)
    return f"{_CONVERSATION_ANCHOR_PREFIX}{quote(kind, safe='')}/{quote(key, safe='')}/conversation"


def is_conversation_anchor(issue_url: str) -> bool:
    if is_slack_conversation_anchor(issue_url):
        return True
    if not issue_url.startswith(_CONVERSATION_ANCHOR_PREFIX):
        return False
    parts = issue_url.removeprefix(_CONVERSATION_ANCHOR_PREFIX).split("/")
    match parts:
        case [kind, key, "conversation"]:
            return bool(kind and key)
        case _:
            return False


def is_slack_conversation_anchor(issue_url: str) -> bool:
    return issue_url.startswith(_SLACK_CONVERSATION_ANCHOR_PREFIX)


_GITHUB_RE = re.compile(r"^/(?P<slug>[^/]+/[^/]+)/(?:issues|pull|pulls)/\d+/?$")

_GITHUB_PR_RE = re.compile(r"^/(?P<slug>[^/]+/[^/]+)/(?:pull|pulls)/(?P<number>\d+)/?$")
_GITLAB_MR_RE = re.compile(r"^/(?P<slug>.+?)/(?:-/)?merge_requests/(?P<number>\d+)/?$")

# Issue-only (never PR/MR): GitLab issues and merge requests are separate
# numbering sequences within the same project, so a PR/MR path must never
# feed the repo-namespaced key below — issue #5 and merge request !5 could
# otherwise collide on the same key.
_GITHUB_ISSUE_RE = re.compile(r"^/(?P<slug>[^/]+/[^/]+)/issues/(?P<number>\d+)/?$")
_GITLAB_ISSUE_RE = re.compile(r"^/(?P<slug>.+?)/-/(?:issues|work_items)/(?P<number>\d+)/?$")


def slug_from_issue_or_pr_url(url_path: str) -> str:
    """Return the repo slug for *url_path* (a ``urlparse(...).path``).

    Recognises GitHub ``/<owner>/<repo>/issues|pull/<n>`` and GitLab
    ``/<path>/-/issues|work_items|merge_requests/<iid>``. Returns ``""``
    when *url_path* matches neither shape.
    """
    if issue := GitLabIssuePath.parse(url_path):
        return issue.project
    gitlab = _GITLAB_MR_RE.fullmatch(url_path)
    if gitlab is not None:
        return gitlab["slug"]
    github = _GITHUB_RE.match(url_path)
    if github is not None:
        return github["slug"]
    return ""


def pr_ref_from_url(url: str) -> PrRef | None:
    """Parse a full PR/MR web URL into a :class:`PrRef`, or ``None`` if unrecognised.

    Recognises GitHub ``https://github.com/<owner>/<repo>/pull/<n>`` and
    GitLab ``https://<host>/<group>/.../<repo>/-/merge_requests/<iid>``,
    including the provider spelling without ``/-``. The forge is inferred from the MR path shape and,
    failing that, from a ``gitlab`` hostname; otherwise GitHub.
    """
    try:
        parsed = urlparse(url)
        host = normalized_host(parsed.hostname or "")
    except ValueError:
        return None
    path = parsed.path
    authority = parsed.netloc.casefold() if host else ""
    gitlab = _GITLAB_MR_RE.match(path)
    if gitlab is not None:
        return PrRef(gitlab["slug"], int(gitlab["number"]), "gitlab", host, authority)
    github = _GITHUB_PR_RE.match(path)
    if github is not None:
        host_kind = "gitlab" if "gitlab" in host else "github"
        return PrRef(github["slug"], int(github["number"]), host_kind, host, authority)
    return None


class GitLabIssuePath(NamedTuple):
    project: str
    number: str

    @classmethod
    def parse(cls, url_path: str) -> Self | None:
        match = _GITLAB_ISSUE_RE.fullmatch(url_path)
        return cls(match["slug"], match["number"]) if match is not None else None


def _repo_namespaced_key_from_path(url_path: str) -> str:
    """Return the collision-free ``<repo-slug>#<issue-number>`` key for *url_path*.

    Recognises GitHub ``/<owner>/<repo>/issues/<n>`` and GitLab
    ``/<path>/-/issues|work_items/<iid>`` — issue references only, never a
    PR/MR path (see the note on :data:`_GITHUB_ISSUE_RE`). Returns ``""``
    when *url_path* matches neither shape, so a bare-number or non-forge
    ``issue_url`` (a reviewer-role ticket keyed by a PR/MR URL, a
    ``dogfood-smoke://`` scheme, ...) is a deliberate no-op rather than a
    guessed key.
    """
    if gitlab := GitLabIssuePath.parse(url_path):
        return "#".join(gitlab)
    github = _GITHUB_ISSUE_RE.match(url_path)
    if github is not None:
        return f"{github['slug']}#{github['number']}"
    return ""


def repo_namespaced_key(url: str) -> str:
    """Return the collision-free ticket-context cache key for a full issue *url*.

    The canonical, collision-free ticket-context cache key:
    ``acme-eng/tracker#42`` and ``acme-api#42`` share a bare numeric IID
    but never collide on this key, since the full repo path is part of it.

    A URL **fragment** is appended when present, so the key stays as unique
    as the ``issue_url`` it is derived from. Synthetic loop tickets
    (the directive interpret + implement tickets, the outer-loop experiment
    tickets) all anchor on ONE umbrella issue and disambiguate solely via a
    fragment — ``.../issues/1#directive=5`` vs ``#directive-impl=5`` vs
    ``#outer-loop-experiment=7``. Without the fragment they would all collapse
    to the umbrella's own key and collide on the ``Ticket`` unique
    constraint; the fragment restores the "distinct ``issue_url`` ⇒ distinct
    key" invariant the constraint depends on. A real ``.../issues/42`` (no
    fragment) is unchanged.
    """
    parsed = urlparse(url)
    base = _repo_namespaced_key_from_path(parsed.path)
    if base and parsed.fragment:
        return f"{base}#{parsed.fragment}"
    return base


def project_slug_from_ref(ref: str) -> str:
    """Normalize a CLI-supplied *ref* to the canonical repo-project slug.

    Accepts either a literal ``owner/repo`` slug or a full issue/PR/MR web
    URL, resolving the URL case through the same :func:`slug_from_issue_or_pr_url`
    parser — one repo-slug extraction mechanism, reused
    rather than duplicated, for both the issue-scoped
    :func:`repo_namespaced_key` and this project-scoped (repo-only) key.
    Returns ``""`` for an empty *ref* or an unrecognised URL shape.
    """
    if not ref:
        return ""
    parsed = urlparse(ref)
    if parsed.scheme in {"http", "https"}:
        return slug_from_issue_or_pr_url(parsed.path)
    return ref.strip("/")


class ProjectLocation(NamedTuple):
    scheme: str
    host: str
    port: str
    path: str

    @classmethod
    def of(cls, ref: str) -> Self:
        """Where a bare path (no host), a project URL or the URL of one of its items puts the project."""
        parsed = urlparse(ref) if "://" in ref else None
        path = unquote((parsed.path if parsed else ref).lstrip("/").partition("/-/")[0]).removesuffix(".git")
        if parsed is None:
            return cls("", "", "", path)
        # As written: ``urlparse(...).port`` raises on a malformed port, and the session guard reads any URL.
        port = parsed.netloc.rpartition("@")[2].rpartition("]")[2].partition(":")[2]
        return cls(parsed.scheme, parsed.hostname or "", port, path)

    @property
    def url(self) -> str:
        """The project URL :meth:`of` reads back, or ``""`` without a host and a path."""
        if not (self.host and self.path):
            return ""
        host = f"[{self.host}]" if ":" in self.host else self.host
        port = f":{self.port}" if self.port else ""
        return f"{self.scheme}://{host}{port}/{self.path}"


def issue_url_forms(url: str) -> tuple[str, str]:
    """The canonical ``/-/issues/`` and the ``/-/work_items/`` spelling of one GitLab issue; a ticket may use either."""
    canonical = urldefrag(url)[0].rstrip("/").replace("/-/work_items/", "/-/issues/")
    return canonical, canonical.replace("/-/issues/", "/-/work_items/")


_PERMALINK_RE = re.compile(r"/archives/(?P<channel>[^/]+)(?:/p(?P<ts>\d+))?")
_SLACK_TS_FRACTIONAL_DIGITS = 6
_SLACK_TS = re.compile(rf"\d+\.\d{{{_SLACK_TS_FRACTIONAL_DIGITS}}}")


@dataclass(frozen=True, slots=True)
class SlackPermalink:
    channel: str
    ts: str = ""
    thread_ts: str = ""

    @classmethod
    def parse(cls, permalink: str, *, allow_channel: bool = False) -> Self | None:
        """Read a Slack archive link, including the thread root carried by a reply's permalink."""
        try:
            url = urlparse(unescape(permalink))
            host = url.hostname or ""
        except ValueError:
            return None
        if url.scheme != "https" or (host != "slack.com" and not host.endswith(".slack.com")):
            return None
        if (match := _PERMALINK_RE.fullmatch(url.path.rstrip("/"))) is None:
            return None
        digits = match["ts"] or ""
        if not digits:
            return cls(match["channel"], "") if allow_channel else None
        thread_ts = parse_qs(url.query).get("thread_ts", [""])[0]
        if len(digits) <= _SLACK_TS_FRACTIONAL_DIGITS or (thread_ts and not _SLACK_TS.fullmatch(thread_ts)):
            return None
        split_at = -_SLACK_TS_FRACTIONAL_DIGITS
        return cls(match["channel"], f"{digits[:split_at]}.{digits[split_at:]}", thread_ts)
