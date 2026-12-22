"""A branch an earlier namespace named is pushed while the forge confirms it the source of its ticket's open request."""

import ast
import subprocess
from collections.abc import Iterator
from functools import partial
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.agent_sandbox import push_gates
from teatree.agent_sandbox.git_guard import guarded_command
from teatree.config.repos_row import RowRead
from teatree.core.forge_push import PushOutcome, push_branch
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import PushFailure
from teatree.core.models import PullRequest, Ticket
from teatree.hooks import push_proof
from teatree.started_tickets import factory_branch, push_job, push_seam
from teatree.utils.git_containment import keying, mirror
from teatree.utils.git_containment.gated_write import SlotJudge
from teatree.utils.git_forge import ForgeAddress, ForgeGit
from tests._approval_fakes import no_head_is_held
from tests._carried_forge_kit import (
    ADDRESS,
    CARRIED,
    FORGE_HOST,
    OTHER_HOST,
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
from tests._control_plane import enter_control_plane
from tests._declared_repos import current_row
from tests._forge_rules_git_kit import RULED_URL
from tests._git_repo import make_git_repo
from tests._stranded_fixtures import OpenMergeRequest
from tests.teatree_started_tickets.test_started_tickets import _started

_OUTSIDE_THE_NAMESPACE = f"refs/heads/{CARRIED} is not refs/heads/ac/<name>"
_GATE_REFUSED = f"the writer rules refused the push: {SLUG}"
_MUTABLE = (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp, ast.SetComp)


@pytest.mark.usefixtures("self_reviewed_ship_head")
class TestABranchCarriedFromAnEarlierNamespace(TestCase):
    @pytest.fixture(autouse=True)
    def _build_forge(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        self.forge, self.guard = carried_forge(tmp_path, monkeypatch)
        no_head_is_held(monkeypatch)
        with ForgeFake().served() as fake:
            self.fake = fake
            yield

    def setUp(self) -> None:
        super().setUp()
        self.row = carried_row(self.forge)
        self.ticket = self.row.ticket

    def _pushed(self, *, force_with_lease: bool = False, replaces: str = "") -> PushOutcome:
        return push_branch(
            repo=str(self.forge.clone), branch=CARRIED, force_with_lease=force_with_lease, replaces=replaces
        )

    def _by_hand(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.guard), "push", "origin", f"HEAD:refs/heads/{CARRIED}"],
            cwd=self.forge.clone,
            capture_output=True,
            text=True,
            check=False,
        )

    def _proofs(self) -> list[Path]:
        return list((self.forge.home / push_proof.PROOF_DIRECTORY).glob("*"))

    def _refused(self, outcome: PushOutcome, before: str, reason: str = _OUTSIDE_THE_NAMESPACE) -> None:
        assert not outcome.ok
        assert reason in outcome.detail, outcome.detail
        assert self.forge.remote_state() == before

    def _refused_by_hand(self, before: str, reason: str = _OUTSIDE_THE_NAMESPACE) -> None:
        refused = self._by_hand()
        assert refused.returncode != 0
        assert reason in refused.stderr, refused.stderr
        assert self.forge.remote_state() == before

    def test_publish_fast_forwards_the_source_branch_of_the_tickets_open_request(self) -> None:
        record_request(self.ticket)
        head = self.forge.git("rev-parse", "HEAD")
        printed = StringIO()

        with OpenMergeRequest(head).served():
            call_command("started_tickets", "publish", str(self.ticket.pk), stdout=printed)

        assert f"pushed {CARRIED} {head}" in printed.getvalue()
        assert self.forge.git("rev-parse", f"refs/heads/{CARRIED}", cwd=self.forge.remote) == head

    def test_publish_pushes_the_branch_of_a_request_the_forge_no_longer_has_under_the_factory_name(self) -> None:
        record_request(self.ticket)
        self.fake.answers = ForgeAnswers(request_status=404)
        head = self.forge.git("rev-parse", "HEAD")
        before = self.forge.git("rev-parse", f"refs/heads/{CARRIED}", cwd=self.forge.remote)
        printed = StringIO()

        with OpenMergeRequest(head).served():
            call_command("started_tickets", "publish", str(self.ticket.pk), stdout=printed)

        renamed = self.forge.git("branch", "--show-current")
        assert renamed.startswith("ac/2130-"), printed.getvalue()
        assert self.forge.git("rev-parse", f"refs/heads/{renamed}", cwd=self.forge.remote) == head
        assert self.forge.git("rev-parse", f"refs/heads/{CARRIED}", cwd=self.forge.remote) == before

    def test_one_push_reads_the_forge_once_for_its_gate_and_its_proof(self) -> None:
        record_request(self.ticket)

        assert self._pushed().ok
        assert len([path for path in self.fake.asked if "/repository/branches/" in path]) == 1

    def test_a_remote_spelled_otherwise_carries_the_branch_under_the_guards_own_key(self) -> None:
        self.forge.git("remote", "set-url", "origin", "https://gitlab.com/Example-Group/Example-Product")
        record_request(self.ticket)
        head = self.forge.git("rev-parse", "HEAD")

        outcome = self._pushed()

        assert outcome.ok, outcome.detail
        assert self.forge.git("rev-parse", f"refs/heads/{CARRIED}", cwd=self.forge.remote) == head

    def test_a_forge_client_spelled_with_its_https_port_carries_the_branch(self) -> None:
        self.fake.client_host = f"{FORGE_HOST}:443"
        record_request(self.ticket)
        head = self.forge.git("rev-parse", "HEAD")

        outcome = self._pushed()

        assert outcome.ok, outcome.detail
        assert self.forge.git("rev-parse", f"refs/heads/{CARRIED}", cwd=self.forge.remote) == head

    def test_the_branch_of_a_project_the_rules_do_not_govern_asks_the_forge_nothing(self) -> None:
        self.forge.git("remote", "set-url", "origin", "https://gitlab.com/example-group/side-project.git")
        record_request(self.ticket, url="https://gitlab.com/example-group/side-project/-/merge_requests/68")

        outcome = self._pushed()

        assert outcome.ok, outcome.detail
        assert not [path for path in self.fake.asked if path.endswith("/merge_requests/68")]

    def test_an_up_to_date_push_of_the_carried_branch_lands_as_a_no_op(self) -> None:
        record_request(self.ticket)
        assert self._pushed().ok
        before = self.forge.remote_state()

        outcome = self._pushed()

        assert outcome.ok, outcome.detail
        assert self.forge.remote_state() == before

    def test_the_branch_of_a_closed_request_is_refused(self) -> None:
        record_request(self.ticket, state=PullRequest.State.CLOSED)
        before = self.forge.remote_state()

        self._refused(self._pushed(), before, "no live author row")

    def test_the_branch_of_a_request_another_ticket_holds_is_refused(self) -> None:
        record_request(self.ticket, holder=_started(2131, state=Ticket.State.PR_OPENED))
        before = self.forge.remote_state()

        self._refused(self._pushed(), before, "no live author row")

    def test_a_request_recorded_in_another_project_or_on_another_host_is_refused_for_the_same_branch(self) -> None:
        before = self.forge.remote_state()
        for url in (
            "https://gitlab.com/example-group/other-product/-/merge_requests/68",
            f"https://{OTHER_HOST}/{SLUG}/-/merge_requests/68",
        ):
            with self.subTest(url):
                record_request(self.ticket, url=url)
                self._refused(self._pushed(), before)

    def test_the_forge_must_confirm_the_recorded_request_open_from_this_branch_of_this_project(self) -> None:
        record_request(self.ticket)
        before = self.forge.remote_state()
        unconfirmed = {
            "closed on the forge": ForgeAnswers(state="closed"),
            "sourced from another branch": ForgeAnswers(source_branch="factory/2130-another"),
            "sourced from another project": ForgeAnswers(source_project_id=PROJECT_ID + 1),
            "targeting another project": ForgeAnswers(target_project_id=PROJECT_ID + 1),
            "the project's default branch": ForgeAnswers(default_branch=CARRIED),
            "listed as the default branch": ForgeAnswers(listed_default=True),
            "a protected branch": ForgeAnswers(protected=True),
            "written by someone else": ForgeAnswers(author="a-colleague"),
        }

        for case, answers in unconfirmed.items():
            with self.subTest(case):
                self.fake.answers = answers
                self._refused(self._pushed(), before, "could not confirm")

    def test_missing_authorship_and_unavailable_forge_reads_wait(self) -> None:
        record_request(self.ticket)
        before = self.forge.remote_state()
        for answers in (ForgeAnswers(author=""), ForgeAnswers(user_unreadable=True), ForgeAnswers(unreadable=True)):
            with self.subTest(answers):
                self.fake.answers = answers
                outcome = self._pushed()
                assert outcome.failure == PushFailure.UNVERIFIABLE
                self._refused(outcome, before, "could not confirm")

    def test_a_forge_read_that_raises_refuses_the_push_with_a_reason(self) -> None:
        record_request(self.ticket)
        before = self.forge.remote_state()

        for error in (TypeError("an answer of another shape"), KeyError("id")):
            with (
                self.subTest(type(error).__name__),
                patch("teatree.core.backend_factory.code_host_for_repo_from_overlay", side_effect=error),
            ):
                self._refused(self._pushed(), before, str(error))
        with self.subTest("an overlay that is not installed"), overlay_not_installed():
            self._refused(self._pushed(), before, "no forge client")

    def test_a_symlink_to_the_registered_checkout_can_push_the_recorded_branch(self) -> None:
        record_request(self.ticket)
        alias = self.forge.root / "linked-checkout"
        alias.symlink_to(self.forge.clone, target_is_directory=True)

        outcome = push_branch(repo=alias, branch=CARRIED)

        assert outcome.ok, outcome.detail

    def test_a_project_read_failure_reaches_the_push_job_as_retryable(self) -> None:
        record_request(self.ticket)
        self.fake.answers = ForgeAnswers(project_found=False)
        before = self.forge.remote_state()

        outcome = self._pushed()

        assert outcome.failure == PushFailure.UNVERIFIABLE
        self._refused(outcome, before, "no project")

    def test_an_unavailable_remote_tip_reports_which_branch_could_not_be_listed(self) -> None:
        record_request(self.ticket)
        self.forge.remote.rename(self.forge.root / "offline.git")

        path = str(self.forge.clone)
        outcome = push_seam.push_verdict(path, forge=ForgeGit(path), branch=BranchRef(CARRIED))

        assert outcome.failure == PushFailure.UNVERIFIABLE
        assert CARRIED in outcome.detail
        assert "could not be listed" in outcome.detail

    def test_a_branch_deleted_after_the_guard_returns_stays_deleted(self) -> None:
        ref = f"refs/heads/{CARRIED}"
        head = self.forge.git("rev-parse", "HEAD")
        push_proof.mint_carried(self.forge.home, address=ADDRESS, ref=ref, sha=head)
        row = RowRead(current_row(), readable=True)
        deployment = self.forge.deployment()._replace(declarations=lambda _env: row)
        args = ["-C", str(self.forge.clone), "push", "origin", f"HEAD:{ref}"]
        command, env = guarded_command(args, self.forge.env, deployment=deployment)

        self.forge.git("update-ref", "-d", ref, cwd=self.forge.remote)
        result = subprocess.run(command, env=env, capture_output=True, text=True, check=False)

        assert ref not in self.forge.remote_state()
        assert result.returncode != 0

    def test_a_forge_client_on_another_host_than_the_push_confirms_nothing(self) -> None:
        record_request(self.ticket)
        self.fake.client_host = OTHER_HOST
        before = self.forge.remote_state()

        self._refused(self._pushed(), before, "the forge client reads")
        assert not self._proofs()

    def test_only_an_address_that_names_the_project_carries_the_branch(self) -> None:
        record_request(self.ticket)
        name = f"{FORGE_HOST}/{SLUG}"

        assert factory_branch.carried_address(self.row, ForgeAddress.from_url(RULED_URL)) == ADDRESS
        for address in (ForgeAddress(url="", name=name), ForgeAddress(url="not-an-address", name=name)):
            with self.subTest(address.url):
                assert factory_branch.carried_address(self.row, address) == ""

    def test_a_branch_name_kept_for_default_branches_is_never_carried(self) -> None:
        record_request(self.ticket)
        self.ticket.merge_extra(merge_into_dicts={"pr_url_by_branch": {"develop": REQUEST}})
        address = ForgeAddress.from_url(RULED_URL)

        for name, carried in ((CARRIED, ADDRESS), ("develop", "")):
            with self.subTest(name):
                self.fake.answers = ForgeAnswers(source_branch=name)
                self.row.branch = name
                assert factory_branch.carried_address(self.row, address) == carried

    def test_a_forced_push_of_the_carried_branch_is_refused(self) -> None:
        record_request(self.ticket)
        self.forge.git("reset", "-q", "--hard", "HEAD~1")
        self.forge.git("commit", "-q", "--amend", "-m", "rewritten")
        before = self.forge.remote_state()

        self._refused(self._pushed(force_with_lease=True), before, _GATE_REFUSED)

    def test_any_lease_keeps_the_branch_in_the_namespace(self) -> None:
        record_request(self.ticket)
        tip = self.forge.git("rev-parse", f"refs/heads/{CARRIED}", cwd=self.forge.remote)
        before = self.forge.remote_state()

        for case, outcome in (
            ("a bare lease", lambda: self._pushed(force_with_lease=True)),
            ("a lease naming the remote's tip", lambda: self._pushed(replaces=tip)),
        ):
            with self.subTest(case):
                self._refused(outcome(), before)
                assert not self._proofs()

    def test_a_tracking_ref_behind_a_diverged_remote_does_not_carry_the_branch(self) -> None:
        record_request(self.ticket)
        parent = self.forge.git("rev-parse", "HEAD~1")
        sibling = self.forge.git("commit-tree", "HEAD^{tree}", "-p", parent, "-m", "pushed from elsewhere")
        self.forge.git("push", "-q", "--force", "origin", f"{sibling}:refs/heads/{CARRIED}")
        self.forge.git("update-ref", f"refs/remotes/origin/{CARRIED}", parent)
        before = self.forge.remote_state()

        plain = self._pushed()
        self._refused(plain, before, "fast-forward")
        assert plain.failure is PushFailure.NON_FAST_FORWARD
        self._refused(self._pushed(replaces=sibling), before, _GATE_REFUSED)
        assert not self._proofs()

    def test_a_lease_other_than_the_remotes_tip_does_not_carry_the_branch(self) -> None:
        record_request(self.ticket)
        before = self.forge.remote_state()

        self._refused(self._pushed(replaces=self.forge.git("rev-parse", "HEAD~2")), before, _GATE_REFUSED)

    def test_stranded_push_merges_a_diverged_carried_branch_and_retries_under_its_name(self) -> None:
        record_request(self.ticket)
        head = self.forge.git("rev-parse", "HEAD")
        parent = self.forge.git("rev-parse", "HEAD~1")
        sibling = self.forge.git("commit-tree", "HEAD~1^{tree}", "-p", parent, "-m", "pushed from elsewhere")
        ref = f"refs/heads/{CARRIED}"
        self.forge.git("push", "-q", "origin", f"{sibling}:{ref}")

        request = push_job.Request(path=str(self.forge.clone), branch=CARRIED, sha=head)
        [pushed] = push_job.push_now(self.ticket.pk, [request])["pushes"]

        assert pushed["landed"], pushed
        assert pushed["branch"] == CARRIED
        assert self.forge.git("rev-list", "--parents", "-1", ref, cwd=self.forge.remote).split()[1:] == [head, sibling]

    def test_worker_merges_the_carried_tip_from_the_judged_project_with_split_remotes(self) -> None:
        record_request(self.ticket)
        head = self.forge.git("rev-parse", "HEAD")
        parent = self.forge.git("rev-parse", "HEAD~1")
        tree = "HEAD~1^{tree}"
        pushed_tip = self.forge.git("commit-tree", tree, "-p", parent, "-m", "only in push")
        fetch_tip = self.forge.git("commit-tree", tree, "-p", parent, "-m", "only in fetch")
        ref = f"refs/heads/{CARRIED}"
        other = make_git_repo(self.forge.root / "fetch.git", bare=True, initial_commit=False)
        fetch_url = "https://gitlab.com/example-group/fetch-product.git"
        self.forge.git("push", "-q", "origin", f"{pushed_tip}:{ref}")
        self.forge.git("push", "-q", str(other), f"{fetch_tip}:{ref}")
        self.forge.git("remote", "set-url", "origin", fetch_url)
        self.forge.global_config.write_text(
            f'[remote "origin"]\n\tpushurl = {RULED_URL}\n'
            f'[url "file://{self.forge.remote}"]\n\tinsteadOf = {RULED_URL}\n'
            f'[url "file://{other}"]\n\tinsteadOf = {fetch_url}\n',
            encoding="utf-8",
        )

        request = push_job.Request(path=str(self.forge.clone), branch=CARRIED, sha=head)
        with pytest.MonkeyPatch.context() as monkeypatch:
            enter_control_plane(monkeypatch)
            monkeypatch.setenv(keying.CWD_ROOT_SETTING, str(self.forge.clone))
            monkeypatch.setattr(mirror, "SETTINGS", (*mirror.SETTINGS, ("protocol.file.allow", "always")))
            monkeypatch.setattr(SlotJudge, "judge", lambda _repo, _verb, _message: "")
            monkeypatch.setattr(push_gates, "TRUSTED_GATES", ())
            monkeypatch.setattr(push_gates, "_hooks_in_a_slot", lambda _pushed: push_gates.PASSED)
            [pushed] = push_job.push_now(self.ticket.pk, [request])["pushes"]

        parents = self.forge.git("rev-list", "--parents", "-1", ref).split()[1:]
        assert parents == [head, pushed_tip], pushed
        assert pushed["landed"], pushed
        assert self.forge.git("rev-parse", ref, cwd=self.forge.remote) == self.forge.git("rev-parse", ref)
        assert self.forge.git("rev-parse", ref, cwd=other) == fetch_tip

    def test_a_fast_forward_of_the_remotes_tip_is_carried_whatever_the_tracking_ref_says(self) -> None:
        record_request(self.ticket)
        self.forge.git("update-ref", "-d", f"refs/remotes/origin/{CARRIED}")
        head = self.forge.git("rev-parse", "HEAD")

        outcome = self._pushed()

        assert outcome.ok, outcome.detail
        assert self.forge.git("rev-parse", f"refs/heads/{CARRIED}", cwd=self.forge.remote) == head

    def test_a_carried_branch_the_remote_no_longer_holds_is_not_created(self) -> None:
        record_request(self.ticket)
        self.forge.git("update-ref", "-d", f"refs/heads/{CARRIED}", cwd=self.forge.remote)
        before = self.forge.remote_state()

        self._refused(self._pushed(), before, "no listed tip")

    def test_the_same_push_made_by_hand_is_refused(self) -> None:
        record_request(self.ticket)

        self._refused_by_hand(self.forge.remote_state())

    def test_by_hand_only_a_carried_proof_for_this_project_ref_and_commit_lifts_the_namespace(self) -> None:
        home, head, ref = self.forge.home, self.forge.git("rev-parse", "HEAD"), f"refs/heads/{CARRIED}"
        before = self.forge.remote_state()
        carried = partial(push_proof.mint_carried, home, address=ADDRESS, ref=ref, sha=head)
        proofs = {
            "a CI definition proof": partial(push_proof.mint, home, ref=ref, sha=head, ci_skip=False),
            "a carried proof of another project": partial(carried, address=f"{FORGE_HOST}/example-group/other-product"),
            "a carried proof of another host": partial(carried, address=f"{OTHER_HOST}/{SLUG}"),
            "a carried proof of another branch": partial(carried, ref="refs/heads/factory/2130-another"),
            "a carried proof of another commit": partial(carried, sha=self.forge.git("rev-parse", "HEAD~1")),
        }

        for case, mint in proofs.items():
            with self.subTest(case):
                mint()
                self._refused_by_hand(before)

        carried()
        landed = self._by_hand()
        assert landed.returncode == 0, landed.stderr
        assert self.forge.git("rev-parse", ref, cwd=self.forge.remote) == head

    def test_by_hand_a_carried_proof_never_creates_the_branch(self) -> None:
        home, head, ref = self.forge.home, self.forge.git("rev-parse", "HEAD"), f"refs/heads/{CARRIED}"
        self.forge.git("update-ref", "-d", ref, cwd=self.forge.remote)
        push_proof.mint_carried(home, address=ADDRESS, ref=ref, sha=head)

        self._refused_by_hand(self.forge.remote_state())

    def test_by_hand_a_carried_proof_never_lands_on_the_remotes_default_branch(self) -> None:
        home, head, ref = self.forge.home, self.forge.git("rev-parse", "HEAD"), f"refs/heads/{CARRIED}"
        self.forge.git("symbolic-ref", "HEAD", ref, cwd=self.forge.remote)
        push_proof.mint_carried(home, address=ADDRESS, ref=ref, sha=head)

        self._refused_by_hand(self.forge.remote_state(), "is a default branch")


def test_the_gate_hands_its_forge_read_to_the_look_only_on_its_verdict() -> None:
    tree = ast.parse(Path(push_seam.__file__).read_text(encoding="utf-8"))
    kept = {
        ast.unparse(node.target if isinstance(node, ast.AnnAssign) else node.targets[0])
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign) and isinstance(node.value, _MUTABLE)
    }

    assert kept == {"__all__"}
