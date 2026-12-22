"""The 0015 data migration drops the removed loop's rows and every stored preset's cell and action for it."""

from importlib import import_module

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase

from teatree.core.models import Loop, LoopState, Mode
from teatree.core.models.preset_totality import live_loop_names

_MIGRATION = import_module("teatree.core.migrations.0015_remove_devops_thread_loop")


class TestTheRemovedLoopLeavesNoStoredTrace(TestCase):
    def test_a_stored_preset_naming_it_is_valid_again_and_nothing_else_changes(self) -> None:
        live = dict.fromkeys(live_loop_names() - {"devops_thread"}, False)
        Loop.objects.get_or_create(
            name="devops_thread", defaults={"script": "src/teatree/loops/devops_thread/loop.py", "delay_seconds": 3600}
        )
        LoopState.objects.get_or_create(name="devops_thread")
        afk = Mode.objects.create(
            name="afk-stored",
            entries={**live, "devops_thread": True},
            allowed_actions=["review_request_post", "devops_thread_refresh", "post_evidence"],
        )
        present = Mode.objects.create(name="present-stored", entries=live, allowed_actions=["*"])
        with pytest.raises(ValidationError):
            afk.full_clean()

        _MIGRATION.forwards(apps, connection.schema_editor())

        assert not Loop.objects.filter(name="devops_thread").exists()
        assert not LoopState.objects.filter(name="devops_thread").exists()
        assert live_loop_names() == set(live)
        afk.refresh_from_db()
        present.refresh_from_db()
        assert (afk.entries, afk.allowed_actions) == (live, ["review_request_post", "post_evidence"])
        assert (present.entries, present.allowed_actions) == (live, ["*"])
        afk.full_clean()
