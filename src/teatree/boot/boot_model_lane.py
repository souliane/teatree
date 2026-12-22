"""The model lane init resolves credentials against: the provider and harness rows and the mounted account counts.

A role the registry names no model reader of (init among them) mounts no model login, so it counts none.
"""

import os
from dataclasses import dataclass

from teatree.config import UserSettings
from teatree.config.cross_key_consistency import HARNESS_KEY, PROVIDER_KEY, shipped_provider_under
from teatree.core.models import ConfigSetting
from teatree.credential_config import TokenKind
from teatree.deploy_roles import ROLE_SETTING
from teatree.secret_store.secret_manager import mounted_accounts
from teatree.secret_store.secret_registry import MODEL_READERS

NOT_COUNTED = "-"

#: One line per field, the shape the entrypoint reads back.
LANE_LINE = "factory-init: model-lane {field}={value}"
NO_MODEL_LOGIN = "this role mounts no model login"


def role_mounts_model_logins() -> bool:
    """Where no role is set (a workstation) the logins are wherever the person keeps them."""
    role = os.environ.get(ROLE_SETTING, "").strip()
    return not role or role in MODEL_READERS


@dataclass(frozen=True, slots=True)
class ModelLane:
    provider: str
    harness: str
    oauth_held: int | None
    api_key_held: int | None

    @classmethod
    def read(cls, overlay_name: str) -> "ModelLane":
        harness = cls._stored_text(HARNESS_KEY, overlay_name)
        return cls(
            provider=cls._provider(overlay_name, harness),
            harness=harness,
            oauth_held=cls._held(TokenKind.OAUTH),
            api_key_held=cls._held(TokenKind.API_KEY),
        )

    @staticmethod
    def _held(kind: TokenKind) -> int | None:
        accounts = mounted_accounts(kind.value) if role_mounts_model_logins() else None
        return None if accounts is None else len(accounts)

    def lines(self) -> list[str]:
        fields = {
            "provider": self.provider,
            "harness": self.harness,
            "oauth": self._count(self.oauth_held),
            "api_key": self._count(self.api_key_held),
        }
        return [LANE_LINE.format(field=field, value=value) for field, value in fields.items()]

    @classmethod
    def _provider(cls, overlay_name: str, harness: str) -> str:
        """The stored provider text; with no row at all, the shipped default the harness accepts."""
        stored, _scope = ConfigSetting.objects.get_effective_with_scope(PROVIDER_KEY, scope=overlay_name)
        if stored is None:
            shipped = shipped_provider_under(harness, UserSettings().agent_harness_provider)
            return "" if shipped is None else shipped.value
        return cls._text(stored)

    @classmethod
    def _stored_text(cls, key: str, overlay_name: str) -> str:
        stored, _scope = ConfigSetting.objects.get_effective_with_scope(key, scope=overlay_name)
        return cls._text(stored)

    @staticmethod
    def _text(stored: object) -> str:
        return " ".join(stored.split()) if isinstance(stored, str) else ""

    @staticmethod
    def _count(held: int | None) -> str:
        return NOT_COUNTED if held is None else str(held)
