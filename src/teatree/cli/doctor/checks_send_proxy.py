"""Check that overlays with outbound destinations can pass the send proxy."""

import typer
from django.core.exceptions import ImproperlyConfigured

from teatree import config
from teatree.core import overlay_loader
from teatree.core.review.review_route import review_channels_of
from teatree.core.send_proxy import SendChannel, channel_for_forge, destination_allowed, normalized_forge_repo
from teatree.utils.forge import forge_from_remote
from teatree.utils.git_remote import slug_from_remote


def _check_send_proxy_allowlist() -> bool:
    """Fail when destinations lack coverage in the global sender allowlist."""
    ok = True
    for entry in config.discover_overlays():
        try:
            overlay = overlay_loader.get_overlay(entry.name)
            repos = overlay.get_repos()
            channels = review_channels_of(overlay)
        except (ImportError, ImproperlyConfigured, RuntimeError, ValueError) as exc:
            typer.echo(f"FAIL  could not load overlay {entry.name!r} for send-proxy check: {exc}")
            ok = False
            continue
        if not repos and not channels:
            continue
        try:
            destinations: list[tuple[SendChannel, str]] = []
            for repo in repos:
                remote = overlay.repo_clone_url(repo) or repo
                channel = channel_for_forge(forge_from_remote(remote) or "github")
                destinations.append((channel, normalized_forge_repo(slug_from_remote(remote))))
        except RuntimeError as exc:
            typer.echo(f"FAIL  invalid forge destination for overlay {entry.name!r}: {exc}")
            ok = False
            continue
        destinations.extend((SendChannel.SLACK, channel_id) for _name, channel_id in channels)
        for channel, destination in destinations:
            if destination_allowed(channel, destination, overlay=""):
                continue
            typer.echo(
                f"FAIL  global send_proxy_allowlist does not cover {channel.value}:{destination} "
                f"for overlay {entry.name!r}. Set it with "
                '`t3 teatree config_setting set send_proxy_allowlist \'["github:owner/repo","slack:C123"]\'`.'
            )
            ok = False
    return ok
