import ast
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

import teatree
from teatree.config.repos_row import DeclaredReposUnreadableError, RemoteRepository
from teatree.core.merge.pr_url_record import record_unverified_pr_url
from teatree.core.models import PullRequest, Ticket, Worktree
from teatree.deployment_mode import MODE_SETTING
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay
from teatree.started_tickets.factory_branch import (
    FactoryBranch,
    OpenRequestUnknownError,
    branch_kind,
    factory_branch_name,
    factory_branch_of,
    parse_factory_branch,
    ruled_push_address,
)
from teatree.utils.git_forge import ForgeGit
from teatree.utils.pr_branch_index import branch_index_update, indexed_pr_url, records_pr_url
from tests._carried_forge_kit import (
    CARRIED,
    PROJECT_ID,
    REQUEST,
    SLUG,
    ForgeAnswers,
    ForgeFake,
    carried_forge,
    carried_row,
    overlay_not_installed,
    record_request,
)
from tests._declared_repos import RULED_ACTIONS, declaring, entry, pin_row, row_of
from tests._git_repo import make_git_repo, run_git
from tests._stranded_fixtures import OWNER, forge_answering
from tests.test_deployment_mode import deployed


@pytest.mark.parametrize(
    ("branch", "parsed"),
    [
        ("factory/12-fix-x", FactoryBranch("12", "fix-x")),
        (
            "factory/101-feat-export-one-shared-retry-module",
            FactoryBranch("101", "feat-export-one-shared-retry-module"),
        ),
        ("factory/7-x", FactoryBranch("7", "x")),
        ("factory/7-8-9", FactoryBranch("7", "8-9")),
    ],
)
def test_a_factory_branch_parses_into_its_issue_number_and_the_rest(branch: str, parsed: FactoryBranch) -> None:
    assert parse_factory_branch(branch) == parsed


@pytest.mark.parametrize(
    "branch",
    [
        "main",
        "master-v1",
        "12-fix-x",
        "factory/-x",
        "factory/12",
        "factory/12-",
        "factory/ab-x",
        "factory/12-fix-x\n",
        "xfactory/12-fix-x",
        "refs/heads/factory/12-fix-x",
        "",
    ],
)
def test_anything_else_is_not_a_factory_branch(branch: str) -> None:
    assert parse_factory_branch(branch) is None


def test_the_branch_the_factory_names_for_a_ticket_parses_back_to_the_ticket_number() -> None:
    branch = factory_branch_name(ticket_number="101", description="feat(export): one shared retry module")

    assert parse_factory_branch(branch) == FactoryBranch("101", "feat-export-one-shared-retry-module")


@pytest.mark.parametrize(
    ("branch", "kind"),
    [
        ("factory/970-fix-cart-total", "fix"),
        ("factory/971-chore-drop-dead-code", "chore"),
        ("12-upkeep-shelves", "upkeep"),
        ("docs-readme", "docs"),
        ("main", ""),
        ("factory/12", ""),
    ],
)
def test_a_ticket_branch_names_its_change_type(branch: str, kind: str) -> None:
    assert branch_kind(branch) == kind


def test_the_branch_the_factory_names_for_a_ticket_carries_the_type_of_its_title() -> None:
    branch = factory_branch_name(ticket_number="970", description="docs: explain the totals")

    assert branch_kind(branch) == "docs"


_COLLEAGUE = "a-colleague"


def _carried_checkout(tmp_path: Path, host: str) -> Worktree:
    checkout = make_git_repo(tmp_path / "checkout")
    run_git(checkout, "remote", "add", "origin", f"https://{host}/acme/backend.git")
    run_git(checkout, "checkout", "-q", "-b", "carried-change")
    ticket = Ticket.objects.create(
        overlay="test",
        issue_url=f"https://{host}/acme/backend/-/issues/42",
        extra={"description": "fix(branch): keep the carried request"},
    )
    return Worktree.objects.create(
        ticket=ticket,
        overlay="test",
        repo_path="acme/backend",
        branch="carried-change",
        extra={"worktree_path": str(checkout)},
    )


