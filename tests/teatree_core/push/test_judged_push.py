"""The one place a branch push is sent: the judged commit by its id, refused before the network when it cannot be.

Real git under ``tmp_path`` with a local bare ``origin``; only a remote listing that hangs is faked, at its runner.
"""

import ast
import shlex
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

import pytest

import teatree
from teatree.agent_sandbox.push_address import judged_address
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import PushFailure
from teatree.core.models import Worktree
from teatree.core.push.judged_push import JudgedPush, PushExecution, PushRefusal, push_judged
from teatree.utils import git_forge
from teatree.utils.git_containment.argv import Hooks
from teatree.utils.git_forge import ForgeGit
from teatree.utils.run import TimeoutExpired
from tests._declared_repos import declaring, entry
from tests._git_repo import make_git_repo, run_git

SRC = Path(teatree.__file__).resolve().parent
WRITES = frozenset({"push", "send-pack"})
#: Every other place that spells a push, each with why it is not a branch push the gates judge.
NOT_A_JUDGED_BRANCH_PUSH = {
    ("core/push/judged_push.py", "push_judged"): "the one branch push",
    ("core/fleet/claim.py", "_try_create"): "a claim ref, created from its own commit id",
    ("core/fleet/claim.py", "_cas"): "a claim ref, moved by commit id under a lease",
    ("core/fleet/claim.py", "_cas_delete"): "a claim ref, deleted under a lease",
    ("agent_sandbox/git_guard.py", "dry_run"): "a dry run, which writes nothing",
    ("utils/git_forge.py", "_hooks_refusal"): "asks the hooks verdict, and writes nothing",
    ("eval/git_fixture.py", "provision_git_fixture"): "seeds a throwaway local repository",
    ("eval/git_fixture.py", "provision_uv_project_fixture"): "seeds a throwaway local repository",
    ("eval/regression_corpus_fixtures.py", "seed_repo_with_diverging_target"): "seeds a throwaway local repository",
    ("eval/regression_corpus_fixtures.py", "seed_repo_behind_but_clean"): "seeds a throwaway local repository",
}


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    remote = make_git_repo(tmp_path / "origin.git", bare=True)
    checkout = make_git_repo(tmp_path / "clone")
    run_git(checkout, "remote", "add", "origin", str(remote))
    run_git(checkout, "checkout", "-q", "-b", "feature")
    run_git(checkout, "commit", "-q", "--allow-empty", "-m", "work")
    return checkout


def _remote_heads(clone: Path) -> str:
    return run_git(clone, "ls-remote", "--heads", "origin")


def _pushed(clone: Path, branch: BranchRef) -> JudgedPush | PushRefusal:
    return push_judged(ForgeGit(str(clone)), branch)


class TestTheJudgedCommitIsWhatIsSent:
    def test_the_judged_commit_lands_by_id_and_the_branch_tracks_it(self, clone: Path) -> None:
        judged = run_git(clone, "rev-parse", "HEAD")

        sent = _pushed(clone, BranchRef("feature", commit=judged))

        assert isinstance(sent, JudgedPush)
        assert sent.process.returncode == 0, sent.process.stderr
        assert sent.verified_sha == judged
        assert _remote_heads(clone) == f"{judged}\trefs/heads/feature"
        assert run_git(clone, "config", "branch.feature.merge") == "refs/heads/feature"

    def test_an_unlisted_push_destination_is_refused_before_any_remote_call(self, clone: Path) -> None:
        project = "example-org/unlisted"
        run_git(clone, "remote", "set-url", "--push", "origin", f"https://gitlab.com/{project}.git")
        branch = BranchRef("feature", commit=run_git(clone, "rev-parse", "HEAD"))
        with (
            declaring(),
            patch("teatree.core.push.judged_push.listed_remote_default", return_value=PushRefusal("remote listing")),
        ):
            result = _pushed(clone, branch)

        assert isinstance(result, PushRefusal)
        assert project in result.detail
        assert "repos.repositories" in result.detail

    def test_control_plane_checks_all_push_destinations_before_using_the_worktree_address(self, clone: Path) -> None:
        first, second = "example-org/first", "example-org/second"
        run_git(clone, "remote", "set-url", "origin", f"https://github.com/{first}.git")
        for slug in (first, second):
            run_git(clone, "config", "--add", "remote.origin.pushurl", f"https://github.com/{slug}.git")
        branch = BranchRef("feature", commit=run_git(clone, "rev-parse", "HEAD"))
        with (
            declaring([entry("first", first, forge="github"), entry("second", second, forge="github")]),
            patch("teatree.agent_sandbox.push_address.in_control_plane", return_value=True),
            patch("teatree.agent_sandbox.push_address.match_worktree_by_path", return_value=Worktree(repo_path=second)),
            patch("teatree.core.push.judged_push.sandbox") as sandbox,
            patch("teatree.core.push.judged_push.listed_remote_default", return_value=PushRefusal("remote listing")),
        ):
            sandbox.return_value.push_seam.return_value.judged_address = judged_address
            result = _pushed(clone, branch)

        assert isinstance(result, PushRefusal)
        assert "multiple push destinations" in result.detail

    def test_a_branch_that_moved_off_the_judged_commit_sends_nothing(self, clone: Path) -> None:
        judged = run_git(clone, "rev-parse", "HEAD")
        run_git(clone, "commit", "-q", "--allow-empty", "-m", "made after the gates judged")

        sent = _pushed(clone, BranchRef("feature", commit=judged))

        assert isinstance(sent, PushRefusal)
        assert "moved since its commit was judged" in sent.detail
        assert _remote_heads(clone) == ""

    def test_a_branch_with_no_judged_commit_sends_nothing(self, clone: Path) -> None:
        sent = _pushed(clone, BranchRef("feature"))

        assert isinstance(sent, PushRefusal)
        assert "no judged commit" in sent.detail
        assert _remote_heads(clone) == ""

    def test_a_detached_head_published_as_a_branch_is_judged_on_head(self, clone: Path) -> None:
        judged = run_git(clone, "rev-parse", "HEAD")
        run_git(clone, "checkout", "-q", "--detach")
        run_git(clone, "commit", "-q", "--allow-empty", "-m", "made after the gates judged")

        sent = _pushed(clone, BranchRef("published", from_head=True, commit=judged))

        assert isinstance(sent, PushRefusal)
        assert _remote_heads(clone) == ""


