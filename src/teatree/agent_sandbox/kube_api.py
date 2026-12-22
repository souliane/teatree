"""The few Kubernetes API calls the worker makes, as its own service account and never through the egress proxy."""

import json
import socket
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from teatree.core.runtime_host import KUBERNETES_HOST_VARIABLE

SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
PORT_SETTING = "KUBERNETES_SERVICE_PORT"
TIMEOUT_SECONDS = 10.0
JSON = "application/json"
MERGE_PATCH = "application/merge-patch+json"
FIRST_ERROR_STATUS = 400
TEMPLATE_NAME = "agent-run"
WORKER_POD_SETTING = "FACTORY_AGENT_WORKER_POD"
PODS = "/api/v1/namespaces/{namespace}/pods"

type Document = dict[str, object]


class KubeApiError(RuntimeError):
    """The API refused or did not answer; *status* is its answer's, 0 when it gave none."""

    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True, slots=True)
class KubeApi:
    base_url: str
    namespace: str
    token_path: Path
    ca_path: Path | None

    @classmethod
    def in_cluster(cls, env: Mapping[str, str]) -> "KubeApi":
        if not (host := env.get(KUBERNETES_HOST_VARIABLE)):
            msg = f"{KUBERNETES_HOST_VARIABLE} is not set, so this process is not in a cluster"
            raise KubeApiError(msg)
        try:
            namespace = (SERVICE_ACCOUNT_DIR / "namespace").read_text(encoding="utf-8").strip()
        except OSError as exc:
            msg = f"no service account is mounted at {SERVICE_ACCOUNT_DIR}: {exc}"
            raise KubeApiError(msg) from exc
        return cls(
            f"https://{host}:{env.get(PORT_SETTING, '443')}",
            namespace,
            SERVICE_ACCOUNT_DIR / "token",
            SERVICE_ACCOUNT_DIR / "ca.crt",
        )

    def _connection(self, timeout: float) -> HTTPConnection:
        url = urlsplit(self.base_url)
        if url.scheme != "https":
            return HTTPConnection(url.hostname or "", url.port, timeout=timeout)
        context = ssl.create_default_context(cafile=str(self.ca_path) if self.ca_path else None)
        return HTTPSConnection(url.hostname or "", url.port, timeout=timeout, context=context)

    def call(
        self,
        method: str,
        path: str,
        *,
        body: Document | None = None,
        query: Mapping[str, str] | None = None,
        content_type: str = JSON,
    ) -> Document:
        where = path.format(namespace=self.namespace)
        try:
            token = self.token_path.read_text(encoding="utf-8").strip()
            connection = self._connection(TIMEOUT_SECONDS)
            try:
                connection.request(
                    method,
                    f"{where}{'?' + urlencode(query) if query else ''}",
                    body=json.dumps(body).encode() if body is not None else None,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": content_type},
                )
                answer = connection.getresponse()
                status, payload = answer.status, answer.read()
            finally:
                connection.close()
            document = json.loads(payload or b"{}")
        except (OSError, HTTPException, ValueError) as exc:
            msg = f"the Kubernetes API did not answer {method} {where}: {exc}"
            raise KubeApiError(msg) from exc
        if status >= FIRST_ERROR_STATUS:
            said = document.get("message", "") if isinstance(document, dict) else ""
            msg = f"the Kubernetes API answered {status} to {method} {where}: {said}"
            raise KubeApiError(msg, status=status)
        return document


def document_at(value: object, *keys: str) -> object:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def entries_at(value: object, *keys: str) -> list[object]:
    found = document_at(value, *keys)
    return found if isinstance(found, list) else []


def text_at(value: object, *keys: str) -> str:
    found = document_at(value, *keys)
    return "" if found is None else str(found)


def worker_pod_env() -> dict[str, str]:
    """Names the worker's own pod to the run's client, so the run's pod lands on the node that holds the seat."""
    return {WORKER_POD_SETTING: socket.gethostname()}
