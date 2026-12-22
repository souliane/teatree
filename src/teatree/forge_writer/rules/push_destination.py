"""Where a push goes: the URLs each named remote, or the default one, pushes to, and the governed project."""

from collections.abc import Sequence

from teatree.config.repos_row import RemoteRepository
from teatree.forge_writer.rules.ruled import UNPARSEABLE_REMOTE, governed_destination
from teatree.utils.default_tip import GitRun


def _lines(run: GitRun, *argv: str) -> list[str]:
    code, text = run(*argv)
    return text.splitlines() if code == 0 else []


def _urls_of(run: GitRun, name: str) -> list[str]:
    resolved = (
        _lines(run, "remote", "get-url", "--all", "--push", name)
        or _lines(run, "remote", "get-url", "--all", name)
        or _lines(run, "ls-remote", "--get-url", name)
        or [name]
    )
    configured = _lines(run, "config", "--get-all", f"remote.{name}.pushurl") or _lines(
        run, "config", "--get-all", f"remote.{name}.url"
    )
    return [*resolved, *(url for url in (name, *configured) if RemoteRepository.from_url(url) is not None)]


def _default_remote(run: GitRun) -> str:
    branch = run("symbolic-ref", "--short", "-q", "HEAD")[1].strip()
    keys = (
        *((f"branch.{branch}.pushRemote",) if branch else ()),
        "remote.pushDefault",
        *((f"branch.{branch}.remote",) if branch else ()),
    )
    return next((value for key in keys if (value := run("config", "--get", key)[1].strip())), "origin")


def destination_urls(run: GitRun, named: Sequence[str]) -> list[str]:
    candidates = named or [_default_remote(run)]
    return [url for name in dict.fromkeys(candidates) for url in _urls_of(run, name)]


def governed_targets(urls: Sequence[str]) -> tuple[RemoteRepository, ...]:
    return tuple(
        dict.fromkeys(
            target
            for url in urls
            if (target := RemoteRepository.from_url(url)) is not None and governed_destination(target)
        )
    )


def ruled_destination(run: GitRun, named: Sequence[str]) -> str:
    """The one governed project *named* pushes to; ``""`` for none, unparseable for several or an unread URL."""
    urls = destination_urls(run, named)
    if any(RemoteRepository.from_url(url) is None and RemoteRepository.push_refusal(url) for url in urls):
        return UNPARSEABLE_REMOTE
    targets = governed_targets(urls)
    return UNPARSEABLE_REMOTE if len(targets) > 1 else (targets[0].project if targets else "")