class TestADefaultBranchIsNeverSent:
    @pytest.mark.parametrize("lease", [False, True])
    def test_a_guarded_name_is_refused_plain_or_leased(self, clone: Path, *, lease: bool) -> None:
        run_git(clone, "checkout", "-q", "-B", "main")
        judged = run_git(clone, "rev-parse", "HEAD")

        sent = push_judged(ForgeGit(str(clone)), BranchRef("main", commit=judged, lease=lease))

        assert isinstance(sent, PushRefusal)
        assert "'main' is a default branch" in sent.detail
        assert _remote_heads(clone) == ""

    def test_the_branch_the_remote_lists_as_its_default_is_refused_whatever_its_name(
        self, clone: Path, tmp_path: Path
    ) -> None:
        run_git(clone, "push", "-q", "origin", "HEAD:refs/heads/production")
        run_git(tmp_path / "origin.git", "symbolic-ref", "HEAD", "refs/heads/production")
        before = _remote_heads(clone)
        run_git(clone, "checkout", "-q", "-b", "production")
        run_git(clone, "commit", "-q", "--allow-empty", "-m", "straight onto the default")
        judged = run_git(clone, "rev-parse", "HEAD")

        sent = _pushed(clone, BranchRef("production", commit=judged))

        assert isinstance(sent, PushRefusal)
        assert "'production' is a default branch" in sent.detail
        assert _remote_heads(clone) == before

    def test_a_listing_that_exits_non_zero_refuses_naming_why(self, clone: Path, tmp_path: Path) -> None:
        run_git(clone, "remote", "set-url", "origin", str(tmp_path / "absent.git"))
        judged = run_git(clone, "rev-parse", "HEAD")

        sent = _pushed(clone, BranchRef("feature", commit=judged))

        assert isinstance(sent, PushRefusal)
        assert sent.failure is PushFailure.TRANSPORT
        assert "could not be listed" in sent.detail
        assert "absent.git" in sent.detail

    def test_a_listing_that_times_out_refuses(self, clone: Path) -> None:
        judged, real_run = run_git(clone, "rev-parse", "HEAD"), git_forge.run_bounded_group

        def listing_hangs(cmd: list[str], **kwargs: object) -> object:
            if "--symref" in cmd:
                raise TimeoutExpired(cmd, kwargs.get("timeout"))
            return real_run(cmd, **kwargs)

        with patch.object(git_forge, "run_bounded_group", listing_hangs):
            sent = _pushed(clone, BranchRef("feature", commit=judged))

        assert isinstance(sent, PushRefusal)
        assert sent.failure is PushFailure.TRANSPORT
        assert "timed out" in sent.detail
        assert _remote_heads(clone) == ""


