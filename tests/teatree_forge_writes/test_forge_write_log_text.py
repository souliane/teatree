"""The forge-write log line: short, its subject a link named in words, said by one function for both writers."""

import ast

from teatree.forge_writes.log_text import WriteLine, forge_write_line
from tests._factory_owned import SRC_ROOT, instance_sources

_MR = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/938"
_RUN = "00000001-0000-4000-8000-000000000001"
#: A write-log line as the log channel shows it.
PASTED = f"resolve on example-group/tooling/example-factory as factory-bot (bot_account fp:) · {_MR} · run {_RUN}"


def _line(**fields: str) -> str:
    base = {
        "kind": "resolve",
        "project": "example-group/tooling/example-factory",
        "account": "factory-bot",
        "url": _MR,
        "run_id": _RUN,
    }
    return forge_write_line(WriteLine(**{**base, **fields}))


def test_the_pasted_line_becomes_the_short_one_with_a_clickable_merge_request() -> None:
    assert _line() == f"resolve example-factory as factory-bot · <{_MR}|example-factory!938> · run {_RUN}"
    assert len(_line()) < len(PASTED)
    assert "fp:" not in _line()


def test_an_issue_is_named_with_a_hash() -> None:
    issue = "https://gitlab.com/example-group/example-product/-/issues/12"

    assert f"<{issue}|example-product#12>" in _line(url=issue, project="example-group/example-product")


def test_a_refused_write_keeps_its_reason() -> None:
    assert _line(status="refused", reason="the branch is protected", url="") == (
        f"refused resolve example-factory as factory-bot: the branch is protected · run {_RUN}"
    )


def test_a_write_with_no_account_and_no_link_says_so_in_few_words() -> None:
    assert _line(account="", url="") == f"resolve example-factory · no link · run {_RUN}"


def test_slack_markup_in_a_reason_is_escaped() -> None:
    assert "&lt;b&gt;" in _line(status="refused", reason="<b>")


def test_one_function_builds_the_forge_write_line() -> None:
    builders = sorted(
        path.relative_to(SRC_ROOT).as_posix()
        for path in instance_sources()
        if any(
            isinstance(node, ast.JoinedStr) and "· run " in ast.unparse(node)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
        and path.name not in {"receipts.py", "lanes.py"}
    )

    assert builders == ["forge_writes/log_text.py"]
