"""Forge classification from a URL or git remote — one source of truth.

Both the URL-based and repo-origin-based backend resolvers select the forge
through :func:`forge_from_remote`, so a gitlab.com / self-hosted GitLab repo always
resolves to the GitLab backend and a github.com repo to the GitHub backend, regardless
of which tokens an overlay happens to carry.
"""

from typing import Final, Literal

from teatree.utils.git_remote import web_base_from_remote

FORGES = frozenset({"github", "gitlab"})
#: An overlay that names no forge reads both, GitLab first.
UNPINNED_FORGES = ("gitlab", "github")
GITHUB_API_URL = "https://api.github.com"
GITLAB_API_URL = "https://gitlab.com/api/v4"
#: The git credential username each forge takes with a token; a GitHub App installation token needs this one.
GIT_TOKEN_USERNAMES = {"gitlab": "oauth2", "github": "x-access-token"}
#: The web host each forge's remotes name, which git's credential sections are keyed on.
FORGE_HOSTS = {"gitlab": "gitlab.com", "github": "github.com"}
#: The overlay credential each forge's token is routed through.
FORGE_TOKEN_CREDENTIALS = {"gitlab": "gitlab_token", "github": "github_token"}
#: Where each forge serves a merge or pull request under its project's web address.
PULL_REQUEST_PATHS = {"gitlab": "-/merge_requests", "github": "pull"}
#: The fragment each forge gives a comment on an item's page, which the comment's id is appended to.
NOTE_ANCHORS = {"gitlab": "#note_", "github": "#issuecomment-"}
#: Each forge's web search for issues, which a search term is appended to.
ISSUE_SEARCH_PATHS = {"gitlab": "search?scope=issues&search=", "github": "search?type=issues&q="}


def pull_request_url(forge: str, project: str, number: int) -> str:
    """The web address of *project*'s merge or pull request *number* on *forge*'s public host."""
    return f"https://{FORGE_HOSTS[forge]}/{project}/{PULL_REQUEST_PATHS[forge]}/{number}"


def note_url(item_url: str, note_id: object) -> str:
    """The address of comment *note_id* on the issue or merge request at *item_url*."""
    return f"{item_url}{NOTE_ANCHORS[forge_from_remote(item_url) or 'gitlab']}{note_id}"


def issue_search_url(forge: str) -> str:
    """The prefix of *forge*'s web issue search a term is appended to; ``""`` for a forge with none."""
    return f"https://{FORGE_HOSTS[forge]}/{ISSUE_SEARCH_PATHS[forge]}" if forge in ISSUE_SEARCH_PATHS else ""


def auth_headers(forge: str, token: str) -> dict[str, str]:
    """The headers that carry *token* to *forge*'s REST API."""
    if forge == "github":
        return {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"}
    return {"PRIVATE-TOKEN": token}


#: The variable a push lane hands its token in, one per forge, so one forge's helper never sees another's token.
PUSH_TOKEN_ENV = {"gitlab": "FACTORY_GITLAB_PUSH_TOKEN", "github": "FACTORY_GITHUB_PUSH_TOKEN"}
#: The variables a judged push names its one-off remote's settings in; git reads them only where the command says so.
PUSH_REMOTE_ENV_PREFIX: Final = "FACTORY_PUSH_REMOTE_"


def forge_of_api(base_url: str) -> Literal["github", "gitlab"]:
    """The forge an API client talks to, from its base URL; every base but GitHub's is a GitLab instance."""
    return "github" if base_url.rstrip("/") == GITHUB_API_URL else "gitlab"


def unsupported_forge(forge: str, feature: str, subject: str = "") -> str:
    """The one refusal text for a *feature* that has no arm on *forge* yet; each caller raises its own type."""
    where = f" ({subject!r})" if subject else ""
    return f"{forge or 'unknown'} is not a supported forge for {feature} yet{where}"


def normalize_forge(value: str) -> str:
    """*value* as a known forge token (``github`` / ``gitlab``), or ``""``.

    The single normalization boundary for a forge string that arrives as text
    rather than as a URL — the ``--forge`` CLI flag and the persisted
    ``MergeClear.host_kind`` column — so an unknown token can never reach
    :class:`~teatree.utils.pr_ref.PrRef` as a transport.
    """
    candidate = value.strip().lower()
    return candidate if candidate in FORGES else ""


def forges_read(pinned: str) -> tuple[str, ...]:
    """The forges an overlay reads: the one its ``code_host`` names, else both."""
    if pinned not in {"", *FORGES}:
        msg = f"Unknown code_host: {pinned!r}"
        raise ValueError(msg)
    return (pinned,) if pinned else UNPINNED_FORGES


def forge_from_host(host: str) -> Literal["github", "gitlab", ""]:
    """Classify a bare forge host name (``github.com``, ``gitlab.corp.example``).

    The host-only half of :func:`forge_from_remote`, callable on its own by a
    caller that already holds a host rather than a URL — notably the
    forge-host-keyed ``OverlayConfig.owned_repos`` registry, whose keys are bare
    hosts that :func:`web_base_from_remote` cannot parse.
    """
    lowered = host.strip().lower()
    if "github.com" in lowered:
        return "github"
    if "gitlab" in lowered:
        return "gitlab"
    return ""


def forge_from_remote(remote_url: str) -> Literal["github", "gitlab", ""]:
    """Classify a URL or git remote by its host.

    ``"github"`` for a github.com host, ``"gitlab"`` for gitlab.com or a
    self-hosted GitLab host (host substring ``gitlab``), ``""`` for an
    unrecognised / empty host.
    """
    return forge_from_host(web_base_from_remote(remote_url))