#: What a push runs once its address is pinned: each reaches the remote only through the pinned forge it is handed.
AFTER_THE_PIN = {
    "core/forge_push.py": {"push_branch", "_judged", "_landed", "_push_timeout_outcome"},
    "core/push/judged_push.py": {"push_judged", "_verify_push", "listed_remote_default", "observe"},
    "core/push/new_commit_gate.py": {"listed", "resign", "verdict"},
    "core/forge_push_verdict.py": {"hooks_verdict"},
    "agent_sandbox/push_gates.py": {
        "_verdict",
        "_verdict_of",
        "_range",
        "_against_the_target",
        "_writer_rules_verdict",
        "_trusted_gate",
        "_hooks_in_a_slot",
        "_undeclared_hooks_verdict",
    },
    "started_tickets/push_seam.py": {
        "looked_at",
        "_credential_verdict",
        "_ci_definition_verdict",
        "_carried",
        "push_verdict",
    },
}
#: The shared checks that read the remote: called after the pin, each is handed the pinned forge by keyword.
FORGE_TAKERS = frozenset(
    {
        "remote_holdings",
        "bot_push_error",
        "credential_file",
        "marked_file",
        "findings_of",
        "push_verdict",
        "looked_at",
        "sandbox_push_verdict",
        "_carried",
        "ci_findings",
    }
)


def _called(node: ast.Call) -> str:
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def _reads_the_checkouts_remote(node: ast.Call) -> bool:
    called, owner = _called(node), getattr(node.func, "value", None)
    reads_urls = called == "read" and isinstance(owner, ast.Name) and owner.id == "RemoteUrls"
    return (
        called == "ForgeGit" or reads_urls or (called in FORGE_TAKERS and "forge" not in {k.arg for k in node.keywords})
    )


@pytest.mark.parametrize(("module", "names"), sorted(AFTER_THE_PIN.items()))
def test_no_check_after_the_pin_reads_the_checkouts_remote_on_its_own(module: str, names: set[str]) -> None:
    tree = ast.parse((SRC / module).read_text(encoding="utf-8"))
    functions = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in names]
    readers = {
        (function.name, ast.unparse(node.func))
        for function in functions
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and _reads_the_checkouts_remote(node)
    }

    assert {function.name for function in functions} == names
    assert readers == set()


def _spells_a_push(node: ast.AST, parent: ast.AST | None) -> bool:
    def strings(nodes: list[ast.expr]) -> list[str]:
        return [item.value for item in nodes if isinstance(item, ast.Constant) and isinstance(item.value, str)]

    if isinstance(node, ast.List) and node.elts and not isinstance(parent, ast.Compare):
        first = strings(node.elts[:1])
        return first == ["push"] or (first == ["git"] and bool(WRITES & set(strings(node.elts))))
    if isinstance(node, ast.Call):
        name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
        return name in {"git", "run_git"} and strings(node.args)[:1] in (["push"], ["send-pack"])
    return False


def _owner(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    while node in parents and not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        node = parents[node]
    return node.name if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) else "<module>"


def test_only_the_judged_push_spells_a_branch_push() -> None:
    found = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        found |= {
            (str(path.relative_to(SRC)), _owner(node, parents))
            for node in ast.walk(tree)
            if _spells_a_push(node, parents.get(node))
        }

    assert found == set(NOT_A_JUDGED_BRANCH_PUSH)


@pytest.mark.parametrize(("module", "caller"), [("core/forge_push.py", "_sent"), ("core/push/fast_push.py", "_send")])
def test_every_branch_push_route_sends_through_the_judged_push(module: str, caller: str) -> None:
    tree = ast.parse((SRC / module).read_text(encoding="utf-8"))
    callers = {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "push_judged"
    }

    assert callers == {caller}


def test_every_push_destination_must_be_authorized_before_the_first_send(clone: Path, tmp_path: Path) -> None:
    local = str(tmp_path / "origin.git")
    run_git(clone, "remote", "set-url", "--push", "origin", local)
    run_git(clone, "remote", "set-url", "--add", "--push", "origin", "https://github.com/org/repo.git")
    branch = BranchRef("feature", commit=run_git(clone, "rev-parse", "HEAD"))
    with declaring():
        result = push_judged(ForgeGit(str(clone)), branch, execution=PushExecution(env={"GIT_ALLOW_PROTOCOL": "file"}))

    assert isinstance(result, PushRefusal)
    assert "org/repo" in result.detail
    assert "push_branch" in result.detail
    assert _remote_heads(clone) == ""


def test_a_named_remote_that_cannot_be_resolved_is_refused_before_listing(clone: Path) -> None:
    run_git(clone, "remote", "remove", "origin")
    branch = BranchRef("feature", commit=run_git(clone, "rev-parse", "HEAD"))

    result = _pushed(clone, branch)

    assert isinstance(result, PushRefusal)
    assert result.failure is PushFailure.CONFIG
    assert "destination" in result.detail


