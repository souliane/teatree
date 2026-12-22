"""The owner pool the writer reads: its Secret Manager entry, mounted as a file; nothing is sealed or stored."""

import json
import os
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.forge_writer.owner_pool_source import OwnerPoolSource, owner_pool_store
from teatree.forge_writer.owner_request import Verb
from teatree.forge_writer.secret_fetch import GCP_ENTRY, PERMISSION_DENIED, SecretAnswer, SecretUnreadableError
from teatree.forge_writer.secret_names import DEFAULT_OWNER_POOL_NAME
from teatree.forge_writer.transport import NoWriteTokenError
from teatree.secret_store.factory_secrets import MOUNT_DIR_SETTING
from tests._owner_verb_kit import (
    BILLINGAPI,
    FACTORY,
    OWNER,
    POOL_TOKEN,
    PRODUCT,
    CountingForge,
    pool_secret,
    post_verb,
    request,
    writer_with_owner_pool,
)


def _denied() -> str:
    msg = "gcloud exited 1 (permission_denied)"
    raise SecretUnreadableError(msg, PERMISSION_DENIED)


def _pool_text() -> str:
    return pool_secret(projects=[FACTORY, BILLINGAPI, PRODUCT])


def test_the_secret_manager_entry_answers() -> None:
    assert OwnerPoolSource(secret=_pool_text).read() == SecretAnswer(_pool_text(), GCP_ENTRY)


@pytest.mark.parametrize(
    ("secret", "error_class"),
    [
        (_denied, PERMISSION_DENIED),
        (lambda: "  \n", "empty"),
        (lambda: "{not json", "invalid"),
    ],
)
def test_the_health_names_the_source_asked_and_the_class_of_a_failed_read(secret: object, error_class: str) -> None:
    store = owner_pool_store(OwnerPoolSource(secret=secret))  # type: ignore[arg-type]

    with pytest.raises(NoWriteTokenError):
        store.grant()

    health = store.health()
    assert (health["source"], health["error_class"]) == (GCP_ENTRY, error_class)
    assert error_class in health["problem"]


def test_the_writer_approves_then_merges_as_the_owner_from_its_mounted_pool(tmp_path: Path) -> None:
    (tmp_path / DEFAULT_OWNER_POOL_NAME).write_text(_pool_text(), encoding="utf-8")
    forge = CountingForge()
    with (
        patch.dict(os.environ, {MOUNT_DIR_SETTING: str(tmp_path)}),
        patch("teatree.forge_client.pool.api.get", forge.get),
    ):
        status = StringIO()
        call_command("forge_writer", "owner-pool-status", stdout=status)
        pool = owner_pool_store(OwnerPoolSource.for_venue())
        with writer_with_owner_pool(forge, pool) as (socket, seen):
            approved = post_verb(socket, Verb.APPROVE, request(Verb.APPROVE).as_body())
            merged = post_verb(socket, Verb.MERGE, request(Verb.MERGE).as_body())

    assert status.getvalue().split() == [f"source={GCP_ENTRY}", "class=ok", f"account={OWNER}"]
    assert POOL_TOKEN not in status.getvalue()
    assert (approved.status_code, merged.status_code) == (200, 200), merged.json()
    assert [landed for landed in forge.landed if landed[1] != "notes"] == [("POST", "approve"), ("PUT", "merge")]
    assert {token for _method, _url, token, _body in forge.writes} == {POOL_TOKEN}
    rows = [(row.kind, row.status, json.loads(row.written_as)["account"]) for row in seen.recorded]
    assert rows == [("approve", "landed", OWNER), ("merge", "landed", OWNER)]
