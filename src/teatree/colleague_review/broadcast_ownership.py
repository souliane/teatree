from collections.abc import Iterable

from teatree.core.overlay_loader import infer_overlay_for_url
from teatree.forge_client.trusted_forge import UntrustedForgeHostError, trusted_forge_base
from teatree.loop.scanners.repository_scope import review_grant_refusal, warn_skipped
from teatree.url_classify import Forge, forge_of

_SOURCE = "slack_broadcasts"


def owned_urls(urls: Iterable[str]) -> list[str]:
    owned: list[str] = []
    for url in urls:
        if refusal := review_grant_refusal(url):
            warn_skipped(_SOURCE, url, refusal)
            continue
        if not infer_overlay_for_url(url):
            warn_skipped(_SOURCE, url, "no overlay claims it")
            continue
        try:
            if forge_of(url) is Forge.GITLAB:
                trusted_forge_base(url)
        except UntrustedForgeHostError as exc:
            warn_skipped(_SOURCE, url, f"not on the configured forge: {exc.reason}")
        else:
            owned.append(url)
    return owned
