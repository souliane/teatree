"""`t3 teatree admin_approve`: a hand session approves a merge request as an admin, for one exact commit."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from io import StringIO
from unittest.mock import patch

import httpx
import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.gates.privacy_gate import PrivacyGateResult
from teatree.core.models import (
    Mode,
    ModeOverride,
    OnBehalfApproval,
    OnBehalfAudit,
    ReviewVerdict,
    Session,
    Task,
    Ticket,
)
from teatree.core.session_identity import runner_identity_env
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.forge_writer.owner_request import Verb
from teatree.forge_writer.venue import SOCKET_SETTING
from teatree.ops.models import AgentRunProvenance, Operator
from teatree.ops.models.operator import OperatorRole
from teatree.utils.agent_spawn_marker import DISPATCHED_AGENT_ENV
from tests._fake_gitlab_merge_request import HEAD, FakeMergeRequest
from tests._forge_writer_kit import Seen
from tests._owner_verb_kit import (
    BOT,
    FACTORY,
    OWNER,
    CountingForge,
    cold_review,
    issued_clear,
    post_verb,
    receipt_keys,
    request,
    writer_with_owner_pool,
)
from tests._second_opinion_kit import ALLOW, FakeForge, second_opinion_allows
from tests._source_activity_kit import declare_factory_logins

_IID = 593
_URL = f"https://gitlab.com/{FACTORY}/-/merge_requests/{_IID}"
_TARGET = f"{FACTORY}!{_IID}"
_GITHUB_URL = f"https://github.com/acme/widget/pull/{_IID}"
_ELSEWHERE = "e" * 40
_COLLEAGUE = "a-colleague"
_NO_WRITER = "/nonexistent/forge-writer.sock"


def _admin_approve(sha: str = HEAD, admin: str = OWNER, url: str = _URL) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    code = 0
    options = ["--sha", sha, *(["--admin", admin] if admin else [])]
    try:
        call_command("admin_approve", url, *options, stdout=out, stderr=err)
    except SystemExit as stopped:
        code = int(stopped.code or 0)
    return code, out.getvalue(), err.getvalue()


@contextmanager
def _writer(forge: CountingForge) -> Generator[tuple[str, Seen]]:
    with writer_with_owner_pool(forge) as (socket, seen), patch.dict(os.environ, {SOCKET_SETTING: socket}):
        yield socket, seen


def _approve_rows(seen: Seen) -> list[tuple[str, str | None]]:
    return [(row.status, row.head_sha) for row in seen.recorded if row.kind == "approve"]


REFUSED = {
    "an older sha": ({"sha": _ELSEWHERE}, "is not the live head"),
    "a short sha": ({"sha": HEAD[:8]}, "full 40-hex"),
    "a person who is not an admin": ({"admin": _COLLEAGUE}, f"{_COLLEAGUE} is not an active admin"),
    "an admin who does not hold the merge pool": ({"admin": "other-admin"}, "is not the owner"),
    "a draft merge request": ({"merge_request": {"draft": True}}, "is not open"),
    "a closed merge request": ({"merge_request": {"state": "closed"}}, "is not open"),
    "the author as the admin": ({"merge_request": {"author": OWNER}}, "is the author"),
    "a dispatched agent": ({"environment": {DISPATCHED_AGENT_ENV: "1"}}, "a dispatched agent may not"),
    "the factory loop": ({"environment": runner_identity_env(os.getpid())}, "the factory loop may not"),
    "a merge request a person wrote": ({"merge_request": {"author": _COLLEAGUE}}, "not a factory-authored"),
    "a url that is no merge request": ({"url": f"https://gitlab.com/{FACTORY}"}, "not a GitLab merge request URL"),
    "a pull request on another forge": ({"url": _GITHUB_URL}, "not a GitLab merge request URL"),
}


class _AdminCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.forge_identity.users.ConfiguredOperators.resolve", return_value=OWNER))
        self.enterContext(receipt_keys())
        self.enterContext(second_opinion_allows())
        self.enterContext(
            patch(
                "teatree.approvals.operator_identity.scan_outbound_text",
                lambda **kw: PrivacyGateResult(target_repo=kw["target_repo"], is_public=False),
            )
        )
        self.enterContext(patch.dict(os.environ, {DISPATCHED_AGENT_ENV: ""}))
        declare_factory_logins(self, {"gitlab.com": [BOT]})
        Mode.objects.update_or_create(name="afk", defaults={"entries": {}, "allowed_actions": []})
        ModeOverride.objects.set_override("afk", reason="the posture a hand session meets away from the owner")
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle=OWNER, role=OperatorRole.ADMIN, holds_merge_pool=True, slack_id="U-1")
        cold_review(_IID)
        issued_clear(_IID)

    def assert_nothing_was_written(self, forge: CountingForge, seen: Seen) -> None:
        assert forge.writes == []
        assert _approve_rows(seen) == []
        assert not OnBehalfApproval.objects.exists()
        assert not OnBehalfAudit.objects.exists()


class TestAdminApprove(_AdminCase):
    def test_the_live_head_is_approved_for_its_full_sha_leaving_one_audit_row_and_one_approve_row(self) -> None:
        forge = CountingForge()
        with _writer(forge) as (_socket, seen):
            code, out, _err = _admin_approve()

        (approve,) = [write for write in forge.writes if write[1].endswith("/approve")]
        (audit,) = OnBehalfAudit.objects.all()
        assert code == 0
        assert HEAD[:8] in out
        assert approve[3] == {"sha": HEAD}
        assert (audit.target, audit.action, audit.approver_id) == (_TARGET, "approve", f"gitlab:{OWNER}")
        assert not OnBehalfApproval.has_unconsumed(_TARGET, "approve")
        assert _approve_rows(seen) == [("landed", HEAD)]

    @pytest.mark.usefixtures("owned_example_group")
    def test_the_second_opinion_is_given_the_head_the_forge_diff_and_the_tickets_dispatches_of_the_review(
        self,
    ) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=f"https://gitlab.com/{FACTORY}/-/issues/1")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        AgentRunProvenance.objects.create(task=task, run_token="b" * 16, brief=[])
        ReviewVerdict.objects.filter(pr_id=_IID).update(ticket=ticket)
        forge = FakeForge(diffs=[{"new_path": "a.py", "diff": "+one\n+two\n-gone\n"}], head=HEAD)
        with (
            patch("teatree.agents.one_shot.run_one_shot_strict", return_value=ALLOW) as model,
            forge.serving(),
            _writer(CountingForge()),
        ):
            code, _out, _err = _admin_approve()

        prompt = model.call_args.args[0]
        assert code == 0
        assert f"Head: {HEAD}" in prompt
        assert "Diff statistics: 1 files changed, 2 added, 1 removed:" in prompt
        assert f"Run of task {task.pk}" in prompt

    def test_a_merge_the_approval_made_possible_is_no_longer_refused_for_a_missing_non_author_approval(self) -> None:
        forge = CountingForge()
        with _writer(forge) as (socket, _seen):
            before = post_verb(socket, Verb.MERGE, request(Verb.MERGE).as_body())
            code, _out, _err = _admin_approve()
            after = post_verb(socket, Verb.MERGE, request(Verb.MERGE).as_body())

        assert code == 0
        assert "not approved by an account other than its author" in before.json()["refused"]
        assert after.status_code == 200

    def test_a_request_the_checks_refuse_writes_nothing(self) -> None:
        Operator.objects.create(gitlab_handle="other-admin", role=OperatorRole.ADMIN, slack_id="U-2")
        Operator.objects.create(gitlab_handle=_COLLEAGUE, role=OperatorRole.COLLABORATOR, slack_id="U-3")
        for name, (arranged, reason) in REFUSED.items():
            with self.subTest(name):
                fields = arranged.get("merge_request", {})
                asked = {key: value for key, value in arranged.items() if key in {"sha", "admin", "url"}}
                forge = CountingForge()
                with (
                    _writer(forge) as (_socket, seen),
                    patch.object(
                        GitLabMergeRequest, "for_url", lambda url, fields=fields: FakeMergeRequest(url, **fields)
                    ),
                    patch.dict(os.environ, arranged.get("environment", {})),
                ):
                    code, _out, err = _admin_approve(**asked)

                assert code == 1
                assert reason in err
                self.assert_nothing_was_written(forge, seen)

    def test_a_merge_request_the_forge_cannot_be_read_for_is_refused_and_writes_nothing(self) -> None:
        forge = CountingForge()
        with (
            _writer(forge) as (_socket, seen),
            patch.object(GitLabMergeRequest, "for_url", side_effect=httpx.ConnectError("no route")),
        ):
            code, _out, err = _admin_approve()

        assert code == 1
        assert "could not be read (ConnectError)" in err
        self.assert_nothing_was_written(forge, seen)

    def test_several_admins_and_none_named_is_refused_and_never_picks_the_merge_pool_holder(self) -> None:
        Operator.objects.create(gitlab_handle="other-admin", role=OperatorRole.ADMIN, slack_id="U-2")
        forge = CountingForge()
        with _writer(forge) as (_socket, seen):
            code, _out, err = _admin_approve(admin="")

        assert code == 1
        assert "--admin must name" in err
        self.assert_nothing_was_written(forge, seen)

    def test_a_merge_request_with_no_cold_review_at_the_sha_is_refused(self) -> None:
        ReviewVerdict.objects.all().delete()
        forge = CountingForge()
        with _writer(forge) as (_socket, seen):
            code, _out, err = _admin_approve()

        assert code == 1
        assert "no merge_safe cold review" in err
        self.assert_nothing_was_written(forge, seen)

    def test_a_head_that_moves_after_the_check_is_refused_by_the_writer_and_leaves_no_consent_behind(self) -> None:
        forge = CountingForge(head=_ELSEWHERE, pipeline_sha=_ELSEWHERE)
        with _writer(forge) as (_socket, seen):
            code, _out, err = _admin_approve()

        assert code == 1
        assert "is not the head" in err
        assert forge.writes == []
        assert _approve_rows(seen) == [("refused", HEAD)]
        assert not OnBehalfApproval.objects.exists()
        assert not OnBehalfAudit.objects.exists()

    def test_a_writer_that_cannot_be_reached_is_refused_and_leaves_no_consent_behind(self) -> None:
        with patch.dict(os.environ, {SOCKET_SETTING: _NO_WRITER}):
            code, _out, err = _admin_approve()

        assert code == 1
        assert "the forge writer could not be reached" in err
        assert not OnBehalfApproval.objects.exists()
        assert not OnBehalfAudit.objects.exists()
