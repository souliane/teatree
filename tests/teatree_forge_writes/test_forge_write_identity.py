"""Every write and every chosen push login leaves a ledger row that names the identity and the canonical project."""

import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.push.new_merge_request import NewMergeRequest
from teatree.deployment_mode import MODE_SETTING
from teatree.forge_identity.lanes import push_lane
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.forge_writer.venue import SOCKET_SETTING
from teatree.forge_writes.guard import ForgeWriteGuard, ForgeWriteRefusedError
from teatree.forge_writes.limits import WriteLimits
from teatree.forge_writes.request import classify
from teatree.ops.models import CapabilityFact, ForgeWrite, GitLabProject
from tests._declared_repos import declaring, entry
from tests._forge_identity_kit import CANARY, FACTORY, PRODUCT, RULED, IdentityCase
from tests._git_repo import make_git_repo, run_git
from tests._source_activity_kit import factory_logins_declared

MR_URL = "https://gitlab.com/example/product/-/merge_requests/7"
WRITER_ENV = {"FACTORY_ROLE": "worker", "FACTORY_FORGE_WRITER_SOCKET": "/tmp/fixture-writer"}


def _bot_is_developer(url: str, **_kwargs: object) -> httpx.Response:
    body: dict[str, object] = {"id": 71}
    if url.endswith("/user"):
        body = {"id": 71, "username": "factory-bot"}
    elif "members/all" in url:
        body = {"access_level": 30}
    return httpx.Response(200, json=body, request=httpx.Request("GET", url))


def _created(status: int = 201) -> Callable[..., httpx.Response]:
    return Mock(return_value=httpx.Response(status, json={"web_url": MR_URL}))


def _row() -> ForgeWrite:
    return ForgeWrite.objects.get()


