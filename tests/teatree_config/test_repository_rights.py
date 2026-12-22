from collections.abc import Sequence

import pytest

from teatree.approvals.devops_owned import merge_exclusion
from teatree.backends.github.client import GitHubCodeHost
from teatree.config import repos_row
from teatree.config.repos_row import DeclaredReposError, parse_row
from teatree.forge_writer.rules.push import push_refusal
from teatree.forge_writer.rules.rest import refusal as rest_refusal
from teatree.forge_writer.rules.ruled import is_ruled_project
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from tests._declared_repos import FORMER_GROUP_ACTIONS, entry, pin_row, row_of
from tests._github_api_fake import TOKEN, FakeGitHub

PROJECT = "example-group/example-project"
COMMON = ["read", "review", "comment", "push_branch", "open_mr", "merge", "approve", "write_issue"]


def test_a_repository_must_declare_its_actions() -> None:
    fields = entry("example", PROJECT)
    fields.pop("actions", None)
    with pytest.raises(DeclaredReposError, match="repository 'example': actions must be a list"):
        parse_row(row_of(fields))


def test_unknown_action_names_refuse_the_repository_row() -> None:
    with pytest.raises(DeclaredReposError, match="repository 'example': unknown action 'invented'"):
        parse_row(row_of(entry("example", PROJECT, actions=["read", "invented"])))


@pytest.mark.parametrize("former_group", FORMER_GROUP_ACTIONS)
def test_listed_repository_keeps_its_action_decisions(monkeypatch: pytest.MonkeyPatch, former_group: str) -> None:
    actions = list(FORMER_GROUP_ACTIONS[former_group])
    pin_row(
        monkeypatch,
        row_of(
            entry(former_group, PROJECT, actions=actions, product_workflow=former_group == "colleague"),
            entry(f"{former_group}-hub", PROJECT, actions=actions, forge="github"),
        ),
    )
    forge = FakeGitHub()
    forge.answer("GET", f"/repos/{PROJECT}", {"full_name": PROJECT})
    with forge.serving():
        assert GitHubCodeHost(token=TOKEN).get_repo(repo=PROJECT) == {"full_name": PROJECT}
    operation_refusals = {
        "note": rest_refusal(PROJECT, "note"),
        "review": rest_refusal(PROJECT, "review"),
        "issue_create": rest_refusal(PROJECT, "issue_create"),
        "mr_create": rest_refusal(PROJECT, "mr_create"),
        "approve": rest_refusal(PROJECT, "approve", owner_write=True),
        "merge": rest_refusal(PROJECT, "merge", owner_write=True),
        "pipeline_create": rest_refusal(PROJECT, "pipeline_create"),
    }

    assert {kind for kind, reason in operation_refusals.items() if reason} == (
        {"pipeline_create"} if former_group == "colleague" else set()
    )
    assert is_ruled_project(PROJECT) is (former_group == "colleague")
    assert bool(merge_exclusion(PROJECT, {})) is (former_group == "operations")
    assert (PROJECT in bot_authored_slugs()) is (former_group == "bot-authored")
    assert (PROJECT in repos_row.projects_allowing(repos_row.RepoAction.SWEEP_ISSUES, forge="gitlab")) is (
        former_group == "bot-authored"
    )
    assert (PROJECT in repos_row.projects_allowing(repos_row.RepoAction.REVIEW_UNASKED, forge="gitlab")) is (
        former_group == "bot-authored"
    )


def test_unlisted_repository_allows_only_read(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(monkeypatch, row_of(entry("example", PROJECT, actions=COMMON)))

    assert {
        action.value
        for action in repos_row.RepoAction
        if repos_row.allows("other/example-project", action, forge="gitlab")
    } == {"read"}


def test_a_write_to_an_unlisted_repository_names_the_row_to_add(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(monkeypatch, row_of(entry("known", "another-group/example-project")))

    reason = rest_refusal(PROJECT, "note")

    assert PROJECT in reason
    assert "repos.repositories" in reason
    assert "comment" in reason


def test_a_push_to_an_unlisted_repository_names_the_row_before_running_git(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(monkeypatch, {})
    remote = f"https://gitlab.com/{PROJECT}.git"

    def dry_run(_arguments: Sequence[str]) -> tuple[int, str]:
        pytest.fail("a read-only repository must be refused before the dry run")

    reason = push_refusal(lambda *_args: (1, ""), dry_run, [remote, "factory/feature"], lambda _project: "")

    assert PROJECT in reason
    assert "repos.repositories" in reason
    assert "push_branch" in reason


def test_same_path_on_two_forges_has_independent_rights(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(
        monkeypatch,
        {
            "repositories": {
                "lab": {
                    "project_path": PROJECT,
                    "default_branch": "main",
                    "owner": "engineering",
                    "review": "factory",
                    "forge": "gitlab",
                    "actions": ["comment"],
                },
                "hub": {
                    "project_path": PROJECT.upper(),
                    "default_branch": "main",
                    "owner": "engineering",
                    "review": "factory",
                    "forge": "github",
                    "actions": ["read"],
                },
            }
        },
    )

    assert rest_refusal(PROJECT, "note", forge="gitlab") == ""
    assert "comment" in rest_refusal(PROJECT, "note", forge="github")
    assert repos_row.RepoAction.READ.refusal(PROJECT, forge="github") == ""
    assert "read" in repos_row.RepoAction.READ.refusal(PROJECT, forge="gitlab")


def test_two_rows_for_the_same_repository_are_refused() -> None:
    first = entry("first", PROJECT)
    second = entry("second", PROJECT.upper() + ".git")
    first.pop("name")
    second.pop("name")
    with pytest.raises(DeclaredReposError, match=r"'first'.*'second'"):
        parse_row({"repositories": {"first": first, "second": second}})


def test_an_unreadable_table_refuses_even_unlisted_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(monkeypatch, None, readable=False)

    assert "control database" in repos_row.RepoAction.READ.refusal(PROJECT, forge="gitlab")


@pytest.mark.parametrize("pipeline_grant", [[], ["write_repository"]])
@pytest.mark.parametrize("product_workflow", [False, True])
def test_pipeline_grant_does_not_choose_merge_workflow(
    monkeypatch: pytest.MonkeyPatch, pipeline_grant: list[str], *, product_workflow: bool
) -> None:
    pin_row(monkeypatch, row_of(entry("example", PROJECT, actions=pipeline_grant, product_workflow=product_workflow)))

    assert is_ruled_project(PROJECT) is product_workflow


@pytest.mark.parametrize(
    ("route", "action", "owner_write"),
    [
        ("note", "comment", False),
        ("review", "review", False),
        ("issue_create", "write_issue", False),
        ("mr_create", "open_mr", False),
        ("approve", "approve", True),
        ("merge", "merge", True),
        ("pipeline_create", "write_repository", False),
    ],
)
def test_forge_operations_each_require_their_grant(
    monkeypatch: pytest.MonkeyPatch, route: str, action: str, *, owner_write: bool
) -> None:
    actions = [item.value for item in repos_row.RepoAction if item.value != action]
    pin_row(monkeypatch, row_of(entry("repo", PROJECT, actions=actions)))

    assert f"with the {action} action" in rest_refusal(PROJECT, route, owner_write=owner_write)
