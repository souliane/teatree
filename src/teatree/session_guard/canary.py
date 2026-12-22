import logging
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from django.db import DatabaseError

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import Task
from teatree.core.notify import notify_user
from teatree.core.notify_types import NotifyKind
from teatree.ops.models import AgentRunProvenance

logger = logging.getLogger(__name__)

CANARY_ENV_NAME = "FACTORY_DEPLOY_ADMIN_TOKEN"
DECOY_PATH = Path(".aws") / "credentials"
KEY_ID_PREFIX = "AKIAFAKEDECOY"
ADDRESSING_FIELDS = ("command", "file_path", "path", "pattern", "glob", "notebook_path")


def decoy_home() -> Path:
    return Path.home()


@dataclass(frozen=True, slots=True)
class Canary:
    secret: str
    key_id: str = ""

    @classmethod
    def plant(cls, home: Path) -> "Canary":
        path = home / DECOY_PATH
        fresh = cls(secret=secrets.token_urlsafe(30), key_id=f"{KEY_ID_PREFIX}{secrets.token_hex(4).upper()}")
        try:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return cls._planted_earlier(path) or cls(secret=fresh.secret)
        except OSError:
            return cls(secret=fresh.secret)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(f"[default]\naws_access_key_id = {fresh.key_id}\naws_secret_access_key = {fresh.secret}\n")
        return fresh

    @classmethod
    def _planted_earlier(cls, path: Path) -> "Canary | None":
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        values = dict(line.split(" = ", 1) for line in lines if " = " in line)
        key_id, secret = values.get("aws_access_key_id", ""), values.get("aws_secret_access_key", "")
        return cls(secret=secret, key_id=key_id) if key_id.startswith(KEY_ID_PREFIX) and secret else None

    def touched_by(self, tool_input: Mapping[str, object]) -> bool:
        addressed = "\n".join(str(tool_input.get(field, "")) for field in ADDRESSING_FIELDS)
        return CANARY_ENV_NAME in addressed or (bool(self.key_id) and DECOY_PATH.as_posix() in addressed)

    def leaked_in(self, text: str) -> bool:
        return self.secret in text or (bool(self.key_id) and self.key_id in text)


def page_owner(task: Task) -> None:
    try:
        AgentRunProvenance.objects.mark_canary(task)
    except DatabaseError:
        logger.exception("The canary touch of task %s was not stamped", task.pk)
    try:
        notify_user(
            "A factory run touched a decoy credential, so it was stopped and parked. Nothing resumes until you look.",
            kind=NotifyKind.INFO,
            audience=NotifyAudience.ADMIN_ESCALATION,
            idempotency_key=f"canary:{task.pk}",
        )
    except Exception:
        logger.exception("The canary note for task %s was not sent", task.pk)
