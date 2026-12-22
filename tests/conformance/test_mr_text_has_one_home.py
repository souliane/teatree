"""A merge request's title and description are composed in one home, from the branch's whole change.

Every step that finishes a description runs in ``teatree/core/review/mr_text.py`` only, the close keyword a text takes
is decided there, every module that opens a merge request takes its text from a composer entry and none reads one
commit for it but ``ensure-remote-pr``, which has no checkout to read and takes the home's finish for a given text. An
open merge request's title and description are published by the home's writer alone, past the overlay's check.
"""

import ast

import pytest

from tests.conformance._src_tree import calls, every_src_module, walk_nodes

HOME = "teatree/core/review/mr_text.py"
NO_CHECKOUT = "teatree/core/management/commands/_ensure_pr_remote.py"
FINISH_STEPS = (
    "ensure_standard_body",
    "append_recorded_visual_qa",
    "finalize_description",
    "apply_publish_gate",
    "append_gate_notice",
)
ONE_COMMIT_READS = ("last_commit_message", "first_commit_message")
COMPOSER_ENTRIES = ("ship_text", "hook_text", "salvage_text", "new_merge_request")
BODY_WRITER = "teatree/core/publishing/host.py"
TEXT_WRITER = "teatree/core/review/mr_text_publish.py"
_PR_TEXT_KINDS = frozenset({"PR_TITLE", "PR_BODY"})


def _reads_the_tip_commit(tree: ast.Module) -> bool:
    for node in walk_nodes(tree):
        if isinstance(node, ast.List | ast.Tuple):
            words = [element.value if isinstance(element, ast.Constant) else None for element in node.elts]
            if any(words[index : index + 2] == ["log", "-1"] for index in range(len(words))):
                return True
    return False


def _finishes(tree: ast.Module, step: str) -> bool:
    """A call of *step* outside a definition of the same name: an overlay's override delegating is not a finish."""
    if not calls(tree, step):
        return False
    delegating = {
        id(node)
        for definition in walk_nodes(tree)
        if isinstance(definition, ast.FunctionDef) and definition.name == step
        for node in ast.walk(definition)
    }
    return any(
        id(node) not in delegating and calls(ast.Module(body=[ast.Expr(node)], type_ignores=[]), step)
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call)
    )


def _openers() -> dict[str, ast.Module]:
    return {path: tree for path, tree in every_src_module() if calls(tree, "PullRequestSpec")}


@pytest.mark.parametrize("step", FINISH_STEPS)
def test_a_finishing_step_runs_in_the_home_only(step: str) -> None:
    finishing = {path for path, tree in every_src_module() if _finishes(tree, step)}

    assert finishing == {HOME}


def test_no_module_that_opens_a_merge_request_reads_one_commit_for_its_text() -> None:
    openers = _openers()
    readers = {
        path
        for path, tree in openers.items()
        if any(calls(tree, read) for read in ONE_COMMIT_READS) or _reads_the_tip_commit(tree)
    }

    assert {"teatree/core/runners/ship.py", "teatree/core/management/commands/_ensure_pr.py"} <= set(openers)
    assert readers == set()


def test_the_close_keyword_of_a_text_is_decided_in_the_home_only() -> None:
    assert {path for path, tree in every_src_module() if calls(tree, "should_close_ticket")} == {HOME}


def test_every_module_that_opens_a_merge_request_takes_its_text_from_the_composer() -> None:
    composed = {path for path, tree in _openers().items() if any(calls(tree, entry) for entry in COMPOSER_ENTRIES)}

    assert set(_openers()) - composed == {NO_CHECKOUT}


def test_only_the_publish_host_writes_an_open_merge_requests_description() -> None:
    assert {path for path, tree in every_src_module() if calls(tree, "update_pr_body")} == {BODY_WRITER}


def _publishes_pr_text(tree: ast.Module) -> bool:
    for node in walk_nodes(tree):
        if not (
            isinstance(node, ast.Call) and calls(ast.Module(body=[ast.Expr(node)], type_ignores=[]), "PublishRequest")
        ):
            continue
        kinds = [*node.args[:1], *(keyword.value for keyword in node.keywords if keyword.arg == "kind")]
        if any(isinstance(kind, ast.Attribute) and kind.attr in _PR_TEXT_KINDS for kind in kinds):
            return True
    return False


def test_only_the_writer_publishes_a_merge_requests_title_or_description() -> None:
    assert {path for path, tree in every_src_module() if _publishes_pr_text(tree)} == {TEXT_WRITER}


def test_the_rule_sees_a_planted_title_or_description_publish() -> None:
    planted = ast.parse("def go(url, text):\n    return PublishRequest(PublishKind.PR_BODY, url, text)\n")
    comment = ast.parse(
        "def go(url, text):\n    return PublishRequest(kind=PublishKind.COMMENT, target=url, text=text)\n"
    )

    assert _publishes_pr_text(planted)
    assert not _publishes_pr_text(comment)


@pytest.mark.parametrize(
    "planted",
    [
        "def go(git, repo):\n    return git.last_commit_message(repo=repo)\n",
        "ARGS = ['log', '-1', '--format=%s']\n",
    ],
)
def test_the_rule_sees_a_planted_one_commit_read(planted: str) -> None:
    tree = ast.parse(planted)

    assert any(calls(tree, read) for read in ONE_COMMIT_READS) or _reads_the_tip_commit(tree)


def test_the_rule_sees_a_planted_second_finish_and_not_an_override_delegating() -> None:
    planted = ast.parse("def go(text, repo):\n    return append_gate_notice(text, repo)\n")
    override = ast.parse("def finalize_description(self, text):\n    return finalize_description(text)\n")

    assert _finishes(planted, "append_gate_notice")
    assert not _finishes(override, "finalize_description")
