"""The CI configuration path a project is set to, read from the forge with the login git already holds for it."""

import http.client
import json
import ssl
from collections.abc import Callable
from urllib.parse import quote, urlsplit

from teatree.forge_writer.rules.ci_files import CiPathReader, CiPathUnreadableError

CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
TIMEOUT_SECONDS = 10.0
FIELD = "ci_config_path"
OK = 200


def credential_request(api: str, project: str) -> str:
    parts = urlsplit(api)
    return f"protocol={parts.scheme}\nhost={parts.netloc}\npath={project}.git\n\n"


def password_of(answer: str) -> str:
    return next((line.removeprefix("password=") for line in answer.splitlines() if line.startswith("password=")), "")


def _connection(api: str) -> http.client.HTTPConnection:
    parts = urlsplit(api)
    if parts.scheme == "https":
        context = ssl.create_default_context(cafile=CA_BUNDLE)
        return http.client.HTTPSConnection(parts.netloc, timeout=TIMEOUT_SECONDS, context=context)
    return http.client.HTTPConnection(parts.netloc, timeout=TIMEOUT_SECONDS)


def forge_ci_path(api: str, token: Callable[[str], str]) -> CiPathReader:
    def read(project: str) -> str | None:
        headers = {"PRIVATE-TOKEN": secret} if (secret := token(project)) else {}
        connection = _connection(api)
        try:
            connection.request("GET", f"{urlsplit(api).path}/projects/{quote(project, safe='')}", headers=headers)
            answer = connection.getresponse()
            status, body = answer.status, json.loads(answer.read())
        except (OSError, http.client.HTTPException, ValueError) as exc:
            msg = f"the forge gave no readable answer for {project} ({type(exc).__name__})"
            raise CiPathUnreadableError(msg) from exc
        finally:
            connection.close()
        if status != OK or not isinstance(body, dict) or FIELD not in body:
            msg = f"the forge's answer for {project} (HTTP {status}) does not carry {FIELD}"
            raise CiPathUnreadableError(msg)
        return body[FIELD]

    return read
