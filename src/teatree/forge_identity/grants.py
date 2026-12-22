import json
import logging
import os
from dataclasses import asdict
from datetime import timedelta
from typing import NoReturn

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError
from django.utils import timezone

from teatree.core.session_identity import session_id_from_env
from teatree.deploy_roles import ROLE_SETTING
from teatree.forge_identity.types import Action, Identity, RefusalError
from teatree.forge_writes import log_line
from teatree.forge_writes.limits import WriteLimits
from teatree.ops.models import ForgeWrite
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.gitlab_project_path import not_a_project

logger = logging.getLogger(__name__)

ASK_AGAIN_AFTER = timedelta(days=1)


def _who() -> str:
    return os.environ.get(RUN_TASK_ENV) or session_id_from_env() or os.environ.get(ROLE_SETTING) or "interactive"


def record(identity: Identity, *, why: str) -> Identity:
    """Serve the grant and record it; a ledger that cannot be written never takes the credential away."""
    detail = {
        "granted_by": "grant route",
        "action": identity.action.value,
        "why": f"{identity.action} on {identity.repo}: {why}",
        "until": identity.expires_on.isoformat() if identity.expires_on else "",
    }
    written = asdict(identity.written_as)
    when = timezone.now()
    try:
        row = ForgeWrite.objects.create(
            method="GRANT",
            kind="capability_grant",
            project_path=identity.repo,
            run_id=_who(),
            status=ForgeWrite.Status.CHOSEN,
            reason=json.dumps(detail, sort_keys=True),
            **written,
        )
        when = row.created_at
    except DatabaseError as exc:
        logger.warning("the capability grant for %s could not be written to the ledger (%s)", identity.repo, exc)
    logger.info(
        json.dumps(
            {
                "event": "capability_grant",
                "who": _who(),
                "repo": identity.repo,
                "identity_kind": written.get("identity_kind", ""),
                "account": written.get("account", ""),
                "when": when.isoformat(),
                "fingerprint": written.get("fingerprint", ""),
                **detail,
            },
            sort_keys=True,
        )
    )
    return identity


def ask_for_access(action: Action, repo: str, missing: str, *, remedy: str) -> NoReturn:
    raise requested(action, repo, missing, remedy=remedy)


def requested(action: Action, repo: str, missing: str, *, remedy: str) -> RefusalError:
    """The refusal naming what is missing, with its request recorded once."""
    refusal = _access_refusal(action, repo, missing, remedy)
    _record_request(refusal)
    return refusal


def _access_refusal(action: Action, repo: str, missing: str, remedy: str) -> RefusalError:
    refusal = RefusalError(action, repo, missing, remedy=remedy)
    return refusal if refusal.names_a_project else RefusalError(action, repo, not_a_project(repo))


def _already_asked(refusal: RefusalError) -> bool:
    asked = ForgeWrite.objects.filter(
        method="REQUEST",
        kind="capability_missing",
        project_path=refusal.repo,
        reason=str(refusal),
        created_at__gte=timezone.now() - ASK_AGAIN_AFTER,
    )
    return asked.exists()


def _record_request(refusal: RefusalError) -> None:
    if not refusal.names_a_project:
        return  # no project, so nobody can grant access: nothing is asked of anyone
    action, repo = refusal.action, refusal.repo
    row: ForgeWrite | None = None
    asked = False
    when = timezone.now()
    try:
        asked = _already_asked(refusal)
        if not asked:
            row = ForgeWrite.objects.create(
                method="REQUEST",
                kind="capability_missing",
                project_path=repo,
                run_id=_who(),
                status=ForgeWrite.Status.REFUSED,
                reason=str(refusal),
            )
            when = row.created_at
    except DatabaseError as exc:
        logger.warning("the access request for %s could not be written to the ledger (%s)", repo, exc)
    logger.warning(
        json.dumps(
            {
                "event": "capability_access_request",
                "who": _who(),
                "repo": repo,
                "action": action.value,
                "when": when.isoformat(),
                "reason": str(refusal),
            },
            sort_keys=True,
        )
    )
    if row is not None:
        try:
            log_line.announce(row, WriteLimits.current())
        except (ImproperlyConfigured, DatabaseError, ValueError, TypeError) as exc:
            logger.warning("access request %s remains in the ledger (%s)", row.pk, type(exc).__name__)
