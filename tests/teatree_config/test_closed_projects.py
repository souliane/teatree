"""A repository the row marks closed takes no write from the factory, bar the issues it lists as still open."""

import ast
from pathlib import Path

import pytest

from teatree.config import closed_projects, repos_row
from teatree.config.closed_projects import (
    ProjectWriteRefusedError,
    declarations_refusal,
    project_is_closed,
    refuse_write,
    refuses_write,
)
from teatree.config.control_database import URL_SETTING
from teatree.config.repos_row import REPOS_SETTING, read_row
from teatree.deploy_roles import ROLE_SETTING
from tests._control_db_faults import UNREACHABLE_CONTROL_DB_URL
from tests._control_store import ControlStore
from tests._declared_repos import entry, pin_row, row_of

CLOSED = "example-group/tooling/example-factory"
OPEN = "example-group/example-client"


@pytest.fixture
def _closed_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(
        monkeypatch,
        row_of(entry("example-factory", CLOSED, closed=True, closed_exempt_issues=[7]), entry("c", OPEN)),
    )


@pytest.mark.usefixtures("_closed_factory")
class TestAClosedProject:
    def test_a_write_there_is_refused_in_any_spelling(self) -> None:
        assert refuses_write(CLOSED)
        assert refuses_write(CLOSED.upper())
        with pytest.raises(ProjectWriteRefusedError, match="no writes in"):
            refuse_write(CLOSED, issue=8)

    def test_its_exempt_issue_stays_open_to_the_factory(self) -> None:
        assert not refuses_write(CLOSED, issue=7)

    def test_another_project_is_untouched(self) -> None:
        assert not refuses_write(OPEN)

    def test_a_forge_send_about_the_exempt_issue_passes_and_any_other_is_closed(self) -> None:
        assert not project_is_closed("gitlab", f"gitlab:{CLOSED}", f"https://gitlab.com/{CLOSED}/-/issues/7")
        assert project_is_closed("gitlab", f"gitlab:{CLOSED}", f"https://gitlab.com/{CLOSED}/-/merge_requests/7")
        assert not project_is_closed("slack", f"gitlab:{CLOSED}", "anything")


def test_every_project_is_closed_while_the_row_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(monkeypatch, None, readable=False)

    assert refuses_write(OPEN)


def test_unknown_forge_destinations_require_a_known_project_with_any_list_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pin_row(monkeypatch, row_of(entry("repo", CLOSED, closed=True)))
    assert refuses_write("")
    pin_row(monkeypatch, None)
    assert refuses_write("")


