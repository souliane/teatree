"""Registering the factory GitHub App from its manifest: a form a person submits once, then the code exchange.

GitHub answers the exchange with the App's id, its private key and its webhook secret. The two secrets are written
as files under the names the caller gives (the registry's cluster ids), mode 0600, into a directory the operator
names; nothing secret is printed. The App's client secret is not kept: nothing reads it yet.
"""

import html
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from teatree.backends.github.api import api_app_call
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError

MANIFEST_FORM_URL = "https://github.com/settings/apps/new"
_CODE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_FILE_MODE = 0o600


class RegistrationError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AppCredentials:
    app_id: int
    slug: str
    client_id: str
    webhook_secret: str = field(repr=False)
    private_key: str = field(repr=False)

    @classmethod
    def from_conversion(cls, data: RawAPIDict) -> Self:
        app_id = data.get("id")
        texts = {name: data.get(name) for name in ("slug", "client_id", "webhook_secret", "pem")}
        if type(app_id) is not int or app_id < 1:
            msg = "the conversion answer carries no App id"
            raise RegistrationError(msg)
        if missing := sorted(name for name, value in texts.items() if not isinstance(value, str) or not value):
            msg = f"the conversion answer lacks {', '.join(missing)}"
            raise RegistrationError(msg)
        return cls(app_id, str(texts["slug"]), str(texts["client_id"]), str(texts["webhook_secret"]), str(texts["pem"]))

    @property
    def installation_url(self) -> str:
        return f"https://github.com/apps/{self.slug}/installations/new"


def exchange_code(code: str) -> AppCredentials:
    if not _CODE.fullmatch(code):
        msg = "the code from GitHub is malformed"
        raise RegistrationError(msg)
    try:
        return AppCredentials.from_conversion(
            api_app_call("POST", f"app-manifests/{code}/conversions", None, bearer="")
        )
    except CommandFailedError as exc:
        msg = f"the code exchange failed ({exc.stderr}); a code works once, so create the App again"
        raise RegistrationError(msg) from exc


def write_secret_files(files: dict[str, str], directory: Path, *, replace: bool) -> list[str]:
    """Write each secret to *directory*/<its name>, readable by its owner alone; an existing file needs *replace*."""
    if not replace and (taken := sorted(name for name in files if (directory / name).exists())):
        msg = f"{', '.join(taken)} already exist in {directory}; --replace overwrites them"
        raise RegistrationError(msg)
    for name, value in files.items():
        descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=f".{name}.")
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(value if value.endswith("\n") else f"{value}\n")
        Path(temporary).chmod(_FILE_MODE)
        Path(temporary).replace(directory / name)
    return sorted(files)


def form_page(manifest_json: str, *, state: str) -> str:
    """A page whose form sends the manifest to GitHub; opened in a browser, it creates the App on submit."""
    action = html.escape(f"{MANIFEST_FORM_URL}?state={state}", quote=True)
    value = html.escape(manifest_json, quote=True)
    return (
        f'<form method="post" action="{action}"><input type="hidden" name="manifest" value="{value}">'
        "<button>Create the GitHub App</button></form>"
    )
