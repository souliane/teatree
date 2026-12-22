"""The URL of a Django PostgreSQL connection's settings, for a process or reader that opens it by URL."""

from collections.abc import Mapping
from urllib.parse import quote


def database_url_of(settings: Mapping[str, object], name: str | None = None) -> str:
    credentials = f"{quote(str(settings['USER']), safe='')}:{quote(str(settings['PASSWORD']), safe='')}"
    return f"postgresql://{credentials}@{settings['HOST']}:{settings['PORT']}/{name or settings['NAME']}"
