"""A Slack `:name:` emoji code passes the plain-words check, and only the check's own home allows it."""

import ast
import re
from pathlib import Path

import pytest

from teatree.core.modelkit.question_card import internal_shorthand
from teatree.core.modelkit.slack_emoji import SLACK_EMOJI_NAMES
from teatree.core.notify import NotifyKind
from teatree.core.notify_payload import format_notification
from teatree.core.publishing.reaction_claims import REACTION_MEANINGS, SLACK_ALIASES, ReactionMeaning
from tests.conformance._src_tree import SRC_DIR, python_files

HOME = "core/modelkit/slack_emoji.py"
#: Patterns of the same shape for another purpose: a reaction name, a gate-escape token.
OTHER_PURPOSES = {"backends/slack/react_errors.py", "hooks/gate_escape.py"}
_EMOJI_CODE_PATTERN = re.compile(r":\(?\[a-z0-9[^\]]*\](?:\[[^\]]*\])?[*+]\)?:")


def _allowances(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for path in python_files(root)
        if any(
            isinstance(node, ast.Constant) and isinstance(node.value, str) and _EMOJI_CODE_PATTERN.search(node.value)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }


@pytest.mark.parametrize("kind", [NotifyKind.INFO, NotifyKind.ANSWER])
def test_an_info_or_answer_notice_passes_the_plain_words_check(kind: NotifyKind) -> None:
    assert internal_shorthand(format_notification("The review is held.", kind)) == []


def test_the_dogfood_and_outbound_audit_markers_pass_and_an_identifier_still_fails() -> None:
    assert internal_shorthand(":rotating_light: The dogfood run stopped.") == []
    assert internal_shorthand("set :review_unrequested_repos: off") != []
    assert internal_shorthand("The run named some_identifier stopped.") == ["some_identifier"]


def test_only_the_home_allows_an_emoji_code() -> None:
    assert _allowances(SRC_DIR) == {HOME, *OTHER_PURPOSES}


def test_a_second_allowance_is_seen(tmp_path: Path) -> None:
    (tmp_path / "other.py").write_text('import re\nCODE = re.compile(r":[a-z0-9_]+:")\n')

    assert _allowances(tmp_path) == {"other.py"}


def test_the_plain_words_list_names_no_approval_reaction() -> None:
    approvals = {
        name
        for name, readings in REACTION_MEANINGS.items()
        if ReactionMeaning.APPROVED in {readings.on_merge_request, readings.on_received_message, readings.elsewhere}
    }

    assert SLACK_EMOJI_NAMES.isdisjoint(approvals | set(SLACK_ALIASES))
