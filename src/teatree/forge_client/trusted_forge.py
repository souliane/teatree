from urllib.parse import urlsplit

from teatree.core.forge_host_factory import ref_forge
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.forge import FORGE_HOSTS
from teatree.utils.forge_server import UntrustedForgeHostError, configured_server
from teatree.utils.url_slug import slug_from_issue_or_pr_url

__all__ = ["UntrustedForgeHostError", "trusted_forge_base", "trusted_forge_link"]


def trusted_forge_base(url: str) -> str:
    return configured_server(url, str(get_overlay(FACTORY_OVERLAY).config.gitlab_url))


def trusted_forge_link(url: str) -> str:
    """The forge *url* links into: the configured GitLab, or GitHub for a repository declared there; else it raises."""
    try:
        configured_server(url, f"https://{FORGE_HOSTS['github']}")
    except UntrustedForgeHostError:
        trusted_forge_base(url)
        return "gitlab"
    if ref_forge(slug_from_issue_or_pr_url(urlsplit(url).path)) != "github":
        raise UntrustedForgeHostError(url, "its repository is not declared on github.com")
    return "github"
