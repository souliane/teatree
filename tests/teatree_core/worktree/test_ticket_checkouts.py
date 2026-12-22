"""A ticket's checkouts are found by the issue number their directory names, in every root registered checkouts use."""

import ast
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.ticket_checkouts import checkouts_of, named_checkouts, names_issue_number
from tests._git_repo import make_git_repo
from tests.conformance._src_tree import SRC_DIR, parsed_modules


class TestNamedCheckouts(TestCase):
    def setUp(self) -> None:
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.canonical = workspace / "t3-teatree"
        self.canonical.mkdir()
        self.workspace = workspace
        self.ticket = Ticket.objects.create(
            overlay="test", issue_url="https://gitlab.com/example-group/example-translations/-/issues/46"
        )
        self.enterContext(patch("teatree.core.worktree.ticket_checkouts.worktree_root", return_value=self.canonical))

    def test_a_checkout_in_a_root_another_ticket_registered_is_found(self) -> None:
        registered = make_git_repo(self.workspace / "billingapi-wt-25")
        other = Ticket.objects.create(overlay="test", issue_url="https://gitlab.com/x/billingapi/-/issues/25")
        Worktree.objects.create(
            ticket=other, overlay="test", repo_path="billingapi", extra={"worktree_path": str(registered)}
        )
        named = make_git_repo(self.workspace / "example-translations-wt-46")
        make_git_repo(self.canonical / "25-unrelated" / "example-translations")

        assert named_checkouts(self.ticket) == [named]

    def test_a_registered_root_above_the_canonical_one_reads_each_checkout_once_and_names_none_by_it(self) -> None:
        issue_3 = Ticket.objects.create(overlay="test", issue_url="https://github.com/souliane/teatree/issues/3")
        someone_else = make_git_repo(self.canonical / "someone-else")
        registered = make_git_repo(self.workspace / "billingapi-wt-25")
        other = Ticket.objects.create(overlay="test", issue_url="https://gitlab.com/x/billingapi/-/issues/25")
        Worktree.objects.create(
            ticket=other, overlay="test", repo_path="billingapi", extra={"worktree_path": str(registered)}
        )

        assert sorted(checkouts_of(issue_3, "3")) == sorted([(someone_else, False), (registered, False)])

    def test_a_root_no_registered_checkout_lives_in_is_not_scanned(self) -> None:
        make_git_repo(self.workspace / "example-translations-wt-46")

        assert named_checkouts(self.ticket) == []


def test_an_empty_issue_number_names_nothing() -> None:
    assert not names_issue_number("", "example-translations-wt-46")
    assert not names_issue_number("46", "rf-25-repin")
    assert names_issue_number("46", "example-translations-wt-46")


def test_the_issue_number_match_is_defined_in_its_home_only() -> None:
    defined = {
        str(path.relative_to(SRC_DIR))
        for path, tree in parsed_modules(SRC_DIR)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name in {"names_issue_number", "checkouts_under"}
    }

    assert defined == {"core/worktree/ticket_checkouts.py"}