@pytest.mark.parametrize(
    ("description", "types", "kind"),
    [
        ("revert: undo the cache", (), "revert"),
        ("tidy: drop dead code", ("fix", "feat", "tidy"), "tidy"),
    ],
)
def test_the_branch_type_is_a_conventional_commits_type_or_one_the_instance_maps(
    description: str, types: tuple[str, ...], kind: str
) -> None:
    assert branch_kind(factory_branch_name(ticket_number="970", description=description, types=types)) == kind


@pytest.mark.django_db
class TestFactoryBranchOwnedMergeRequest:
    @pytest.mark.parametrize(("known_repo", "same_ticket"), [(True, False), (True, True), (False, True)])
    def test_only_its_own_ticket_preserves_a_known_repositories_manual_branch(
        self, tmp_path: Path, *, known_repo: bool, same_ticket: bool
    ) -> None:
        upstream = make_git_repo(tmp_path / "upstream")
        checkout = tmp_path / "checkout"
        run_git(tmp_path, "clone", "--quiet", str(upstream), str(checkout))
        run_git(checkout, "checkout", "-q", "-b", "manual-change")
        url = "https://gitlab.example/acme/backend/-/merge_requests/7" if known_repo else "https://example.com/pr/7"
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://gitlab.example/acme/backend/-/issues/42",
            extra={
                "description": "fix(branch): preserve repository ownership",
                "pr_url_by_branch": {"manual-change": url},
            },
        )
        owner = (
            ticket
            if same_ticket
            else Ticket.objects.create(overlay="test", extra={"pr_url_by_branch": {"manual-change": url}})
        )
        PullRequest.objects.create(ticket=owner, overlay="test", url=url, repo="acme/backend", iid="7")
        row = Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="acme/backend" if known_repo else str(checkout),
            branch="manual-change",
            extra={"worktree_path": str(checkout)},
        )

        with forge_answering(""):
            actual = factory_branch_of(row)

        if known_repo and same_ticket:
            assert actual == "manual-change"
        else:
            assert actual.startswith("factory/42-fix-")
        assert run_git(checkout, "branch", "--show-current") == actual
        row.refresh_from_db()
        assert row.branch == actual

    @pytest.mark.parametrize("recorded_host", ["gitlab.first.example", "gitlab.second.example"])
    def test_the_repository_host_of_the_actual_checkout_selects_the_request(
        self, tmp_path: Path, recorded_host: str
    ) -> None:
        checkout = make_git_repo(tmp_path / "checkout")
        run_git(checkout, "remote", "add", "origin", "https://gitlab.second.example/acme/backend.git")
        run_git(checkout, "checkout", "-q", "-b", "manual-change")
        url = f"https://{recorded_host}/acme/backend/-/merge_requests/7"
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://gitlab.second.example/acme/backend/-/issues/42",
            extra={
                "description": "fix(branch): preserve repository ownership",
                "pr_url_by_branch": {"manual-change": url},
            },
        )
        PullRequest.objects.create(ticket=ticket, overlay="test", url=url, repo="acme/backend", iid="7")
        row = Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="acme/backend",
            branch="manual-change",
            extra={"worktree_path": str(checkout)},
        )

        with forge_answering(""):
            actual = factory_branch_of(row)

        if recorded_host == "gitlab.second.example":
            assert actual == "manual-change"
        else:
            assert actual.startswith("factory/42-fix-")
        assert run_git(checkout, "branch", "--show-current") == actual
        row.refresh_from_db()
        assert row.branch == actual

    @pytest.mark.parametrize(
        ("answer", "holder", "author", "kept"),
        [
            ("open", "this", _COLLEAGUE, True),
            ("open", "nobody", OWNER, True),
            ("open", "nobody", _COLLEAGUE, False),
            ("open", "a reviewer", OWNER, True),
            ("open", "a reviewer", _COLLEAGUE, False),
            ("open", "another author", OWNER, False),
            ("open", "another author, spelled otherwise", OWNER, False),
            ("unparsable", "nobody", OWNER, False),
            ("", "this", OWNER, False),
        ],
    )
    def test_the_forge_decides_whether_a_branch_without_a_recorded_request_is_renamed(
        self, tmp_path: Path, answer: str, holder: str, author: str, *, kept: bool
    ) -> None:
        host = "gitlab.example"
        url = f"https://{host}/acme/backend/-/merge_requests/7"
        answers = {"open": url, "unparsable": f"https://{host}/acme/backend/-/branches"}
        row = _carried_checkout(tmp_path, host)
        if holder != "nobody":
            role = Ticket.Role.REVIEWER if holder == "a reviewer" else Ticket.Role.AUTHOR
            ticket = row.ticket if holder == "this" else Ticket.objects.create(overlay="test", role=role)
            slug = "Acme/Backend" if holder.endswith("spelled otherwise") else "acme/backend"
            recorded = url.replace("acme/backend", slug)
            PullRequest.objects.create(ticket=ticket, overlay="test", url=recorded, repo=slug, iid="7")

        with forge_answering(answers.get(answer, answer), author=author) as forge:
            actual = factory_branch_of(row)

        assert (actual == "carried-change") is kept
        assert run_git(Path(row.worktree_path), "branch", "--show-current") == actual
        row.refresh_from_db()
        assert row.branch == actual
        assert forge.asked == ["carried-change"]

    @pytest.mark.parametrize("answer", [None, RuntimeError("forge unreachable")])
    def test_a_forge_that_cannot_answer_leaves_the_branch_for_the_next_round(
        self, tmp_path: Path, answer: Exception | None
    ) -> None:
        row = _carried_checkout(tmp_path, "gitlab.example")
        PullRequest.objects.create(
            ticket=row.ticket,
            overlay="test",
            url="https://gitlab.example/acme/backend/-/merge_requests/7",
            repo="acme/backend",
            iid="7",
        )

        with forge_answering(answer, author=OWNER), pytest.raises(OpenRequestUnknownError):
            factory_branch_of(row)

        assert run_git(Path(row.worktree_path), "branch", "--show-current") == "carried-change"
        row.refresh_from_db()
        assert row.branch == "carried-change"


