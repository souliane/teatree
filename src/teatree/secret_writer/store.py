import base64
from http import HTTPStatus

import httpx

from teatree.google_tokens.leases import TokenSource, TokenUnavailableError
from teatree.secret_store.factory_secrets import REPLICA_LOCATION_SETTING, replica_location, secret_project
from teatree.types import RawAPIDict

ENDPOINT = "https://secretmanager.googleapis.com"
LABELS = {"purpose": "factory", "component": "secret-writer"}
_CRC32C_POLYNOMIAL = 0x82F63B78


def crc32c(data: bytes) -> int:
    """The Castagnoli CRC Secret Manager checks a version's payload against before it stores it."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (_CRC32C_POLYNOMIAL if crc & 1 else 0)
    return crc ^ 0xFFFFFFFF


class StoreRefusalError(RuntimeError):
    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status


class SecretManagerStore:
    def __init__(
        self, tokens: TokenSource, *, project: str, location: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._tokens = tokens
        self._secrets = f"/v1/projects/{project}/secrets"
        self._location = location
        self._transport = transport or httpx.HTTPTransport()

    @classmethod
    def impersonating(cls, account: str) -> "SecretManagerStore":
        try:
            from teatree.google_tokens import issuer
        except ModuleNotFoundError as exc:
            if exc.name not in {"google", "google.auth", "requests"}:
                raise
            message = "install teatree[google] to use Google Secret Manager"
            raise ValueError(message) from None

        if not issuer.is_factory_service_account(account):
            message = f"the writer needs a service account in a project named by {issuer.PROJECTS_SETTING}"
            raise ValueError(message)
        if not (location := replica_location()):
            message = f"the secret writer stores in Secret Manager only once {REPLICA_LOCATION_SETTING} names a region"
            raise ValueError(message)
        return cls(issuer.ImpersonatedTokenSource(account), project=secret_project(), location=location)

    def add(self, secret_id: str, value: str) -> str:
        with self._google() as google:
            self._create(google, secret_id)
            return self._add_version(google, secret_id, value)

    def check(self, secret_id: str) -> None:
        """Refuse without a Google identity; a missing container is no refusal, since :meth:`add` makes it."""
        del secret_id
        self._google().close()

    def _google(self) -> httpx.Client:
        try:
            token = self._tokens.read().access_token
        except TokenUnavailableError:
            message = "the secret writer cannot reach its Google identity"
            raise StoreRefusalError(message, status=HTTPStatus.SERVICE_UNAVAILABLE) from None
        return httpx.Client(
            transport=self._transport,
            base_url=ENDPOINT,
            headers={"Authorization": f"Bearer {token}"},
            trust_env=False,
            follow_redirects=False,
            timeout=20,
        )

    def _create(self, google: httpx.Client, secret_id: str) -> httpx.Response:
        return self._post(
            google,
            "create the container",
            f"{self._secrets}?secretId={secret_id}",
            json={"replication": {"userManaged": {"replicas": [{"location": self._location}]}}, "labels": LABELS},
            accepted=frozenset({HTTPStatus.OK, HTTPStatus.CONFLICT}),
        )

    def _add_version(self, google: httpx.Client, secret_id: str, value: str) -> str:
        data = value.encode()
        added = self._post(
            google,
            "add the version",
            f"{self._secrets}/{secret_id}:addVersion",
            json={"payload": {"data": base64.b64encode(data).decode(), "dataCrc32c": str(crc32c(data))}},
        )
        try:
            reply = added.json()
            name, checked = str(reply["name"]), reply.get("clientSpecifiedPayloadChecksum")
        except (ValueError, KeyError, AttributeError):
            message = "Secret Manager answered the new version without its name"
            raise StoreRefusalError(message, status=HTTPStatus.BAD_GATEWAY) from None
        if checked is not True:
            message = "Secret Manager did not confirm the checksum of the new version"
            raise StoreRefusalError(message, status=HTTPStatus.BAD_GATEWAY)
        return name.rpartition("/versions/")[2]

    @staticmethod
    def _post(
        google: httpx.Client,
        step: str,
        path: str,
        *,
        json: RawAPIDict,
        accepted: frozenset[int] = frozenset({HTTPStatus.OK}),
    ) -> httpx.Response:
        try:
            response = google.post(path, json=json)
        except httpx.HTTPError:
            message = "Secret Manager is unavailable"
            raise StoreRefusalError(message, status=HTTPStatus.SERVICE_UNAVAILABLE) from None
        if response.status_code not in accepted:
            message = f"Secret Manager refused to {step} (HTTP {response.status_code})"
            raise StoreRefusalError(message, status=HTTPStatus.BAD_GATEWAY)
        return response
