from unittest.mock import patch

import pytest

from teatree.core.intake.ticket_branch import build_branch_name
from teatree.core.overlay_loader import get_overlay
from teatree.deployment_mode import MODE_SETTING
from teatree.forge_writer.rules.push_arguments import ref_refusal
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._declared_repos import pin_row, row_of
from tests.test_deployment_mode import deployed


@pytest.mark.parametrize(
    ("number", "title", "branch"),
    [
        ("101", "feat(export): one shared retry module", "factory/101-feat-export-one-shared-retry-module"),
        ("12", "fix: crash on an empty list", "factory/12-fix-crash-on-an-empty-list"),
        ("14", "Add a nightly export", "factory/14-feat-add-a-nightly-export"),
        ("15", "chore(deps)!: bump the pins", "factory/15-chore-deps-bump-the-pins"),
        ("16", "", "factory/16-feat-ticket"),
    ],
)
def test_the_branch_of_a_new_ticket_is_factory_number_type_slug(number: str, title: str, branch: str) -> None:
    assert build_branch_name(["billingapi"], number, title) == branch


def test_a_long_title_gives_a_slug_of_the_usual_length() -> None:
    branch = build_branch_name([], "7", "feat: " + "word " * 30)

    assert len(branch.removeprefix("factory/7-feat-")) <= 40


def test_the_branch_is_one_the_push_rules_accept() -> None:
    branch = build_branch_name([], "101", "feat(export): one shared retry module")

    assert ref_refusal(f"refs/heads/{branch}") == ""


def test_without_the_overlays_answer_core_names_the_branch_as_before() -> None:
    with patch.object(get_overlay(FACTORY_OVERLAY), "branch_name", None, create=True):
        assert build_branch_name([], "101", "feat(export): one shared") == "101-feat-export-one-shared"


@pytest.mark.parametrize(
    ("declared", "accepted", "refused"), [("factory/", "factory/", "dev/"), ("", "dev/", "factory/")]
)
def test_a_personal_instance_s_push_rules_and_new_branches_follow_its_declared_namespace(
    monkeypatch: pytest.MonkeyPatch, declared: str, accepted: str, refused: str
) -> None:
    pin_row(monkeypatch, row_of(branch_prefix=declared) if declared else None)
    with deployed({MODE_SETTING: "personal"}):
        branch = build_branch_name([], "101", "fix: one forge")

        assert branch == f"{accepted}101-fix-one-forge"
        assert ref_refusal(f"refs/heads/{branch}") == ""
        assert ref_refusal(f"refs/heads/{refused}101-fix-one-forge") != ""