@pytest.mark.parametrize("option", ["merge_request.create", "merge_request.merge_when_pipeline_succeeds"])
def test_a_merge_request_push_option_requires_its_own_admission(clone: Path, option: str) -> None:
    project = "org/repo"
    run_git(clone, "remote", "set-url", "--push", "origin", f"https://gitlab.com/{project}.git")
    branch = BranchRef("feature", commit=run_git(clone, "rev-parse", "HEAD"))
    with (
        declaring([entry("repo", project, actions=["read", "push_branch", "change_ci"])]),
        patch("teatree.core.push.judged_push.listed_remote_default", return_value=PushRefusal("remote listing")),
    ):
        result = push_judged(ForgeGit(str(clone)), branch, options=(f"--push-option={option}",))

    assert isinstance(result, PushRefusal)
    assert ("open_mr" if option.endswith(".create") else "merge") in result.detail


def test_a_push_without_change_ci_requires_a_ci_decision_before_sending(clone: Path) -> None:
    project = "org/repo"
    run_git(clone, "remote", "set-url", "--push", "origin", f"https://gitlab.com/{project}.git")
    branch = BranchRef("feature", commit=run_git(clone, "rev-parse", "HEAD"))
    with (
        declaring([entry("repo", project, actions=["read", "push_branch"])]),
        patch("teatree.core.push.judged_push.sandbox", return_value=None),
        patch("teatree.core.push.judged_push.listed_remote_default", return_value=PushRefusal("remote listing")),
    ):
        result = push_judged(ForgeGit(str(clone)), branch, execution=PushExecution(hooks=Hooks.RAN_ELSEWHERE))

    assert isinstance(result, PushRefusal)
    assert "CI definition" in result.detail


def test_a_gitlab_grant_cannot_publish_the_same_path_on_github(clone: Path) -> None:
    project = "org/repo"
    run_git(clone, "remote", "set-url", "--push", "origin", f"https://github.com/{project}.git")
    branch = BranchRef("feature", commit=run_git(clone, "rev-parse", "HEAD"))
    with (
        declaring([entry("lab", project)]),
        patch("teatree.core.push.judged_push.listed_remote_default", return_value=PushRefusal("remote listing")),
    ):
        result = _pushed(clone, branch)

    assert isinstance(result, PushRefusal)
    assert "github" in result.detail
    assert "push_branch" in result.detail


def test_a_push_requiring_remote_refs_also_requires_read(clone: Path) -> None:
    project = "org/repo"
    run_git(clone, "remote", "set-url", "--push", "origin", f"https://gitlab.com/{project}.git")
    branch = BranchRef("feature", commit=run_git(clone, "rev-parse", "HEAD"))
    with (
        declaring([entry("repo", project, actions=["push_branch", "change_ci"])]),
        patch("teatree.core.push.judged_push.listed_remote_default", return_value=PushRefusal("remote listing")),
    ):
        result = _pushed(clone, branch)

    assert isinstance(result, PushRefusal)
    assert "read is refused" in result.detail


def test_an_option_configured_after_the_destination_was_checked_never_reaches_the_remote(
    clone: Path, tmp_path: Path
) -> None:
    option = "merge_request.merge_when_pipeline_succeeds"
    origin = Path(run_git(clone, "remote", "get-url", "origin"))
    received = tmp_path / "options-received"
    run_git(origin, "config", "receive.advertisePushOptions", "true")
    hook = origin / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\nenv | grep GIT_PUSH_OPTION > {shlex.quote(str(received))}\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)
    judged = run_git(clone, "rev-parse", "HEAD")
    run_here = ForgeGit._run_here

    def configured_just_before_the_push(self: ForgeGit, args: Sequence[str], *rest: object, **named: object) -> object:
        if args[0] == "push":
            run_git(clone, "config", "push.pushOption", option)
        return run_here(self, args, *rest, **named)

    with patch.object(ForgeGit, "_run_here", configured_just_before_the_push):
        sent = _pushed(clone, BranchRef("feature", commit=judged))

    assert isinstance(sent, JudgedPush)
    assert sent.process.returncode == 0, sent.process.stderr
    assert option not in received.read_text(encoding="utf-8")


def test_configured_push_options_require_the_guard_to_read_them(clone: Path) -> None:
    run_git(clone, "config", "push.pushOption", "merge_request.create")
    branch = BranchRef("feature", commit=run_git(clone, "rev-parse", "HEAD"))

    result = _pushed(clone, branch)

    assert isinstance(result, PushRefusal)
    assert "push.pushOption" in result.detail
    assert _remote_heads(clone) == ""