class TestTheRowNamesTheIdentity(IdentityCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(declaring([entry("product", PRODUCT), entry("proj", "group/proj")]))

    def test_a_bot_write_records_bot_account_rung_one_with_the_bots_account_and_fingerprint(self) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker"}),
            patch("teatree.forge_client.pool.api.get", side_effect=_bot_is_developer),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            ForgeWriteGuard(GitLabHTTPClient(token="")).write(
                "POST", "projects/example%2Fproduct/merge_requests", {"title": "t"}, _created()
            )

        row = _row()
        assert (row.identity_kind, row.account, row.rung, row.project_path, row.status) == (
            "bot_account",
            "factory-bot",
            1,
            PRODUCT,
            "landed",
        )
        assert len(row.fingerprint) == 8

    def test_a_note_a_discussion_and_a_new_issue_record_the_bot_identity_instead_of_an_empty_one(self) -> None:
        writes = [
            ("POST", "projects/example%2Fproduct/merge_requests/7/notes", {"body": "b"}),
            ("POST", "projects/example%2Fproduct/merge_requests/7/discussions", {"body": "b"}),
            ("POST", "projects/example%2Fproduct/issues", {"title": "t"}),
        ]
        with (
            factory_logins_declared({"gitlab.com": ["factory-bot"]}),
            patch.dict("os.environ", {"FACTORY_ROLE": "worker"}),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            for method, endpoint, payload in writes:
                ForgeWriteGuard(GitLabHTTPClient(token="")).write(method, endpoint, payload, _created())

        rows = ForgeWrite.objects.order_by("pk").values_list("kind", "identity_kind", "account", "rung", "status")
        assert list(rows) == [
            (kind, "bot_account", "factory-bot", 1, "landed") for kind in ("note", "discussion", "issue_create")
        ]

    def test_a_user_lane_merge_request_write_is_held_and_never_sent_in_the_owners_name(self) -> None:
        relayed = httpx.Response(200, json={"status": 201, "body": {"web_url": MR_URL}})
        with (
            patch.dict("os.environ", WRITER_ENV),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch.object(ForgeWriterRelay, "_post", return_value=relayed) as sent,
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            pytest.raises(ForgeWriteRefusedError, match="held: the ship push of the branch opens"),
        ):
            ForgeWriteGuard(GitLabHTTPClient(token="")).write(
                "POST", "projects/example-group%2Fexample-product/merge_requests", {"title": "t"}, _created()
            )

        sent.assert_not_called()
        assert ForgeWrite.objects.filter(kind="capability_missing", project_path=RULED).count() == 1
        assert not ForgeWrite.objects.filter(identity_kind="user_fallback", status=ForgeWrite.Status.LANDED).exists()

    def test_a_write_addressed_by_a_learnt_number_records_the_canonical_path(self) -> None:
        GitLabProject.objects.learn(41, FACTORY)
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker"}),
            patch.object(GitLabHTTPClient, "get_json", return_value={"path_with_namespace": FACTORY}),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            ForgeWriteGuard(GitLabHTTPClient(token="")).write("POST", "projects/41/merge_requests", {}, _created())

        row = _row()
        assert (row.project_id, row.project_path, row.identity_kind, row.rung) == (41, FACTORY, "bot_account", 1)

    def test_a_number_nobody_learnt_is_resolved_by_one_api_read_and_learnt(self) -> None:
        with (
            patch.object(GitLabHTTPClient, "get_json", return_value={"path_with_namespace": "Group/Proj"}),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            ForgeWriteGuard(GitLabHTTPClient(token="")).write(
                "POST", "projects/77/merge_requests/5/notes", {"body": "b"}, _created()
            )

        assert (_row().project_id, _row().project_path) == (77, "group/proj")
        assert GitLabProject.objects.path_for("77") == "group/proj"

    def test_a_number_with_no_path_is_refused_with_its_reason_for_every_repository(self) -> None:
        send = _created()
        with (
            patch.object(GitLabHTTPClient, "get_json", side_effect=httpx.ReadTimeout("down")),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            pytest.raises(ForgeWriteRefusedError, match="project 99 could not be resolved to a path"),
        ):
            ForgeWriteGuard(GitLabHTTPClient(token="")).write("POST", "projects/99/merge_requests/5/notes", {}, send)

        send.assert_not_called()
        assert (_row().status, _row().project_id) == ("refused", 99)

    def test_a_refused_write_records_the_identity_that_was_chosen_for_it(self) -> None:
        send = _created()
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker"}),
            patch("teatree.forge_client.pool.api.get", side_effect=_bot_is_developer),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            patch.object(
                WriteLimits, "current", return_value=replace(WriteLimits.current(), per_item_per_hour=0, per_day=0)
            ),
            pytest.raises(ForgeWriteRefusedError),
        ):
            ForgeWriteGuard(GitLabHTTPClient(token="")).write(
                "POST", "projects/example%2Fproduct/merge_requests", {}, send
            )

        send.assert_not_called()
        assert (_row().status, _row().identity_kind, _row().rung) == ("refused", "bot_account", 1)

    @pytest.mark.usefixtures("write_log_channel")
    def test_the_channel_line_of_an_identified_write_names_the_account_and_keeps_the_fingerprint_on_the_row(
        self,
    ) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker"}),
            patch("teatree.forge_client.pool.api.get", side_effect=_bot_is_developer),
            patch("teatree.forge_writes.log_line.post_text", return_value=True) as posted,
        ):
            ForgeWriteGuard(GitLabHTTPClient(token="")).write(
                "POST", "projects/example%2Fproduct/merge_requests", {}, _created()
            )

        line = posted.call_args.args[0]
        assert " as factory-bot " in line
        assert "fp:" not in line
        assert _row().fingerprint
        assert "bot-token" not in line


class TestADeniedWriteDropsTheFact(IdentityCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(declaring([entry("product", PRODUCT), entry("proj", "group/proj")]))

    def _create_answering(self, status: int) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_ROLE": "worker"}),
            patch("teatree.forge_client.pool.api.get", side_effect=_bot_is_developer),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            ForgeWriteGuard(GitLabHTTPClient(token="")).write(
                "POST", "projects/example%2Fproduct/merge_requests", {}, _created(status)
            )

    def test_a_403_on_a_merge_request_create_writes_the_negative_fact(self) -> None:
        self._create_answering(403)

        fact = CapabilityFact.objects.get()
        assert (fact.capable, fact.reason) == (False, "GitLab answered HTTP 403")
        assert _row().status == "failed"

    def test_a_422_leaves_the_capable_fact_alone(self) -> None:
        self._create_answering(422)

        assert CapabilityFact.objects.get().capable


@patch.dict("os.environ", {"FACTORY_ROLE": "worker"})
class TestAPushRowIsWrittenWhenItsLoginIsChosen(IdentityCase):
    @staticmethod
    def _repo(directory: str, url: str) -> None:
        repo = make_git_repo(Path(directory), initial_commit=False)
        run_git(repo, "remote", "add", "origin", url)

    def test_a_bot_push_records_a_chosen_row_that_the_caps_do_not_count(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self._repo(directory, f"https://gitlab.com/{PRODUCT}")
            with patch("teatree.forge_client.pool.api.get", side_effect=_bot_is_developer):
                lane = push_lane(directory, "gitlab")

        assert lane.token == "bot-token"
        row = ForgeWrite.objects.get(kind="git_push")
        assert (row.status, row.identity_kind, row.rung, row.project_path) == ("chosen", "bot_account", 1, PRODUCT)
        assert len(row.fingerprint) == 8

        counted = ForgeWrite.objects.reserve(
            classify("POST", "projects/example%2Fproduct/merge_requests"), run_id="r", per_item_per_hour=100, per_day=1
        )
        assert counted.status == ForgeWrite.Status.RESERVED

    def test_a_factory_repository_push_on_the_stored_login_records_the_bot_row_and_serves_no_env_token(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self._repo(directory, f"https://gitlab.com/{FACTORY}.git")
            assert push_lane(directory, "gitlab") is None

        row = ForgeWrite.objects.get(kind="git_push")
        assert (row.status, row.identity_kind, row.rung, row.project_path) == ("chosen", "bot_account", 1, FACTORY)

    @pytest.mark.usefixtures("write_log_channel")
    def test_a_user_push_records_user_fallback_rung_four_and_posts_one_channel_line_without_the_token(self) -> None:
        backend = Mock(user_token="")
        backend.post_message.return_value = {"ok": True, "ts": "1.0"}
        with (
            patch("teatree.utils.repo_argument.git_read", return_value=f"https://gitlab.com/{PRODUCT}.git"),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
            patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=backend),
        ):
            lane = push_lane("/fixture", "gitlab")

        assert lane.token == CANARY
        row = ForgeWrite.objects.get(kind="git_push")
        assert (row.status, row.identity_kind, row.account, row.rung) == ("chosen", "user_fallback", "operator", 4)
        assert backend.post_message.call_count == 1
        every_stored_value = " ".join(str(value) for value in ForgeWrite.objects.values().get().values())
        assert CANARY not in every_stored_value
        assert CANARY not in backend.post_message.call_args.kwargs["text"]

    @pytest.mark.usefixtures("write_log_channel")
    def test_a_product_ship_push_lane_says_why_it_carries_no_opening(self) -> None:
        withheld = NewMergeRequest(target="main", withheld=("skipped", "the CI definition change to be approved"))
        backend = Mock(user_token="")
        backend.post_message.return_value = {"ok": True, "ts": "1.0"}
        with (
            patch("teatree.utils.repo_argument.git_read", return_value=f"https://gitlab.com/{RULED}.git"),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
            patch("teatree.utils.secrets.read_pass", return_value=CANARY),
            patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=backend),
            patch("teatree.forge_identity.merge_request_opening.new_merge_request", return_value=withheld),
        ):
            lane = push_lane("/fixture", "gitlab", opens="ac/1-change")

        assert (lane.push_options, lane.push_only_hold) == ((), "the CI definition change to be approved")

    def test_a_refused_push_choice_records_only_its_access_request(self) -> None:
        self.grant(until="2000-01-01")
        with (
            patch("teatree.utils.repo_argument.git_read", return_value=f"https://gitlab.com/{PRODUCT}.git"),
            patch("teatree.forge_client.pool.api.get", side_effect=lambda url, **kw: self.forge("GET", url, **kw)),
        ):
            lane = push_lane("/fixture", "gitlab")

        assert lane.token == ""
        # No credential in any store: the factory records its own access request, nothing else.
        assert list(ForgeWrite.objects.values_list("kind", flat=True)) == ["capability_missing"]


class TestAnUnreadableReposRowRefusesAMergeRequestWrite(IdentityCase):
    def test_the_identity_choice_refuses_it_in_either_mode_and_nothing_is_sent(self) -> None:
        for mode in ("company", "personal"):
            sent = _created()
            with (
                self.subTest(mode=mode),
                patch.dict("os.environ", {"FACTORY_ROLE": "worker", MODE_SETTING: mode}),
                patch("teatree.forge_writes.log_line.post_text", return_value=True),
                declaring(readable=False),
                pytest.raises(ForgeWriteRefusedError, match="repos row could not be read"),
            ):
                ForgeWriteGuard(GitLabHTTPClient(token="")).write(
                    "PUT", "projects/example%2Fproduct/merge_requests/7", {"description": "d"}, sent
                )
            sent.assert_not_called()


class TestANoteIsRecordedUnderTheInstancesOwnLogin(IdentityCase):
    def test_a_one_account_instance_records_its_person_and_a_company_one_its_bot(self) -> None:
        for mode, kind in (("personal", "user_fallback"), ("company", "bot_account")):
            with (
                self.subTest(mode=mode),
                factory_logins_declared({"gitlab.com": ["operator"]}),
                patch.dict("os.environ", {"FACTORY_ROLE": "worker", MODE_SETTING: mode, SOCKET_SETTING: ""}),
                patch("teatree.forge_writes.log_line.post_text", return_value=True),
                declaring([entry("product", PRODUCT)]),
            ):
                ForgeWriteGuard(GitLabHTTPClient(token="")).write(
                    "POST", "projects/example%2Fproduct/merge_requests/7/notes", {"body": "b"}, _created()
                )
                row = ForgeWrite.objects.filter(kind="note").latest("pk")
                assert (row.identity_kind, row.account, row.status) == (kind, "operator", "landed")