@pytest.mark.django_db
class TestTheNameOfABranchCarriedOnARuledProject:
    @pytest.fixture(autouse=True)
    def _carried(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: None) -> Iterator[None]:
        self.forge = carried_forge(tmp_path, monkeypatch)[0]
        self.row = carried_row(self.forge)
        with ForgeFake().served() as fake:
            self.fake = fake
            yield

    @pytest.mark.parametrize(
        ("answers", "recorded", "kept"),
        [
            pytest.param(ForgeAnswers(), True, True, id="confirmed by the forge"),
            pytest.param(ForgeAnswers(), False, False, id="open on the forge, recorded for no ticket"),
            pytest.param(ForgeAnswers(request_status=404), True, False, id="a request the forge no longer has"),
            pytest.param(ForgeAnswers(branch_status=404), True, False, id="a branch the forge no longer lists"),
        ],
    )
    def test_only_a_request_the_forge_confirms_keeps_the_branch_name(
        self, answers: ForgeAnswers, *, recorded: bool, kept: bool
    ) -> None:
        if recorded:
            record_request(self.row.ticket)
        self.fake.answers = answers

        actual = factory_branch_of(self.row)

        assert actual == CARRIED if kept else actual.startswith("ac/2130-")
        assert self.forge.git("branch", "--show-current") == actual

    @pytest.mark.parametrize(
        "answers",
        [
            pytest.param(ForgeAnswers(state="closed"), id="a recorded request that is closed"),
            pytest.param(ForgeAnswers(protected=True), id="a recorded branch the forge protects"),
            pytest.param(ForgeAnswers(author="a-colleague"), id="a recorded request with another author"),
            pytest.param(ForgeAnswers(unreadable=True), id="a forge that cannot be read"),
            pytest.param(ForgeAnswers(author=""), id="an author the forge does not name"),
            pytest.param(ForgeAnswers(user_unreadable=True), id="a forge that cannot name the reading account"),
            pytest.param(ForgeAnswers(request_status=502), id="a forge failing to answer for the request"),
            pytest.param(ForgeAnswers(project_found=False), id="a forge that does not show the project"),
        ],
    )
    def test_a_forge_that_cannot_say_leaves_the_branch_for_the_next_round(self, answers: ForgeAnswers) -> None:
        record_request(self.row.ticket)
        self.fake.answers = answers

        with pytest.raises(OpenRequestUnknownError):
            factory_branch_of(self.row)

        assert self.forge.git("branch", "--show-current") == CARRIED

    def test_a_pending_request_holds_the_branch_until_the_forge_can_confirm_it(self) -> None:
        record_unverified_pr_url(self.row.ticket, REQUEST, CARRIED)
        self.fake.answers = ForgeAnswers(request_status=503)

        with pytest.raises(OpenRequestUnknownError, match="503"):
            factory_branch_of(self.row)

        assert self.forge.git("branch", "--show-current") == CARRIED
        self.fake.answers = ForgeAnswers()
        assert factory_branch_of(self.row) == CARRIED

    def test_a_missing_pending_request_in_a_readable_project_releases_the_name(self) -> None:
        record_unverified_pr_url(self.row.ticket, REQUEST, CARRIED)
        self.fake.answers = ForgeAnswers(request_status=404)

        assert factory_branch_of(self.row).startswith("ac/2130-")
        assert f"/api/v4/projects/{PROJECT_ID}/merge_requests/68" in self.fake.asked

    @pytest.mark.parametrize("project_id", [False, True, 0, -1, "41", 41.0])
    def test_a_child_404_never_settles_a_branch_under_an_invalid_project(self, project_id: object) -> None:
        record_request(self.row.ticket)
        self.fake.answers = ForgeAnswers(
            bodies={f"projects/{SLUG}": {"id": project_id, "path_with_namespace": SLUG, "path": "example-product"}},
            request_status=404,
        )

        with pytest.raises(OpenRequestUnknownError, match="project ID"):
            factory_branch_of(self.row)

        assert self.fake.asked == [f"/api/v4/projects/{SLUG}"]
        assert self.forge.git("branch", "--show-current") == CARRIED

    def test_an_encoded_historical_request_keeps_the_branch_name(self) -> None:
        recorded = REQUEST.replace("example-group", "%65xample-group")
        record_request(self.row.ticket, url=recorded)
        self.fake.answers = ForgeAnswers(
            bodies={f"projects/{SLUG}": {"id": PROJECT_ID, "path_with_namespace": SLUG, "path": "example-product"}},
            project_found=False,
        )

        assert factory_branch_of(self.row) == CARRIED
        assert self.fake.asked.count(f"/api/v4/projects/{SLUG}") == 1

    @pytest.mark.parametrize("encoded_in_index", [True, False])
    def test_the_index_and_live_author_row_can_spell_the_same_project_differently(
        self, *, encoded_in_index: bool
    ) -> None:
        encoded = REQUEST.replace("example-group/", "%65xample-group%2F")
        stored, indexed = (REQUEST, encoded) if encoded_in_index else (encoded, REQUEST)
        record_request(self.row.ticket, url=stored)
        self.row.ticket.merge_extra(set_keys={"pr_url_by_branch": {CARRIED: indexed}})

        assert factory_branch_of(self.row) == CARRIED

    @pytest.mark.parametrize(
        ("scope", "reason"), [("--global", "repository of its worktree"), ("--local", "no address")]
    )
    def test_a_push_address_of_another_governed_project_cannot_rename_the_checkout(
        self, scope: str, reason: str
    ) -> None:
        another = "example-group/another-product"
        record_request(self.row.ticket)
        self.forge.git("config", scope, "remote.origin.pushurl", f"https://gitlab.com/{another}.git")

        with (
            declaring([entry("another-product", another, product_workflow=True, actions=list(RULED_ACTIONS))]),
            pytest.raises(OpenRequestUnknownError, match=reason),
        ):
            factory_branch_of(self.row)

        self.row.refresh_from_db()
        assert self.row.branch == self.forge.git("branch", "--show-current") == CARRIED
        assert self.fake.asked == []

    def test_a_checkout_whose_overlay_is_not_installed_leaves_the_branch_for_the_next_round(self) -> None:
        record_request(self.row.ticket)

        with overlay_not_installed(), pytest.raises(OpenRequestUnknownError, match="no forge client"):
            factory_branch_of(self.row)

        assert self.forge.git("branch", "--show-current") == CARRIED

    @pytest.mark.parametrize("key", [CARRIED, f"gitlab.com/{SLUG}::{CARRIED}"])
    def test_the_index_keeps_its_branch_for_a_remote_with_a_trailing_slash(self, key: str) -> None:
        record_request(self.row.ticket)
        self.row.ticket.merge_extra(set_keys={"pr_url_by_branch": {key: REQUEST}})
        self.forge.git("remote", "set-url", "origin", f"https://gitlab.com/{SLUG}.git/")

        assert factory_branch_of(self.row) == CARRIED

    def test_a_recorded_request_with_no_live_author_row_waits_for_its_ticket(self) -> None:
        record_request(self.row.ticket, state=PullRequest.State.CLOSED)

        with pytest.raises(OpenRequestUnknownError, match="author"):
            factory_branch_of(self.row)

        assert self.forge.git("branch", "--show-current") == CARRIED

    @pytest.mark.parametrize("recorded", [None, "no request address"])
    def test_an_unreadable_recorded_request_keeps_the_branch_name(self, recorded: object) -> None:
        self.row.ticket.merge_extra(set_keys={"pr_url_by_branch": {CARRIED: recorded}})

        with pytest.raises(OpenRequestUnknownError, match="recorded"):
            factory_branch_of(self.row)

        assert self.forge.git("branch", "--show-current") == CARRIED

    def test_a_remote_the_rules_cannot_decide_keeps_its_branch_and_reports_why(self) -> None:
        self.forge.git("remote", "set-url", "origin", "https://git.client.example/example-group/example-product.git")

        with pytest.raises(OpenRequestUnknownError, match="could not be established on a supported forge"):
            factory_branch_of(self.row)

        assert self.forge.git("branch", "--show-current") == CARRIED

    def test_a_look_alike_of_the_ruled_project_is_not_ruled_and_its_push_is_refused_by_its_grants(self) -> None:
        look_alike = "https://gitlab.com/other-group/example-product.git"
        self.forge.git("remote", "set-url", "origin", look_alike)

        assert ruled_push_address(ForgeGit(self.row.worktree_path), self.row) is None
        assert "is refused on other-group/example-product" in RemoteRepository.push_refusal(look_alike)

    @pytest.mark.parametrize("remote", [f"git@gitlab.com:{SLUG}.git", f"ssh://git@gitlab.com/{SLUG}.git"])
    def test_a_ruled_checkout_whose_push_address_is_refused_waits_with_the_reason(self, remote: str) -> None:
        record_request(self.row.ticket)
        self.forge.git("remote", "set-url", "origin", remote)

        with pytest.raises(OpenRequestUnknownError, match="is not an https address"):
            factory_branch_of(self.row)

        assert self.forge.git("branch", "--show-current") == CARRIED


