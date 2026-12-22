"""A forge verb's repository argument: a local directory is its GitLab project, never a project path."""

import ast
import subprocess
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.merge_rpc import _mr_endpoint
from teatree.backends.gitlab.pr_reads import ProjectResolution
from teatree.forge_identity import Action, Kind, Refusal, TokenHandle, grants, resolve
from teatree.forge_identity.ladder import BotCapability
from teatree.forge_identity.lanes import git_login
from teatree.forge_writes.glab import _endpoint
from teatree.ops.models import ForgeWrite
from teatree.utils.gitlab_project_path import canonical_project_path
from teatree.utils.repo_argument import EXAMPLE_PROJECT, NotAProjectError, project_of_repo_argument
from tests._factory_label_forge_kit import BILLINGAPI, FACTORY
from tests._followup_forge_kit import SCENE_REPO_SPECS

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
TOKEN = "CANARY-not-a-real-token-2222"


def _checkout(root: Path, name: str, *remotes: tuple[str, str]) -> Path:
    path = root / name
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    for remote, url in remotes:
        subprocess.run(["git", "-C", str(path), "remote", "add", remote, url], check=True)
    return path


@pytest.mark.parametrize(
    "url",
    [
        "git@gitlab.com:Example-Group/Tooling/Billingapi.git",
        "https://gitlab.com/example-group/tooling/billingapi.git",
        "ssh://git@gitlab.com/example-group/tooling/billingapi.git",
    ],
)
def test_a_worktree_path_is_the_project_of_its_origin_remote(tmp_path: Path, url: str) -> None:
    worktree = _checkout(tmp_path, "Checkout-One", ("origin", url))

    assert canonical_project_path(project_of_repo_argument(str(worktree))) == "example-group/tooling/billingapi"


def test_a_path_whose_leading_slash_was_stripped_resolves_the_same(tmp_path: Path) -> None:
    worktree = _checkout(tmp_path, "checkout-a", ("origin", "git@gitlab.com:example-group/billingapi.git"))

    assert project_of_repo_argument(str(worktree).lstrip("/")) == "example-group/billingapi"


def test_the_first_gitlab_remote_wins_over_a_non_gitlab_origin(tmp_path: Path) -> None:
    worktree = _checkout(
        tmp_path,
        "mixed",
        ("origin", "git@github.com:souliane/teatree.git"),
        ("gitlab", "https://gitlab.com/example-group/example-product.git"),
    )

    assert project_of_repo_argument(str(worktree)) == "example-group/example-product"


def test_a_directory_without_a_gitlab_remote_is_refused_in_plain_words(tmp_path: Path) -> None:
    bare = _checkout(tmp_path, "no-remote")

    with pytest.raises(NotAProjectError) as caught:
        project_of_repo_argument(str(bare))

    assert (
        str(caught.value)
        == f"{bare} is a local directory with no GitLab remote: name the project, for example {EXAMPLE_PROJECT}"
    )


def test_a_project_path_is_returned_untouched() -> None:
    assert project_of_repo_argument("example-group/example-product") == "example-group/example-product"


@pytest.mark.parametrize(
    "path",
    ["home/nobody-0000/workspace/t3-workspaces/checkout-a", "/home/nobody-0000/workspace/t3-workspaces/checkout-b"],
)
def test_a_local_path_that_is_not_here_is_refused_as_no_project(path: str) -> None:
    assert canonical_project_path(path) == ""
    with pytest.raises(Refusal) as caught:
        resolve(path, Action.READ)
    assert str(caught.value) == (
        f"capability_missing: read: {path} is not a GitLab project path: name the project as namespace/project"
    )


def test_the_credential_helper_refuses_a_local_path_that_is_not_here(capsys: pytest.CaptureFixture[str]) -> None:
    asked = Mock()
    with patch("teatree.forge_identity.lanes.resolve", asked):
        git_login("home/nobody-0000/workspace/t3-workspaces/checkout-c", "get")
    asked.assert_not_called()
    assert "is not a GitLab project path" in capsys.readouterr().err


@pytest.mark.parametrize("group", ["users", "private", "volumes"])
def test_a_group_with_a_common_directory_name_is_still_a_project(group: str) -> None:
    assert canonical_project_path(f"{group}/acme/platform") == f"{group}/acme/platform"


def test_every_known_project_path_is_still_a_project() -> None:
    known = {*(spec.project_path for spec in SCENE_REPO_SPECS), FACTORY, BILLINGAPI, "example-group/example-client"}

    assert [path for path in sorted(known) if canonical_project_path(path) != path.casefold()] == []


