"""The GitHub reader the backends app installs for the reaction judge: a pull request's head, under its read token."""

import httpx

from teatree.backends.github.client import GitHubCodeHost
from teatree.backends.github.pr_reads import pr_ref
from teatree.core.forge_host_factory import code_host_for_url
from teatree.core.publishing.forge_head import ForgeHead, ForgeHeadUnreadableError
from teatree.core.self_forge_identities import declared_identities_for_url, self_identity_set
from teatree.utils.run import CommandFailedError


def forge_head_for_url(url: str) -> ForgeHead:
    """Read with the bot token, else the App's read token; a URL neither reads is unreadable, never unapproved."""
    if (parsed := pr_ref(url)) is None:
        msg = f"{url} is not a GitHub pull request"
        raise ForgeHeadUnreadableError(msg)
    if not isinstance(host := code_host_for_url(url), GitHubCodeHost):
        msg = f"no bot token and no App read token reads {url}"
        raise ForgeHeadUnreadableError(msg)
    try:
        return host.read_forge_head(
            slug=parsed[0],
            pr_id=parsed[1],
            factory_logins=declared_identities_for_url(url),
            own_logins=self_identity_set(url),
        )
    except (CommandFailedError, httpx.HTTPError, ValueError) as failed:
        raise ForgeHeadUnreadableError(str(failed)) from failed