_PUSH_PATH = (
    "agent_sandbox/push_gates.py",
    "forge_writer/rules/push.py",
    "forge_writer/rules/push_arguments.py",
    "started_tickets/publish.py",
    "started_tickets/push_job.py",
    "started_tickets/push_seam.py",
)


def test_the_push_path_asks_the_factory_branch_decision_which_branch_an_open_request_carries() -> None:
    source = Path(teatree.__file__).parent
    texts = {name: (source / name).read_text() for name in _PUSH_PATH}
    reading_the_index = {
        name
        for name, text in texts.items()
        if any(
            isinstance(node, ast.Constant) and node.value == "pr_url_by_branch" for node in ast.walk(ast.parse(text))
        )
    }

    assert reading_the_index == set()
    assert {name for name, text in texts.items() if "carried_address" in text} == {"started_tickets/push_seam.py"}


_CARRIED_PROOF_PATH = (
    "agent_sandbox/git_guard.py",
    "forge_client/carried_branch_read.py",
    "forge_writer/rules/push.py",
    "hooks/push_proof.py",
    "started_tickets/factory_branch.py",
    "started_tickets/push_seam.py",
)


def _builds_a_project_key(node: ast.AST) -> bool:
    """An f-string shaped ``f"{host}/{project}"``."""
    values = node.values if isinstance(node, ast.JoinedStr) else []
    shape = [type(value) for value in values]
    return shape == [ast.FormattedValue, ast.Constant, ast.FormattedValue] and getattr(values[1], "value", "") == "/"


