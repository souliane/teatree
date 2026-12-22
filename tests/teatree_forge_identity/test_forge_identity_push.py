import ast
import json
import re
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, Mock, call, patch

import httpx
import pytest

import teatree
from teatree.core.forge_push import push_branch
from teatree.core.gates.issue_coverage import IssueUnreadableError
from teatree.core.models import Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.ticket_status import record_ship_checks
from teatree.core.push.new_merge_request import new_merge_request
from teatree.core.push.pr_withheld import CI_DEFINITION_PR_SKIP
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.forge_identity.lanes import push_lane
from teatree.forge_writer.fingerprint import fingerprint
from teatree.forge_writes.limits import WriteLimits
from teatree.hooks.remote_holds import RemoteHoldings
from teatree.ops.models import ForgeWrite
from teatree.started_tickets import ci_definition
from tests._declared_repos import BOT_ACTIONS, RULED_ACTIONS, declaring, entry
from tests._forge_identity_kit import CANARY, FACTORY, PRODUCT, RULED, IdentityCase
from tests._forge_rules_git_kit import CI_FILE, RULED_URL, build_forge
from tests._git_repo import make_git_repo, run_git
from tests._stranded_fixtures import route_worker_pushes
from tests.teatree_started_tickets.test_started_tickets import _OVERLAY, _started

LISTED = RemoteHoldings((), listed=True)