class TestRepoArgument:
    @pytest.mark.django_db
    def test_the_ladder_reads_the_project_of_a_worktree_path(self, tmp_path: Path) -> None:
        worktree = _checkout(tmp_path, "checkout-c", ("origin", "git@gitlab.com:example-group/tooling/billingapi.git"))

        capable = BotCapability(capable=True, account="factory bot", reason="access level 20", token=TokenHandle("bot"))
        with (
            patch("teatree.forge_identity.ladder._bot", return_value=capable) as lookup,
            patch("teatree.forge_identity.grants.record", side_effect=lambda identity, **_: identity),
        ):
            identity = resolve(str(worktree).lstrip("/"), Action.READ)

        lookup.assert_called_once_with("example-group/tooling/billingapi", Action.READ, "gitlab", reads_only=False)
        assert (identity.kind, identity.repo) == (Kind.BOT_ACCOUNT, "example-group/tooling/billingapi")

    @pytest.mark.django_db
    def test_a_directory_without_a_remote_never_reaches_the_identity_ladder(self, tmp_path: Path) -> None:
        bare = _checkout(tmp_path, "no-remote")
        rung = Mock(side_effect=AssertionError("the ladder was reached"))

        with (
            patch("teatree.forge_identity.ladder._bot", rung),
            patch("teatree.forge_identity.ladder._user", rung),
            pytest.raises(Refusal) as caught,
        ):
            resolve(str(bare), Action.READ)

        assert str(caught.value) == f"capability_missing: read: {bare} is a local directory with no GitLab remote: " + (
            f"name the project, for example {EXAMPLE_PROJECT}"
        )
        assert not ForgeWrite.objects.exists()

    @pytest.mark.django_db
    def test_a_malformed_project_gets_no_access_advice_and_no_access_request(self) -> None:
        with pytest.raises(Refusal) as caught:
            resolve("home/nobody-0000/workspace/t3-workspaces/checkout-a", Action.READ)

        text = str(caught.value)
        assert "Reporter" not in text
        assert "read token" not in text
        assert "on home/nobody-0000" not in text
        assert not ForgeWrite.objects.exists()

    @pytest.mark.django_db
    def test_an_access_request_for_a_malformed_project_is_not_phrased_as_one(self) -> None:
        with pytest.raises(Refusal) as caught:
            grants.ask_for_access(
                Action.READ,
                "home/nobody-0000/workspace/t3-workspaces/checkout-c",
                "the project does not exist or the factory bot cannot see it",
                remedy="give factory-bot Reporter",
            )

        assert "Reporter" not in str(caught.value)
        assert "not a GitLab project path" in str(caught.value)
        assert not ForgeWrite.objects.exists()

    @pytest.mark.django_db
    def test_an_access_request_for_a_real_project_keeps_its_advice(self) -> None:
        with pytest.raises(Refusal) as caught:
            grants.ask_for_access(
                Action.READ, "example-group/billingapi", "cannot see it", remedy="give factory-bot Reporter"
            )

        assert str(caught.value).endswith("give factory-bot Reporter")


def test_the_credential_helper_asks_for_the_project_of_a_worktree(tmp_path: Path) -> None:
    worktree = _checkout(tmp_path, "checkout-c", ("origin", "https://gitlab.com/example-group/tooling/billingapi.git"))
    asked = Mock(side_effect=Refusal(Action.READ, "x/y", "stop here"))

    with (
        patch("teatree.forge_identity.lanes.resolve", asked),
        patch("teatree.forge_identity.readers.active_exceptions", return_value=[]),
    ):
        git_login(str(worktree), "get")

    asked.assert_called_once_with("example-group/tooling/billingapi", Action.READ, forge="gitlab")


def test_the_credential_helper_refuses_a_directory_without_a_remote_in_plain_words(tmp_path: Path) -> None:
    bare = _checkout(tmp_path, "no-remote")
    asked = Mock()
    err = StringIO()

    with patch("teatree.forge_identity.lanes.resolve", asked), patch("sys.stderr", err):
        git_login(str(bare), "get")

    asked.assert_not_called()
    assert "is a local directory with no GitLab remote: name the project" in err.getvalue()
    assert "Reporter" not in err.getvalue()


def _calls(path: Path, function: str, callee: str) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    body = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function
    )
    return any(
        isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == callee
        for node in ast.walk(body)
    )


@pytest.mark.parametrize(
    ("module", "function"),
    [
        ("forge_identity/ladder.py", "choose"),
        ("forge_identity/lanes.py", "git_login"),
    ],
)
def test_every_verb_reads_its_repository_through_the_one_normaliser(module: str, function: str) -> None:
    assert _calls(SRC / module, function, "project_of_repo_argument")