def _called_in(tree: ast.AST, function: str) -> set[str]:
    [defined] = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == function]
    return {
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        for node in ast.walk(defined)
        if isinstance(node, ast.Call)
    }


def test_the_seam_and_the_guard_key_a_carried_proof_with_one_builder() -> None:
    source = Path(teatree.__file__).parent
    trees = {name: ast.parse((source / name).read_text()) for name in _CARRIED_PROOF_PATH}

    assert {name for name, tree in trees.items() if any(map(_builds_a_project_key, ast.walk(tree)))} == set()
    assert "ruled_address" in _called_in(trees["started_tickets/factory_branch.py"], "carried_address")
    assert "ruled_address" in _called_in(trees["forge_writer/rules/push.py"], "push_refusal")

    def test_an_older_named_checkout_is_renamed_by_its_own_tickets_instance(self, tmp_path: Path) -> None:
        checkout = make_git_repo(tmp_path / "checkout")
        run_git(checkout, "checkout", "-q", "-b", "manual-change")
        ticket = Ticket.objects.create(
            overlay=FACTORY_OVERLAY,
            issue_url="https://gitlab.example/acme/backend/-/issues/42",
            extra={"description": "tidy: drop dead code"},
        )
        row = Worktree.objects.create(
            ticket=ticket,
            overlay=FACTORY_OVERLAY,
            repo_path=str(checkout),
            branch="manual-change",
            extra={"worktree_path": str(checkout)},
        )
        own = DefaultOverlay()
        own.config.mr_title_types = {"tidy": "chore"}
        registered = {"another-instance": DefaultOverlay(), FACTORY_OVERLAY: own}

        with patch("teatree.core.overlay_loader._discover_overlays", return_value=registered):
            actual = factory_branch_of(row)

        assert actual == "factory/42-tidy-drop-dead-code"
        assert run_git(checkout, "branch", "--show-current") == actual


