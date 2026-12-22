"""The worker proves itself to a slot's runner with an Ed25519 key: the private half stays out of every slot."""

import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

DOMAIN = b"factory-agent-sandbox/1\0"
PRIVATE_KEY_SETTING = "FACTORY_AGENT_TRUST_PRIVATE_KEY"
PUBLIC_KEY_SETTING = "FACTORY_AGENT_TRUST_PUBLIC_KEY"
DEFAULT_PRIVATE_KEY = "/home/factory/.local/share/teatree/factory-agent/trust.key"
DEFAULT_PUBLIC_KEY = "/run/factory-agent-trust/worker.pub"
_RAW = {"encoding": serialization.Encoding.Raw}


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


@dataclass(frozen=True, slots=True)
class TrustKeys:
    private: Path
    public: Path

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "TrustKeys":
        return cls(
            private=Path(env.get(PRIVATE_KEY_SETTING, DEFAULT_PRIVATE_KEY)),
            public=Path(env.get(PUBLIC_KEY_SETTING, DEFAULT_PUBLIC_KEY)),
        )

    def ensure(self) -> None:
        if not self.private.exists():
            key = Ed25519PrivateKey.generate()
            _write_private(
                self.private,
                key.private_bytes(
                    **_RAW, format=serialization.PrivateFormat.Raw, encryption_algorithm=serialization.NoEncryption()
                ),
            )
        key = Ed25519PrivateKey.from_private_bytes(self.private.read_bytes())
        self.public.parent.mkdir(parents=True, exist_ok=True)
        self.public.write_bytes(key.public_key().public_bytes(**_RAW, format=serialization.PublicFormat.Raw))
        self.public.chmod(0o644)


def sign(private_key: Path, challenge: bytes) -> bytes:
    return Ed25519PrivateKey.from_private_bytes(private_key.read_bytes()).sign(DOMAIN + challenge)


def verify(public_key: Path, challenge: bytes, signature: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(public_key.read_bytes()).verify(signature, DOMAIN + challenge)
    except (InvalidSignature, OSError, ValueError):
        return False
    return True


def main(argv: Sequence[str] | None = None) -> int:
    keys = TrustKeys.from_env(os.environ)
    if "--check" in (sys.argv[1:] if argv is None else argv):
        return 0 if keys.private.is_file() else 1
    keys.ensure()
    return 0


if __name__ == "__main__":
    sys.exit(main())
