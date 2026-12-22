"""The image-baked ``deploy/claude-settings.template.json`` is valid JSON carrying the minimum headless knobs."""

import json
from pathlib import Path

from teatree.cli.recommended_authorizations import RECOMMENDED_AUTHORIZATIONS
from teatree.deploy_layout import HEADLESS_SETTINGS_TEMPLATE

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestHeadlessClaudeSettings:
    def _settings(self) -> dict:
        return json.loads((REPO_ROOT / HEADLESS_SETTINGS_TEMPLATE).read_text(encoding="utf-8"))

    def test_is_valid_json(self) -> None:
        assert isinstance(self._settings(), dict)

    def test_carries_the_minimum_headless_knobs(self) -> None:
        data = self._settings()
        assert isinstance(data.get("model"), str)
        assert data["model"]
        assert data["permissions"]["defaultMode"]
        assert isinstance(data["permissions"]["allow"], list)
        assert isinstance(data["autoMode"]["allow"], list)
        assert data["autoMode"]["allow"]
        assert isinstance(data["autoCompactEnabled"], bool)
        # Concurrency is an env value — Claude Code reads env as strings.
        assert isinstance(data["env"]["CLAUDE_CODE_MAX_TOOL_USE_CONCURRENCY"], str)

    def test_env_concurrency_is_a_positive_int(self) -> None:
        data = self._settings()
        assert int(data["env"]["CLAUDE_CODE_MAX_TOOL_USE_CONCURRENCY"]) > 0

    def test_commit_and_pr_attribution_are_disabled(self) -> None:
        assert self._settings()["attribution"] == {"commit": "", "pr": ""}

    def test_automode_carries_every_recommended_authorization(self) -> None:
        # The template's autoMode.allow is the one source of the recommended set.
        allow = self._settings()["autoMode"]["allow"]
        for rec in RECOMMENDED_AUTHORIZATIONS:
            assert rec.sentence in allow, f"template autoMode.allow is missing the {rec.key!r} recommendation"