def test_the_forge_backend_finds_a_local_directory_through_the_same_home() -> None:
    assert _calls(SRC / "backends/gitlab/pr_reads.py", "resolve_project", "local_directory")


_REPO_NAMES = frozenset({"repo", "repo_path", "repository", "project", "argument"})


def _probes_a_repo_argument_on_disk(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in {"exists", "is_dir"} and isinstance(func.value, ast.Call):
        inner = func.value
        return getattr(inner.func, "id", "") == "Path" and any(
            isinstance(arg, ast.Name) and arg.id in _REPO_NAMES for arg in inner.args
        )
    if isinstance(func, ast.Attribute) and func.attr == "isdir":
        return any(isinstance(arg, ast.Name) and arg.id in _REPO_NAMES for arg in node.args)
    return False


_FORGE_VERBS = ("forge_identity", "forge_writer", "forge_writes", "backends/gitlab", "mcp")


def test_no_forge_verb_decides_on_its_own_whether_a_repo_argument_is_a_local_directory() -> None:
    owners = sorted(
        str(path.relative_to(SRC))
        for package in _FORGE_VERBS
        for path in (SRC / package).rglob("*.py")
        if any(_probes_a_repo_argument_on_disk(node) for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))))
    )
    assert owners == []


@pytest.mark.parametrize(
    "remote", ["git@gitlab.com:acme/platform.git", "https://gitlab.com/acme/platform.git", "acme/platform"]
)
def test_a_remote_url_or_a_project_names_its_project(remote: str) -> None:
    assert project_of_repo_argument(remote) == "acme/platform"


def test_every_forge_endpoint_of_a_worktree_addresses_its_project(tmp_path: Path) -> None:

    worktree = _checkout(tmp_path, "checkout-a", ("origin", "git@gitlab.com:acme/platform.git"))

    assert _mr_endpoint(str(worktree).lstrip("/"), 7) == "projects/acme%2Fplatform/merge_requests/7"
    assert _endpoint(str(worktree)) == "projects/acme%2Fplatform/merge_requests"
    assert _endpoint("git@gitlab.com:acme/platform.git") == "projects/acme%2Fplatform/merge_requests"


def test_the_api_client_reads_the_project_of_a_checkout_on_its_own_host(tmp_path: Path) -> None:

    worktree = _checkout(
        tmp_path,
        "checkout",
        ("origin", "https://example.com/acme/elsewhere.git"),
        ("gitlab", "git@gitlab.com:acme/platform.git"),
    )
    client = GitLabAPI(token=TOKEN)
    asked: list[str] = []
    payload = {"id": 42, "path_with_namespace": "acme/platform", "path": "platform"}

    with patch.object(client, "get_json", side_effect=lambda endpoint: asked.append(endpoint) or payload):
        assert client.resolve_project_from_remote(str(worktree)).project_id == 42

    assert asked == ["projects/acme%2Fplatform"]


def test_the_forge_backend_refuses_a_directory_without_a_remote_in_the_same_plain_words(tmp_path: Path) -> None:

    bare = _checkout(tmp_path, "no-remote")

    with pytest.raises(NotAProjectError) as caught:
        ProjectResolution.resolve_project(GitLabAPI(token=TOKEN), str(bare))

    assert (
        str(caught.value)
        == f"{bare} is a local directory with no GitLab remote: name the project, for example {EXAMPLE_PROJECT}"
    )


_HOMES = {"utils/repo_argument.py", "utils/gitlab_project_path.py"}
_REMOTE_PARSERS = frozenset({"slug_from_remote", "remote_slug", "remote_url"})


def _parses_a_remote_or_strips_a_repo(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    name = getattr(node.func, "id", getattr(node.func, "attr", ""))
    if name in _REMOTE_PARSERS:
        return True
    literals = [arg.value for arg in node.args if isinstance(arg, ast.Constant)]
    if name == "replace" and literals[:2] == ["/", "%2F"]:
        return True
    target = getattr(node.func, "value", None)
    return name in {"strip", "lstrip"} and literals == ["/"] and getattr(target, "id", "") in _REPO_NAMES


def test_no_module_but_the_two_homes_parses_a_remote_or_strips_a_repo_argument() -> None:
    offenders = sorted(
        f"{path.relative_to(SRC)}:{node.lineno}"
        for package in _FORGE_VERBS
        for path in (SRC / package).rglob("*.py")
        if str(path.relative_to(SRC)) not in _HOMES
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if _parses_a_remote_or_strips_a_repo(node)
    )
    assert offenders == []
