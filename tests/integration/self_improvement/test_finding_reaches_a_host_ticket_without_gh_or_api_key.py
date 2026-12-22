"""A retro lesson reaches a factory host ticket with no ``gh`` call and no model API key on the box."""

import json
import os
import tempfile
from io import StringIO
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase

from teatree.config import UserSettings
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models import ConfigSetting, ConsolidatedMemory, Ticket
from tests.teatree_loops.dream._own_umbrella import claims_self, ours

UMBRELLA = "https://gitlab.com/o/factory/-/work_items/249"
HOST = "https://gitlab.com/o/factory/-/work_items/56"
_KEY_VARIABLES = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "GH_TOKEN", "GITHUB_TOKEN")


def _gitlab_issue_api() -> CodeHostBackend:
    body = {"text": "## Host\n"}

    def _update(**kwargs: object) -> dict[str, int]:
        body["text"] = str(kwargs["body"])
        return {"iid": 56}

    forge = claims_self(MagicMock(spec=CodeHostBackend))
    forge.get_issue.side_effect = lambda *_a, **_k: ours({"description": body["text"]})
    forge.update_issue.side_effect = _update
    forge.repo_for_issue_url.return_value = "o/factory"
    return forge


class TestAFindingReachesAHostTicketWithoutGhOrAnApiKey(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["gitlab:o/factory"])
        Ticket.objects.create(issue_url=UMBRELLA)
        self.host = Ticket.objects.create(issue_url=HOST, state=Ticket.State.PLAN_RECORDED)
        self.enterContext(patch.dict("os.environ"))
        for name in _KEY_VARIABLES:
            os.environ.pop(name, None)
        self.gh_calls = self._shadow_gh()
        self.enterContext(
            patch(
                "teatree.core.models.dream_gap_ledger.get_effective_settings",
                return_value=UserSettings(dream_umbrella_url=UMBRELLA),
            )
        )
        self.enterContext(
            patch("teatree.core.management.commands._close_commands.code_host_for", return_value=_gitlab_issue_api())
        )

    def _shadow_gh(self) -> Path:
        shadow = Path(self.enterContext(tempfile.TemporaryDirectory()))
        calls = shadow / "gh-calls"
        gh = shadow / "gh"
        gh.write_text(f'#!/bin/sh\necho "$@" >> {calls}\nexit 97\n', encoding="utf-8")
        gh.chmod(0o755)
        self.enterContext(patch.dict("os.environ", {"PATH": f"{shadow}{os.pathsep}{os.environ.get('PATH', '')}"}))
        return calls

    def test_the_finding_is_recorded_queued_and_folded_into_the_host(self) -> None:
        finding = json.loads(
            call_command(
                "retro",
                "finding",
                rule="Run the tree-wide health gate before any push.",
                citation="pushed without running the gate, CI went red",
                destination="skills/ship/SKILL.md",
                stdout=StringIO(),
            )
        )
        gap_key = cast("str", finding["cluster_key"])
        assert finding["queued"] is True
        assert ConsolidatedMemory.objects.get(cluster_key=gap_key).verified_citation

        call_command("ticket", "attach-gaps", str(self.host.pk), "--manifest", json.dumps([gap_key]), stdout=StringIO())

        self.host.refresh_from_db()
        assert [entry["gap_key"] for entry in self.host.extra["dream_gap_batch"]] == [gap_key]
        assert Ticket.objects.get(issue_url=UMBRELLA).extra.get("dream_gap_pending", []) == []
        assert not self.gh_calls.exists()
