import datetime as dt
import os
import re
import threading
from collections.abc import Mapping
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import requests
from google.auth import compute_engine, impersonated_credentials
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request

from teatree.google_tokens.leases import TokenLease, TokenUnavailableError

if TYPE_CHECKING:
    from google.auth.transport import Response

CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
#: Google's longest impersonated lifetime without the org-policy extension.
LEASE_LIFETIME = dt.timedelta(hours=1)
#: A served lease must outlive a consumer operation.
MIN_SERVED_LIFE = dt.timedelta(minutes=50)
#: The Google projects whose service accounts the factory may impersonate, comma-separated; none named, none.
PROJECTS_SETTING = "FACTORY_GOOGLE_PROJECTS"
_SERVICE_ACCOUNT = re.compile(r"[a-z][a-z0-9-]*@(?P<project>[a-z][a-z0-9-]*)\.iam\.gserviceaccount\.com")


def is_factory_service_account(account: str, env: Mapping[str, str] | None = None) -> bool:
    named = (os.environ if env is None else env).get(PROJECTS_SETTING, "")
    projects = {project.strip() for project in named.split(",") if project.strip()}
    return (found := _SERVICE_ACCOUNT.fullmatch(account)) is not None and found["project"] in projects


class TrustedGoogleRequest:
    def __init__(self) -> None:
        session = requests.Session()
        session.trust_env = False
        self._request = Request(session=session)

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: bytes | str | None = None,
        headers: "Mapping[str, str] | None" = None,
        timeout: float | None = 5,
    ) -> "Response":
        parsed = urlsplit(url)
        allowed = {
            ("http", "169.254.169.254", None),
            ("http", "metadata.google.internal", None),
            ("https", "iamcredentials.googleapis.com", None),
        }
        if (parsed.scheme, parsed.hostname, parsed.port) not in allowed or parsed.username or parsed.password:
            message = "the Google credential request requires a pinned Google endpoint"
            raise TokenUnavailableError(message)
        try:
            response = self._request(
                url=url,
                method=method,
                body=body,
                headers=headers,
                timeout=min(timeout or 5, 5),
                allow_redirects=False,
            )
        except GoogleAuthError:
            message = "the Google credential endpoint is unavailable"
            raise TokenUnavailableError(message) from None
        if response.status == HTTPStatus.TOO_MANY_REQUESTS or response.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            message = f"the Google credential endpoint returned HTTP {response.status}"
            raise TokenUnavailableError(message)
        return response


class ImpersonatedTokenSource:
    def __init__(self, target_account: str) -> None:
        if not is_factory_service_account(target_account):
            message = f"the Google target must be a service account in a project {PROJECTS_SETTING} names"
            raise ValueError(message)
        self._request = TrustedGoogleRequest()
        self._credentials = impersonated_credentials.Credentials(
            source_credentials=compute_engine.Credentials(scopes=[CLOUD_SCOPE], universe_domain="googleapis.com"),
            target_principal=target_account,
            target_scopes=[CLOUD_SCOPE],
            lifetime=int(LEASE_LIFETIME.total_seconds()),
        )
        self._lock = threading.Lock()

    def read(self) -> TokenLease:
        with self._lock:
            try:
                expiry = self._credentials.expiry
                if (
                    not self._credentials.valid
                    or expiry is None
                    or expiry.replace(tzinfo=dt.UTC) <= dt.datetime.now(dt.UTC) + MIN_SERVED_LIFE
                ):
                    self._credentials.refresh(self._request)
            except GoogleAuthError:
                message = "service-account impersonation is unavailable"
                raise TokenUnavailableError(message) from None
            token, expiry = self._credentials.token, self._credentials.expiry
            if not token or expiry is None:
                message = "service-account impersonation returned no usable lease"
                raise TokenUnavailableError(message)
            return TokenLease(token, expiry.replace(tzinfo=dt.UTC))
