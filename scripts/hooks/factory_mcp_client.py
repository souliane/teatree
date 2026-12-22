"""Authenticated stateless calls from the installed plugin."""

import argparse
import base64
import json
import os
import re
import shutil
import signal
import subprocess
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_SCRIPTS = PLUGIN_ROOT / "hooks/scripts"
SIGN_IN_HELPER = PLUGIN_SCRIPTS / "mcp_sign_in_header.sh"
PLUGIN_ENDPOINT_OPTION = "CLAUDE_PLUGIN_OPTION_MCP_URL"
SIGN_IN_TIMEOUT_SECONDS = 5
_COMMAND_NOT_FOUND = 127
_SIGNED_OUT = "signed-out"
_NO_HELPER = "no-helper"
_NO_CURL = "no-curl"
_NO_URL = "no-url"
_UNREACHABLE = "unreachable"
_BAD_REPLY = "bad-reply"
_RPC_ERROR = "error"
_BEARER = re.compile(r"Bearer [0-9A-Za-z._~+/-]+=*")


class FactoryMcpError(RuntimeError):
    def __init__(self, state: str, message: str) -> None:
        super().__init__(message)
        self.state = state


def _run(arguments: Sequence[str], *, timeout: float, stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    with subprocess.Popen(
        arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
    ) as process:
        try:
            stdout, stderr = process.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise
        return subprocess.CompletedProcess(arguments, process.wait(), stdout, stderr)


def _helper_output(script: Path, *arguments: str, timeout: float) -> str:
    try:
        reply = _run([str(script), *arguments], timeout=timeout)
        reply.check_returncode()
        return reply.stdout.decode().strip()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        missing = isinstance(exc, FileNotFoundError) or (
            isinstance(exc, subprocess.CalledProcessError) and exc.returncode == _COMMAND_NOT_FOUND
        )
        message = f"the installed factory helper {script.name} did not answer"
        raise FactoryMcpError(_NO_HELPER if missing else _SIGNED_OUT, message) from exc


def _authorization(timeout: float) -> str:
    try:
        headers = json.loads(_helper_output(SIGN_IN_HELPER, timeout=timeout))
    except ValueError as exc:
        message = "the installed factory sign-in helper did not return authorization"
        raise FactoryMcpError(_SIGNED_OUT, message) from exc
    header = headers.get("Authorization") if isinstance(headers, dict) else None
    if not isinstance(header, str) or not _BEARER.fullmatch(header):
        message = "the installed factory sign-in helper did not return a bearer token"
        raise FactoryMcpError(_SIGNED_OUT, message)
    return header


def _https_endpoint(endpoint: str) -> str:
    try:
        url = urlsplit(endpoint)
        if (
            url.scheme == "https"
            and url.hostname
            and url.username is None
            and not url.fragment
            and not any(character.isspace() for character in endpoint)
        ):
            return endpoint
    except ValueError:
        pass
    message = "the factory MCP endpoint needs a configured HTTPS address"
    raise FactoryMcpError(_NO_URL, message)


def _token_identity(authorization: str) -> tuple[str, ...]:
    try:
        _, payload, _ = authorization.removeprefix("Bearer ").split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        return ()
    if not isinstance(claims, dict):
        return ()
    identity = tuple(claims.get(name) for name in ("iss", "sub", "email"))
    return identity if all(isinstance(value, str) and value.strip() for value in identity) else ()


def _curl() -> str:
    if executable := shutil.which("curl"):
        return executable
    message = "curl is not installed"
    raise FactoryMcpError(_NO_CURL, message)


def _post(endpoint: str, authorization: str, body: bytes, timeout: float) -> bytes:
    with TemporaryDirectory(prefix="factory-mcp-") as directory:
        request, response = (Path(directory) / name for name in ("request.json", "response.json"))
        request.write_bytes(body)
        try:
            reply = _run(
                [
                    _curl(),
                    "--disable",
                    "-sS",
                    "-o",
                    str(response),
                    "-w",
                    "%{http_code}",
                    "--proto",
                    "=https",
                    "--connect-timeout",
                    "5",
                    "--max-time",
                    str(timeout),
                    "-X",
                    "POST",
                    "-H",
                    "Content-Type: application/json",
                    "-H",
                    "Accept: application/json",
                    "--data-binary",
                    f"@{request}",
                    "-K",
                    "-",
                    "--url",
                    endpoint,
                ],
                timeout=timeout,
                stdin=f'header = "Authorization: {authorization}"\n'.encode(),
            )
            reply.check_returncode()
            status = int(reply.stdout)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            message = "the factory did not answer"
            raise FactoryMcpError(_UNREACHABLE, message) from exc
        if status != HTTPStatus.OK:
            message = f"the factory returned HTTP {status}"
            raise FactoryMcpError({401: "signed-out", 403: "refused"}.get(status, "unreachable"), message)
        return response.read_bytes()


def _structured_reply(tool: str, body: bytes) -> bytes:
    message = f"the factory did not return a successful {tool} result"
    try:
        document = json.loads(body)
    except ValueError as exc:
        raise FactoryMcpError(_BAD_REPLY, message) from exc
    if not isinstance(document, dict) or document.get("jsonrpc") != "2.0" or document.get("id") != 1:
        raise FactoryMcpError(_BAD_REPLY, message)
    if "error" in document:
        raise FactoryMcpError(_RPC_ERROR, message)
    result = document.get("result")
    if not isinstance(result, dict):
        raise FactoryMcpError(_BAD_REPLY, message)
    if result.get("isError"):
        details = json.dumps(result.get("content"))
        state = "error"
        if "has no entry in the access table" in details:
            state = "no-tool"
        elif " refused: " in details:
            state = "refused"
        raise FactoryMcpError(state, message)
    structured = result.get("structuredContent")
    if not isinstance(structured, dict):
        raise FactoryMcpError(_BAD_REPLY, message)
    return json.dumps(structured, separators=(",", ":")).encode()


@dataclass(frozen=True)
class FactoryClient:
    endpoint: str
    authorization: str = field(repr=False)

    @staticmethod
    def configured_endpoint() -> str:
        endpoint = _https_endpoint(os.environ.get(PLUGIN_ENDPOINT_OPTION, ""))
        manifest_path = PLUGIN_ROOT / ".claude-plugin" / "plugin.json"
        try:
            default = json.loads(manifest_path.read_text(encoding="utf-8"))["userConfig"]["mcp_url"]["default"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            message = "the factory plugin's MCP option could not be read"
            raise FactoryMcpError(_NO_URL, message) from exc
        if endpoint == default:
            message = "configure the active factory plugin's MCP address"
            raise FactoryMcpError(_NO_URL, message)
        return endpoint

    @classmethod
    def signed_in(cls, *, endpoint: str | None = None, timeout: float = SIGN_IN_TIMEOUT_SECONDS) -> "FactoryClient":
        resolved = cls.configured_endpoint() if endpoint is None else _https_endpoint(endpoint)
        return cls(resolved, _authorization(timeout))

    @property
    def capture_binding(self) -> str:
        # The factory verifies the same bearer on the request. The local queue only compares identities.
        identity = _token_identity(self.authorization)
        return sha256(json.dumps((self.endpoint, *identity)).encode()).hexdigest() if identity else ""

    def call(self, tool: str, arguments: Mapping[str, str], *, timeout: float) -> bytes:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": dict(arguments)},
        }
        body = _post(self.endpoint, self.authorization, json.dumps(request, separators=(",", ":")).encode(), timeout)
        return _structured_reply(tool, body)


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("tool")
    parser.add_argument("endpoint")
    parser.add_argument("budget", type=float)
    args = parser.parse_args()
    try:
        _curl()
        client = FactoryClient.signed_in(endpoint=args.endpoint, timeout=min(SIGN_IN_TIMEOUT_SECONDS, args.budget))
        body = client.call(args.tool, {}, timeout=args.budget)
    except FactoryMcpError as exc:
        print(exc.state)
    except OSError:
        print("unreachable")
    else:
        print("ok")
        print(body.decode())


if __name__ == "__main__":
    main()
