"""The collapsed-diff draft refusal must point at a command that really publishes the finding live.

``post_draft_note_impl`` refuses when GitLab returns a null ``line_code`` —
the draft_notes API cannot anchor on a collapsed diff. Without an overlay's
``review.live_comments`` hook, ``post-comment`` defaults to the draft path, so
the retry the refusal suggests must carry ``--live``: bare, it lands back on
the same draft refusal. The guidance also names the authorization a
colleague's merge request needs first.
"""

import re
import shlex
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from typer.testing import CliRunner

from teatree.cli import app
from teatree.cli.review.post_impl import post_draft_note_impl
from teatree.cli.review.service import ReviewService
from tests._send_gate import allow_forge_repos
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture

_REPO = "acme/alpha"
_MR = 7
_FILE = "src/big_module.py"
_LINE = 4200
_NOTE = "nit"
_POSITION = {"base_sha": "a", "head_sha": "b", "start_sha": "c", "new_path": _FILE, "new_line": _LINE}


def _collapsed_diff_refusal() -> str:
    """Drive ``post_draft_note_impl`` into the null-``line_code`` branch and return its message."""
    service = MagicMock()
    service._resolve_base_url = lambda: "https://gitlab.example/api/v4"
    api = MagicMock()
    api.post_json.return_value = {"id": 51, "line_code": None}
    service._get_api.return_value = api

    with patch("teatree.cli.review.post_impl.resolve_inline_position", return_value=(_POSITION, None)):
        msg, code = post_draft_note_impl(service, _REPO, _MR, _NOTE, file=_FILE, line=_LINE)

    assert code == 1, f"a null line_code must refuse the draft, got rc={code!r}, msg={msg!r}"
    return msg


def _suggested_commands(msg: str) -> list[str]:
    return [command.strip("`") for command in re.findall(r"`t3 review post-comment[^`]*`", msg)]


class TestCollapsedDiffGuidance:
    def test_escape_is_a_live_post_comment_on_the_same_file_and_line(self) -> None:
        msg = _collapsed_diff_refusal()
        suggested = _suggested_commands(msg)

        assert suggested, f"the refusal must suggest a concrete post-comment escape, got: {msg!r}"
        assert all(f"--file {_FILE} --line {_LINE}" in command for command in suggested), suggested
        assert "t3 review authorize" in msg, f"a colleague's merge request needs an authorization first: {msg!r}"

    def test_the_suggested_command_carries_live_because_a_bare_post_comment_defaults_to_a_draft(self) -> None:
        suggested = _suggested_commands(_collapsed_diff_refusal())

        assert suggested
        assert all(shlex.split(command)[-1] == "--live" for command in suggested), suggested

    def test_does_not_send_the_caller_back_to_a_draft(self) -> None:
        msg = _collapsed_diff_refusal().lower()

        assert "draft path" not in msg, f"a refused draft is not the place to leave the finding: {msg!r}"


class _CollapsedDiffForge:
    """A GitLab whose draft_notes API cannot anchor a draft but whose discussions API publishes one."""

    def __init__(self) -> None:
        self.posted: list[str] = []

    def post_json(self, endpoint: str, payload: object) -> dict[str, Any]:
        del payload
        self.posted.append(endpoint.rsplit("/", 1)[-1])
        if endpoint.endswith("/draft_notes"):
            return {"id": 51, "line_code": None}
        return {"id": "disc-1", "notes": [{"id": 2, "position": {"new_path": _FILE}, "web_url": "https://x/2"}]}

    def get_json(self, endpoint: str) -> object:
        del endpoint
        return {}

    def delete(self, endpoint: str) -> int:
        del endpoint
        return 204

    def current_username(self) -> str:
        return "reviewer"


@pytest.mark.usefixtures("two_overlays", "forge_reads_stubbed")
class TestTheSuggestedRetryWithNoLiveCommentsHook(TestCase):
    def test_publishes_the_finding_instead_of_repeating_the_refusal(self) -> None:
        refusal = _collapsed_diff_refusal()
        (command,) = _suggested_commands(refusal)
        retry = [_NOTE if word == "..." else word for word in shlex.split(command)[1:]]
        forge = _CollapsedDiffForge()
        self.enterContext(patch.object(ReviewService, "_get_api", lambda _service: forge))
        self.enterContext(patch("teatree.cli.review.post_impl.resolve_inline_position", lambda *_a: (_POSITION, None)))
        seed_permitting_posture()
        allow_forge_repos(_REPO)

        result = CliRunner().invoke(app, retry)

        assert result.exit_code == 0, f"retrying `{command}` printed: {result.output}"
        assert "GitLab refused to anchor" not in result.output
        assert forge.posted == ["discussions"], f"the retry must publish live, not touch drafts: {forge.posted}"