def test_github_sends_recognise_only_issue_urls_in_their_own_project(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "example/repo"
    pin_row(monkeypatch, row_of(entry("repo", repo, closed=True, closed_exempt_issues=[7])))
    assert not project_is_closed("github", repo, f"https://github.com/{repo}/issues/7#note")
    assert project_is_closed("github", repo, f"https://github.com/{repo}/pull/7")
    assert project_is_closed("github", repo, "https://github.com/elsewhere/repo/issues/7")


@pytest.mark.parametrize("closed", [False, True])
def test_the_github_community_repository_has_its_own_policy_key(
    monkeypatch: pytest.MonkeyPatch, *, closed: bool
) -> None:
    project = "example/.github"
    pin_row(monkeypatch, row_of(entry("community", project, closed=True)) if closed else None)
    assert declarations_refusal() == ""
    assert refuses_write(project.upper()) is closed
    if closed:
        assert not refuses_write("example/other")


def test_roleless_writes_read_the_configured_store_again_after_an_open_read(
    control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ROLE_SETTING, raising=False)
    monkeypatch.setattr(repos_row._STATE, "cached", None)
    monkeypatch.setattr(repos_row._STATE, "pinned", None)
    control_store.set_setting(REPOS_SETTING, {})
    assert read_row() == repos_row.RowRead({}, readable=True)
    assert not refuses_write(OPEN)
    control_store.set_setting(REPOS_SETTING, row_of(entry("repo", OPEN, closed=True)))
    assert refuses_write(OPEN)


def test_roleless_writes_refuse_a_failed_live_read_even_with_a_warm_cache(
    control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ROLE_SETTING, raising=False)
    monkeypatch.setattr(repos_row._STATE, "cached", None)
    monkeypatch.setattr(repos_row._STATE, "pinned", None)
    control_store.set_setting(REPOS_SETTING, {})
    assert read_row() == repos_row.RowRead({}, readable=True)
    assert not refuses_write(OPEN)
    monkeypatch.setenv(URL_SETTING, UNREACHABLE_CONTROL_DB_URL)
    assert refuses_write(OPEN)


@pytest.mark.parametrize(
    ("module", "entry_point", "required"),
    [
        ("backends/gitlab/client", "GitLabCodeHost.create_pr", "create_gitlab_pr"),
        ("backends/gitlab/pr_create", "create_pr", "refuse_write"),
        ("backends/gitlab/pr_create", "create_pr", "read_project_path"),
        ("core/push/fast_push", "GlabForge.create_pr", "refuse_write"),
        ("core/push/fast_push", "_GlabIdentity.project_path", "read_project_path"),
        ("backends/github/api", "api_write", "classify"),
        ("backends/github/api", "api_write", "refuse_write"),
        ("backends/github/api", "_rest_project", "github_repository_name"),
        ("backends/github/pr_create", "create_pr", "api_write"),
        ("forge_writes/project_path", "_live_path", "read_project_path"),
        ("forge_writer/transport", "PinnedSender.project_path", "read_project_path"),
        ("forge_writer/github_app_tokens", "AppPullRequestTokens._minted", "github_repository_name"),
        ("forge_writer/views", "_written", "_check_project"),
        ("forge_writer/views", "_uploaded", "_check_project"),
        ("forge_writer/views", "_owner_verb", "_check_project"),
        ("forge_writer/views", "_check_project", "refuse_write"),
        ("backends/sentry", "SentryClient.resolve_issue", "refuse_write"),
    ],
)
def test_write_entry_points_use_the_shared_destination_check(module: str, entry_point: str, required: str) -> None:
    root = Path(closed_projects.__file__).resolve().parents[1]
    tree = ast.parse((root / f"{module}.py").read_text(encoding="utf-8"))
    scope: ast.Module | ast.ClassDef | ast.FunctionDef = tree
    for name in entry_point.split("."):
        scope = next(
            child for child in scope.body if isinstance(child, ast.ClassDef | ast.FunctionDef) and child.name == name
        )
    assert any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == required
        for node in ast.walk(scope)
    )
    homes = {
        "refuse_write": closed_projects.__name__,
        "classify": "teatree.utils.forge_write_request",
        "api_write": "teatree.backends.github.api",
        "create_gitlab_pr": "teatree.backends.gitlab.pr_create",
        "read_project_path": "teatree.utils.gitlab_project_path",
        "github_repository_name": "teatree.utils.forge_repository",
    }
    if required in homes:
        assert any(
            isinstance(node, ast.ImportFrom)
            and node.module == homes[required]
            and any((alias.asname or alias.name) == required for alias in node.names)
            for node in tree.body
        )


def test_github_thread_lookup_consumes_the_routed_mutations_bound_argument() -> None:
    root = Path(closed_projects.__file__).resolve().parents[1]
    api = ast.parse((root / "backends/github/api.py").read_text(encoding="utf-8"))
    policy = ast.parse((root / "forge_writes/policy.py").read_text(encoding="utf-8"))
    for tree in (api, policy):
        assert any(
            isinstance(node, ast.ImportFrom)
            and node.module == "teatree.utils.forge_write_request"
            and [alias.name for alias in node.names].count("classify_mutation") == 1
            for node in tree.body
        )
    writer = next(node for node in api.body if isinstance(node, ast.FunctionDef) and node.name == "api_write")
    assigned = {
        (ast.unparse(node.targets[0]), ast.unparse(node.value))
        for node in ast.walk(writer)
        if isinstance(node, ast.Assign) and len(node.targets) == 1
    }
    assert ("thread", "classify_mutation(request.forge, payload).argument") in assigned
    assert [
        ast.unparse(node.value)
        for node in ast.walk(writer)
        if isinstance(node, ast.NamedExpr) and node.target.id == "project"
    ] == ["canonical_github_repository(ReviewThread.repository(thread, token=token))"]
    refusers = [
        node for node in ast.walk(writer) if isinstance(node, ast.Call) and ast.unparse(node.func) == "refuse_write"
    ]
    assert [ast.unparse(call.args[0]) for call in refusers] == ["project"]
    assert not {"single_mutation", "single_mutation_root", "tokens", "resolveReviewThread"} & {
        node.id if isinstance(node, ast.Name) else node.value
        for node in ast.walk(api)
        if isinstance(node, ast.Name) or (isinstance(node, ast.Constant) and isinstance(node.value, str))
    }
    mutation_policy = next(
        node for node in policy.body if isinstance(node, ast.FunctionDef) and node.name == "_mutation_refusal"
    )
    assert [ast.unparse(node) for node in ast.walk(mutation_policy) if isinstance(node, ast.Call)] == [
        "classify_mutation(forge, payload)"
    ]
