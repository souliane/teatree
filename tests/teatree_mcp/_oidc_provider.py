"""An OpenID Connect provider in-process: its discovery document and key set over locally generated keys."""

import time
from collections.abc import Mapping

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from teatree.mcp.oidc import DISCOVERY_PATH

ISSUER = "https://id.example.test/realms/factory"
AUDIENCE = "teatree-mcp"
EMAIL = "amy@example.com"
KID = "signing-1"
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Provider:
    def __init__(self) -> None:
        self.document_issuer = ISSUER
        self.down = False
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url.path)
        if self.down:
            return httpx.Response(503)
        if str(request.url) == ISSUER + DISCOVERY_PATH:
            return httpx.Response(200, json={"issuer": self.document_issuer, "jwks_uri": f"{ISSUER}/certs"})
        if str(request.url) == f"{ISSUER}/certs":
            jwk = RSAAlgorithm.to_jwk(SIGNING_KEY.public_key(), as_dict=True)
            return httpx.Response(200, json={"keys": [{**jwk, "kid": KID, "alg": "RS256", "use": "sig"}]})
        return httpx.Response(404)


def token(
    *,
    key: object = SIGNING_KEY,
    algorithm: str = "RS256",
    kid: str = KID,
    expires_in: int = 600,
    drop: tuple[str, ...] = (),
    **claims: object,
) -> str:
    now = int(time.time())
    payload = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now - 5,
        "exp": now + expires_in,
        "email": EMAIL,
        "email_verified": True,
        **claims,
    }
    for name in drop:
        payload.pop(name)
    return jwt.encode(payload, key, algorithm=algorithm, headers={"kid": kid})


def bearer(value: str) -> Mapping[str, str]:
    return {"authorization": f"Bearer {value}"}