@patch.dict("os.environ", {"FACTORY_ROLE": "worker"})
class TestThePatchedPush(IdentityCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(declaring([entry("product", PRODUCT), entry("factory", FACTORY, actions=list(BOT_ACTIONS))]))

    def test_a_product_bot_push_carries_the_same_verified_bot_credential(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", "-b", "main", directory], check=True)
            subprocess.run(
                ["git", "-C", directory, "remote", "add", "origin", f"https://gitlab.com/{PRODUCT}"], check=True
            )

            def answer(url: str, **_kwargs: object) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={"id": 71, "username": "factory-bot", "access_level": 30},
                    request=httpx.Request("GET", url),
                )

            with (
                patch("teatree.forge_client.pool.api.get", side_effect=answer),
                patch("teatree.utils.secrets.read_pass") as read,
            ):
                lane = push_lane(directory, "gitlab")
            assert lane.token == "bot-token"
            assert "bot_account" in lane.detail
            assert lane.push_options == ()
            read.assert_not_called()

    def test_only_the_matching_gitlab_product_path_can_use_a_personal_push_entry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", "-b", "main", directory], check=True)
            subprocess.run(
                ["git", "-C", directory, "remote", "add", "origin", "https://github.com/example/product"], check=True
            )
            with patch("teatree.utils.secrets.read_pass") as read:
                assert push_lane(directory, "gitlab") is None
                subprocess.run(
                    ["git", "-C", directory, "remote", "set-url", "origin", f"https://gitlab.com/{FACTORY}"], check=True
                )
                assert push_lane(directory, "gitlab") is None
                read.assert_not_called()

    @pytest.mark.usefixtures("cold_config_store")
    def test_user_push_env_and_refusal_use_the_actual_push_destination_and_scrub_failure_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(["git", "init", "-q", "-b", "feature", directory], check=True)
            for key, value in (("user.name", "Fixture"), ("user.email", "fixture@example.invalid")):
                subprocess.run(["git", "-C", directory, "config", key, value], check=True)
            subprocess.run(
                ["git", "-C", directory, "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-qm", "fixture"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", directory, "remote", "add", "origin", f"https://gitlab.com/{FACTORY}.git"], check=True
            )
            subprocess.run(
                ["git", "-C", directory, "remote", "set-url", "--push", "origin", f"https://gitlab.com/{PRODUCT}.git"],
                check=True,
            )
            routed = ForgeTokenResolution("gitlab_token", "t3-teatree", ForgeTokenState.TOKEN, token=CANARY + "-bot")
            with (
                patch("teatree.core.forge_push.resolve_repo_token", return_value=routed),
                patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
                patch("teatree.utils.secrets.read_pass", return_value=CANARY),
                patch("teatree.forge_writes.log_line.post_text", return_value=True),
                patch("teatree.core.push.new_commit_gate.remote_holdings", return_value=LISTED),
                patch(
                    "teatree.utils.git_forge.run_bounded_group",
                    return_value=subprocess.CompletedProcess([], 128, "", CANARY),
                ) as sent,
            ):
                outcome = push_branch(repo=repo)
                assert sent.called, outcome.detail
                assert sent.call_args.kwargs["env"]["FACTORY_GITLAB_PUSH_TOKEN"] == CANARY
                assert CANARY not in outcome.detail
                assert "<redacted>" in outcome.detail
                with patch("teatree.forge_writes.log_line.post_text", side_effect=OSError("channel unavailable")):
                    assert push_lane(repo, "gitlab").token == CANARY
                self.grant(until="2000-01-01")
                sent.reset_mock()
                with patch("teatree.forge_identity.ladder.read_entry", return_value=""):
                    refused = push_branch(repo=repo)
                assert not refused.ok
                assert "missing or malformed" in refused.detail
                sent.assert_not_called()
                with patch.dict("os.environ", {"FACTORY_ROLE": ""}):
                    legacy = push_branch(repo=repo)
                assert "active exception" not in legacy.detail
                assert sent.call_args.kwargs["env"]["GITLAB_TOKEN"] == CANARY + "-bot"
                assert "FACTORY_GITLAB_PUSH_TOKEN" not in sent.call_args.kwargs["env"]

    @pytest.mark.usefixtures("write_log_channel")
    def test_user_push_posts_one_channel_audit_and_no_direct_message(self) -> None:
        backend = Mock(user_token="")
        backend.post_message.return_value = {"ok": True, "ts": "1.0"}
        with (
            patch("teatree.utils.repo_argument.git_read", return_value=f"https://gitlab.com/{PRODUCT}.git"),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
            patch("teatree.forge_identity.lanes.current_session_id", return_value="push-run"),
            patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=backend),
            patch("teatree.core.notify.notify_user") as dm,
            self.assertLogs("teatree.forge_identity.lanes", "INFO") as logs,
        ):
            lane = push_lane("/fixture", "gitlab")
        assert lane.token == CANARY
        line = (
            f"git_push on {PRODUCT} as operator "
            f"(user_fallback fp:{fingerprint(CANARY)}, until {self.until}) · run push-run"
        )
        assert backend.method_calls == [call.post_message(channel=WriteLimits.current().log_destination, text=line)]
        assert len(logs.output) == 1
        assert logs.records[0].getMessage() == line
        assert re.search(r"\(user_fallback fp:[0-9a-f]{8}, until", logs.records[0].getMessage())
        assert CANARY not in line
        dm.assert_not_called()


@patch.dict("os.environ", {"FACTORY_ROLE": "worker"})
class TestTheAdminFallbackPushOpensTheMergeRequest(IdentityCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(
            declaring(
                [
                    entry("example", PRODUCT),
                    entry(
                        "product", "example-group/example-product", product_workflow=True, actions=list(RULED_ACTIONS)
                    ),
                ]
            )
        )

    def _push_as_admin(self, project: str) -> Mock:
        self.grant(repo=FACTORY)
        with tempfile.TemporaryDirectory() as directory:
            repo = make_git_repo(Path(directory) / "checkout")
            base = run_git(repo, "rev-parse", "HEAD")
            run_git(repo, "checkout", "-q", "-b", "feature")
            (repo / "work.txt").write_text("a project change\n")
            run_git(repo, "add", "work.txt")
            run_git(repo, "commit", "-qm", "feat: change the project")
            run_git(repo, "remote", "add", "origin", f"https://gitlab.com/{project}.git")

            def transport(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                if "--symref" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, f"ref: refs/heads/main\tHEAD\n{base}\tHEAD\n", "")
                if "ls-remote" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, f"{base}\trefs/heads/main\n", "")
                return subprocess.CompletedProcess(cmd, 128, "", "stopped before the network")

            routed = ForgeTokenResolution("gitlab_token", "t3-teatree", ForgeTokenState.TOKEN, token=CANARY + "-bot")
            with (
                patch("teatree.core.forge_push.resolve_repo_token", return_value=routed),
                patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
                patch("teatree.utils.secrets.read_pass", return_value=CANARY),
                patch("teatree.forge_writes.log_line.post_text", return_value=True),
                patch("teatree.core.push.new_commit_gate.remote_holdings", return_value=LISTED),
                patch("teatree.utils.git_forge.run_bounded_group", side_effect=transport) as sent,
            ):
                push_branch(repo=repo)
        assert sent.call_args.kwargs["env"]["FACTORY_GITLAB_PUSH_TOKEN"] == CANARY
        grant = ForgeWrite.objects.get(kind="capability_grant")
        assert (grant.project_path, grant.account, grant.identity_kind) == (project, "operator", "user_fallback")
        assert json.loads(grant.reason)["action"] == "git_push"
        return sent

    def test_a_push_the_bot_may_not_make_goes_out_as_the_database_admin_and_a_plain_push_opens_no_mr(self) -> None:
        argv = self._push_as_admin(PRODUCT).call_args.args[0]

        assert [word for word in argv if word.startswith(("-o", "--push-option"))] == []

    def test_a_product_repository_plain_push_lane_carries_no_push_option(self) -> None:
        product = "example-group/example-product"
        self.grant(repo=FACTORY)
        with (
            patch("teatree.utils.repo_argument.git_read", return_value=f"https://gitlab.com/{product}.git"),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            lane = push_lane("/fixture", "gitlab")

        assert "user_fallback" in lane.detail
        assert lane.push_options == ()


_SHIP_BRANCH = "factory/2121-ship"
_NO_SETTLED_REQUEST = MagicMock(**{"fetch_settled_pr_url_for_branch.return_value": ""})
_ADMIN = "operator:016da3a3-b267-4d70-af2d-500d59ec393f"
_RECORDS_OPTIONS = """#!/bin/sh
i=0
while [ "$i" -lt "${{GIT_PUSH_OPTION_COUNT:-0}}" ]; do
  eval "option=\\$GIT_PUSH_OPTION_$i"
  printf '%s\\n' "$option" >> {options}
  i=$((i + 1))
done
exit 0
"""


@patch.dict("os.environ", {"FACTORY_ROLE": "worker"})
class TestTheShipPushOpensItsMergeRequestOnlyWhenItsChecksPass(IdentityCase):
    @pytest.fixture(autouse=True)
    def _ruled_forge(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ruled = build_forge(tmp_path)
        route_worker_pushes(self.ruled, tmp_path, monkeypatch)
        self.received = tmp_path / "received-push-options"
        hook = self.ruled.remote / "hooks" / "pre-receive"
        hook.write_text(_RECORDS_OPTIONS.format(options=self.received), encoding="utf-8")
        hook.chmod(0o755)
        self.ruled.git("config", "receive.advertisePushOptions", "true", cwd=self.ruled.remote)
        self.ruled.checkout_new(_SHIP_BRANCH)
        self.ruled.commit("src/b.py", "b = 2\n", "fix: change b")

    def _lane_options(self, opens: str = _SHIP_BRANCH, open_request: str | None = "") -> tuple[str, ...]:
        self.grant(repo=FACTORY)
        with (
            patch("teatree.core.forge_pr_probe._open_pr_url", return_value=open_request),
            patch("teatree.core.push.opening_commit.code_host_for_repo_from_overlay", return_value=_NO_SETTLED_REQUEST),
            patch("teatree.utils.repo_argument.git_read", return_value=f"https://gitlab.com/{RULED}.git"),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            lane = push_lane(self.ruled.clone, "gitlab", "origin", opens)
        assert "user_fallback" in lane.detail
        return lane.push_options

    def _pushed_with(self, options: tuple[str, ...]) -> list[str]:
        self.ruled.git("push", "-q", *(f"--push-option={option}" for option in options), "origin", _SHIP_BRANCH)
        return self.received.read_text(encoding="utf-8").splitlines() if self.received.exists() else []

    def test_a_product_repository_ship_push_whose_checks_pass_opens_its_merge_request_with_the_checked_text(
        self,
    ) -> None:
        received = self._pushed_with(self._lane_options())

        assert received[:3] == [
            "merge_request.create",
            "merge_request.target=master",
            "merge_request.title=fix: change b",
        ]
        [description] = [option for option in received if option.startswith("merge_request.description=")]
        assert "\\n" in description

    def test_a_ship_push_held_for_a_ci_definition_change_opens_nothing(self) -> None:
        self.ruled.commit(CI_FILE, "stages: [deploy]\n")

        assert self._pushed_with(self._lane_options()) == []

    def test_a_ship_push_to_a_repository_without_the_open_mr_action_opens_nothing(self) -> None:
        held = [action for action in RULED_ACTIONS if action != "open_mr"]
        with declaring([entry("product", RULED, product_workflow=True, actions=held)]):
            options = self._lane_options()

        assert self._pushed_with(options) == []

    def _held_for_its_ci_definition(self) -> DeferredQuestion:
        ticket = _started(2121, state=Ticket.State.TESTED)
        Worktree.objects.create(
            ticket=ticket,
            overlay=_OVERLAY,
            repo_path="example-product",
            branch=_SHIP_BRANCH,
            extra={"worktree_path": str(self.ruled.clone)},
        )
        sha = self.ruled.commit(CI_FILE, "stages: [deploy]\n")
        clone = str(self.ruled.clone)
        findings = ci_definition.findings_of(clone, sha)
        ci_definition.record(ticket, path=clone, branch=_SHIP_BRANCH, sha=sha, findings=findings)
        [card] = DeferredQuestion.objects.filter(dedupe_marker__startswith=ci_definition.CI_PREFIX)
        self.ticket = ticket
        return card

    def test_a_ship_push_of_an_approved_ci_definition_change_opens_its_merge_request(self) -> None:
        card = self._held_for_its_ci_definition()
        answered = card.apply_answer(ci_definition.APPROVE, resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
        DeferredQuestionAudit.objects.create(
            question=answered, action="answered", answer_text=ci_definition.APPROVE, resolver_id=_ADMIN
        )
        ci_definition.release(Ticket.objects.get(pk=self.ticket.pk), _SHIP_BRANCH, stale_cards=False)
        record_ship_checks(self.ticket, self.ruled.commit("src/c.py", "c = 3\n", "fix: change c"))

        # `git remote get-url` answers the local bare repository `insteadOf` points at, not the configured address.
        with (
            patch("teatree.utils.git.remote_url", return_value=RULED_URL),
            patch("teatree.core.worktree.branch_owner.remote_url", return_value=RULED_URL),
            patch("teatree.core.gates.rubric_gate.read_ticket_issue", side_effect=IssueUnreadableError("no forge")),
        ):
            options = self._lane_options()
        received = self._pushed_with(options)

        assert received[:2] == ["merge_request.create", "merge_request.target=master"]

    def test_a_ship_push_whose_ci_definition_card_a_person_who_is_no_admin_approved_opens_nothing(self) -> None:
        card = self._held_for_its_ci_definition()
        answered = card.apply_answer(ci_definition.APPROVE, resolved_via=DeferredQuestion.ResolvedVia.PERSON)
        DeferredQuestionAudit.objects.create(
            question=answered, action="answered", answer_text=ci_definition.APPROVE, resolver_id=_ADMIN
        )
        ci_definition.release(Ticket.objects.get(pk=self.ticket.pk), _SHIP_BRANCH, stale_cards=False)
        self.ruled.commit("src/c.py", "c = 3\n", "fix: change c")

        with (
            patch("teatree.utils.git.remote_url", return_value=RULED_URL),
            patch("teatree.core.worktree.branch_owner.remote_url", return_value=RULED_URL),
        ):
            options = self._lane_options()
            with patch("teatree.core.forge_pr_probe._open_pr_url", return_value=""):
                opening = new_merge_request(str(self.ruled.clone), _SHIP_BRANCH)

        assert self._pushed_with(options) == []
        assert opening.withheld is not None
        assert opening.withheld[0] == CI_DEFINITION_PR_SKIP

    def test_a_push_that_is_not_the_ship_push_opens_nothing(self) -> None:
        assert self._pushed_with(self._lane_options(opens="")) == []

    def test_a_ship_push_of_a_branch_whose_merge_request_is_open_sends_no_merge_request_option(self) -> None:
        open_request = f"https://gitlab.com/{RULED}/-/merge_requests/7"

        assert self._pushed_with(self._lane_options(open_request=open_request)) == []

    def test_a_ship_push_whose_open_merge_request_cannot_be_read_sends_no_merge_request_option(self) -> None:
        assert self._pushed_with(self._lane_options(open_request=None)) == []


def test_the_admin_fallback_and_its_push_option_each_have_one_home() -> None:
    source = Path(teatree.__file__).parent
    builders: set[str] = set()
    namers: set[str] = set()
    for path in source.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        relative = path.relative_to(source).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "merge_request.create" in node.value:
                namers.add(relative)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "Identity"
                and node.args
                and ast.unparse(node.args[0]) == "Kind.USER_FALLBACK"
            ):
                builders.add(relative)
    assert builders == {"forge_identity/ladder.py"}
    assert namers == {"hooks/push_options.py"}