class TestTheDeclaredNamespaceOnAPersonalInstance:
    """A personal instance whose row declares ``factory/`` cuts, pushes and keeps its ticket branches there."""

    @pytest.fixture(autouse=True)
    def _declared(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        pin_row(monkeypatch, row_of(branch_prefix="factory/"))
        with deployed({MODE_SETTING: "personal"}):
            yield

    def test_a_new_ticket_branch_is_cut_in_the_declared_namespace(self) -> None:
        assert factory_branch_name(ticket_number="12", description="fix: crash") == "factory/12-fix-crash"
        assert parse_factory_branch("factory/12-fix-crash") == FactoryBranch("12", "fix-crash")
        assert branch_kind("factory/12-fix-crash") == "fix"

    @pytest.mark.django_db
    def test_a_carried_ticket_s_branch_in_the_namespace_is_continued_not_renamed(self, tmp_path: Path) -> None:
        checkout = make_git_repo(tmp_path / "checkout")
        run_git(checkout, "checkout", "-q", "-b", "factory/42-fix-carried-work")
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://gitlab.example/acme/backend/-/issues/42",
            extra={"description": "feat: a title that names another slug"},
        )
        row = Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(checkout),
            branch="factory/42-fix-carried-work",
            extra={"worktree_path": str(checkout)},
        )

        assert factory_branch_of(row) == "factory/42-fix-carried-work"
        assert run_git(checkout, "branch", "--show-current") == "factory/42-fix-carried-work"

    @pytest.mark.django_db
    def test_a_declaration_that_cannot_be_read_renames_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = make_git_repo(tmp_path / "checkout")
        run_git(checkout, "checkout", "-q", "-b", "manual-change")
        ticket = Ticket.objects.create(overlay="test", extra={"description": "fix: x"})
        row = Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(checkout),
            branch="manual-change",
            extra={"worktree_path": str(checkout)},
        )
        pin_row(monkeypatch, None, readable=False)

        with pytest.raises(DeclaredReposUnreadableError):
            factory_branch_of(row)
        assert run_git(checkout, "branch", "--show-current") == "manual-change"


