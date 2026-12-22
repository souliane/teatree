"""Which Notion URLs the factory reads: a page or a file, decided on the exact parsed host, every other URL refused."""

from enum import StrEnum
from urllib.parse import urlsplit, urlunsplit

PAGE_HOSTS = frozenset({"notion.so", "www.notion.so", "app.notion.com"})
PUBLIC_PAGE_DOMAIN = "notion.site"
FILE_HOSTS = frozenset({"file.notion.so", "prod-files-secure.s3.us-west-2.amazonaws.com"})
_HTTPS_PORT = 443


class NotionUrlKind(StrEnum):
    PAGE = "page"
    FILE = "file"


class NotionUrlRefusedError(ValueError):
    """A URL that is not https on a Notion page or file host, so nothing is requested from it."""


def notion_url_kind(url: str) -> NotionUrlKind:
    parts = urlsplit(url.strip())
    host = parts.hostname or ""
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        raise _refused(url, "only an https URL with no credentials in it is read")
    if parts.port not in {None, _HTTPS_PORT}:
        raise _refused(url, "only the default https port is read")
    if host in FILE_HOSTS:
        return NotionUrlKind.FILE
    if host in PAGE_HOSTS or host.partition(".")[2] == PUBLIC_PAGE_DOMAIN:
        return NotionUrlKind.PAGE
    raise _refused(url, f"{host or 'its host'} is not a Notion page or file host")


def require_file_url(url: str) -> None:
    if notion_url_kind(url) is not NotionUrlKind.FILE:
        raise _refused(url, f"a file is downloaded only from {', '.join(sorted(FILE_HOSTS))}")


def address_of(url: str) -> str:
    """*url* as a log, a card or a cached file may show it: no credentials, query or fragment."""
    parts = urlsplit(url.strip())
    host = parts.hostname or ""
    return urlunsplit((parts.scheme, f"[{host}]" if ":" in host else host, parts.path, "", ""))


def _refused(url: str, why: str) -> NotionUrlRefusedError:
    return NotionUrlRefusedError(f"refused {address_of(url)}: {why}")