def test_carried_branch_readers_share_the_checkout_project_and_fast_forward_checks() -> None:
    source = Path(teatree.__file__).parent
    for module, function, resolver in (
        ("started_tickets/factory_branch.py", "checkout_row", "match_worktree_by_path"),
        ("started_tickets/factory_branch.py", "carried_address", "worktree_address_refusal"),
        ("agent_sandbox/push_address.py", "judged_address", "worktree_address_refusal"),
        ("utils/pr_ref.py", "project_key", "canonical_project_path"),
        ("utils/pr_ref.py", "same_pr", "project_key"),
        ("utils/pr_branch_index.py", "repository_branch_key", "project_key"),
        ("core/models/pull_request.py", "of_request", "project_key"),
        ("utils/repo_argument.py", "project_endpoint", "canonical_project_path"),
        ("forge_client/carried_branch_read.py", "_confirmed", "require_self_authored_pr"),
        ("agent_sandbox/push_gates.py", "sandbox_push_verdict", "fast_forwards"),
        ("forge_writer/rules/push.py", "_carried_tip", "fast_forwards"),
    ):
        assert resolver in _called_in(ast.parse((source / module).read_text()), function)


def test_only_the_project_key_spells_a_project_out() -> None:
    source = Path(teatree.__file__).parent
    for module, function, spellers in (
        ("utils/pr_ref.py", "same_pr", {"canonical_project_path"}),
        ("utils/pr_branch_index.py", "repository_branch_key", {"canonical_project_path", "casefold"}),
        ("core/models/pull_request.py", "of_request", {"canonical_project_path", "casefold"}),
    ):
        called = _called_in(ast.parse((source / module).read_text()), function)
        assert called.isdisjoint(spellers), (module, function)


def test_branch_selection_and_ship_adoption_share_the_origin_and_request_readers() -> None:
    source = Path(teatree.__file__).parent
    for module, function, readers in (
        ("started_tickets/factory_branch.py", "_keeps_its_name", {"configured_remote_url"}),
        ("started_tickets/factory_branch.py", "_recorded_requests", {"branch_requests"}),
        ("core/runners/ship_pr_adoption.py", "adopt_recorded_pr_url", {"configured_remote_url", "branch_requests"}),
    ):
        tree = ast.parse((source / module).read_text())
        assert readers <= _called_in(tree, function)


def test_gitlab_reading_accounts_share_username_validation() -> None:
    source = Path(teatree.__file__).parent
    for module in ("backends/gitlab/api.py", "forge_client/gitlab_merge_request.py"):
        tree = ast.parse((source / module).read_text())
        assert "username" in _called_in(tree, "current_username")


def test_an_existing_qualified_index_key_remains_readable_and_writable() -> None:
    encoded = REQUEST.replace("example-group", "%65xample-group")
    key = f"gitlab.com/%65xample-group/example-product::{CARRIED}"
    sibling = REQUEST.replace(SLUG, "another-group/example-product")
    index = {key: encoded, CARRIED: sibling}

    assert indexed_pr_url(index, CARRIED, repository_url=f"https://gitlab.com/{SLUG}.git/") == encoded
    assert records_pr_url(index, CARRIED, encoded)
    updated = REQUEST.replace("68", "8260")
    index.update(branch_index_update(index, updated, CARRIED))
    assert index[key] == updated
    assert not records_pr_url(index, CARRIED, encoded)
