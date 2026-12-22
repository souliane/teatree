"""``pr ensure-remote-pr`` on a project where the bot is a Reporter: the writer's person lane opens the merge request."""

import io
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest

from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.management.commands import _ensure_pr_remote
from teatree.core.management.commands._ensure_pr_remote import RemotePrText, ensure_remote_pr
from teatree.core.overlay_loader import get_overlay
from teatree.forge_identity.entries import user_entry
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.ops.models import ForgeWrite
from teatree.utils.secrets import write_pass
from tests._declared_repos import declaring, entry
from tests._forge_identity_kit import CANARY, READ_GITLAB, IdentityCase, personal_without_a_writer

SKILLS = "example-group/skills"
BRANCH = "102-fix-export-timeout"
TITLE = "fix(export): retry a timed-out export"
BODY = f"{TITLE}\n\n## What\nRetries the export once.\n\n## Why\nA timed-out export left no file."
MR_URL = f"https://gitlab.com/{SKILLS}/-/merge_requests/375"
PROJECT_ID = 10003
AUTHOR = "alex.doe"
REVIEWER = "jamie.roe"
GROUP = "example-group"
OWNER = "operator"
OWNER_ID = 10007
OWNER_TOKEN = "owner-login-fixture"


class FakeGitLab:
    def __init__(self, *, bot_level: int = 20, open_url: str = "") -> None:
        self.bot_level = bot_level
        self.open_url = open_url
        self.writes: list[tuple[str, str]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method != "GET":
            self.writes.append((request.method, url))
        return httpx.Response(200, json=self._body(request.method, url), request=request)

    def _body(self, method: str, url: str) -> object:
        if method != "GET":
            return {"web_url": MR_URL, "iid": 375, "project_id": PROJECT_ID}
        opened = [{"web_url": self.open_url, "iid": 375, "state": "opened"}] if self.open_url else []
        approvals = {
            "approvals_left": 1,
            "approved_by": [],
            "approvers": [{"user": {"username": AUTHOR}}, {"user": {"username": REVIEWER}}],
            "approver_groups": [{"group": {"full_path": GROUP}}],
        }
        merge_request = {"web_url": MR_URL, "iid": 375, "state": "opened", "author": {"username": AUTHOR}}
        project = {"id": PROJECT_ID, "path_with_namespace": SKILLS, "path": "skills", "default_branch": "main"}
        reads = (
            ("/user", {"id": 10005, "username": "factory-bot"}),
            ("/discussions", []),
            ("/merge_requests/375/approvals", approvals),
            ("/merge_requests?", opened),
            ("/merge_requests/375", merge_request),
            ("/projects/", project),
        )
        return next((body for fragment, body in reads if fragment in url), {})

    def identity_reads(self, url: str, **_extra: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        if "members/all/" in url:
            return httpx.Response(200, json={"access_level": self.bot_level}, request=request)
        if url.endswith("/user"):
            return httpx.Response(200, json={"id": 10005, "username": "factory-bot"}, request=request)
        return httpx.Response(200, json={"id": PROJECT_ID}, request=request)


class OwnLoginGitLab(FakeGitLab):
    """GitLab as a personal instance meets it: the login it stores for its owner may write here."""

    def __init__(self) -> None:
        super().__init__()
        self.write_tokens: list[str] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            self.write_tokens.append(request.headers.get("PRIVATE-TOKEN", ""))
        return super().answer(request)

    def identity_reads(self, url: str, **extra: object) -> httpx.Response:
        headers = extra.get("headers")
        if not isinstance(headers, dict) or headers.get("PRIVATE-TOKEN") != OWNER_TOKEN:
            return super().identity_reads(url, **extra)
        request = httpx.Request("GET", url)
        if "personal_access_tokens/self" in url:
            token = {"scopes": ["api", "write_repository"], "user_id": OWNER_ID, "expires_at": "2099-01-01"}
            return httpx.Response(200, json={**token, "revoked": False}, request=request)
        if "members/all/" in url:
            return httpx.Response(200, json={"access_level": 50}, request=request)
        return httpx.Response(200, json={"id": OWNER_ID, "username": OWNER}, request=request)


@contextmanager
def forge_only_branch(forge: FakeGitLab, writer_answer: httpx.Response | None = None) -> Iterator[list[object]]:
    relayed: list[object] = []
    created = httpx.Response(
        200, json={"status": 201, "body": {"web_url": MR_URL, "iid": 375, "project_id": PROJECT_ID}}
    )

    def post(body: dict[str, object]) -> httpx.Response:
        relayed.append(body)
        return writer_answer or created

    host = GitLabCodeHost(token=CANARY)
    provider = type("Provider", (), {"get_code_host_for_url": staticmethod(lambda _overlay, _remote: host)})()
    with (
        declaring([entry("skills", SKILLS)]),
        patch.dict("os.environ", {"FACTORY_ROLE": "worker", "FACTORY_FORGE_WRITER_SOCKET": "/tmp/fixture-writer"}),
        patch("teatree.forge_client.pool.api.get", side_effect=forge.identity_reads),
        patch("httpx.Client.send", side_effect=lambda request, **_kw: forge.answer(request)),
        patch.object(GitLabHTTPClient, "get_json", READ_GITLAB),
        patch.object(ForgeWriterRelay, "_post", side_effect=post),
        patch.object(GitLabCodeHost, "list_unshipped_branches", return_value=[BRANCH]),
        patch.object(_ensure_pr_remote, "get_backend_provider", return_value=provider),
        patch("teatree.forge_writes.log_line.post_text", return_value=True),
        patch("teatree.core.management.commands._ensure_pr.verify_pr_exists") as verified,
        patch("teatree.core.push.fast_push.run_checked") as git_or_glab,
    ):
        verified.return_value.confirmed = True
        yield relayed
        git_or_glab.assert_not_called()


def open_the_branch() -> dict[str, object]:
    with patch("sys.stdin", io.StringIO(BODY)):
        return dict(ensure_remote_pr(SKILLS, BRANCH, RemotePrText(TITLE, "-"), overlay=get_overlay()))


@pytest.mark.usefixtures("cold_config_store")
class TestAForgeOnlyBranchOnAProjectTheBotCannotWriteTo(IdentityCase):
    def test_one_merge_request_opens_through_the_person_lane_with_only_the_lane_fields(self) -> None:
        forge = FakeGitLab()
        with forge_only_branch(forge) as relayed:
            result = open_the_branch()

        [sent] = relayed
        assert result["url"] == MR_URL
        assert sent["method"] == "POST"
        assert sent["endpoint"] == f"projects/{PROJECT_ID}/merge_requests"
        assert set(sent["payload"]) == {"source_branch", "target_branch", "title", "description"}
        assert sent["payload"]["source_branch"] == BRANCH
        assert forge.writes == []
        written = ForgeWrite.objects.get(kind="mr_create")
        assert (written.status, written.identity_kind, written.account) == ("landed", "user_fallback", "operator")

    def test_the_result_names_whose_approval_it_waits_for_and_never_the_author(self) -> None:
        with forge_only_branch(FakeGitLab()):
            result = open_the_branch()

        waiting = str(result["waiting_for"])
        assert waiting == f"1 approval from group {GROUP}, {REVIEWER}; its author cannot give it"

    def test_a_second_run_returns_the_same_merge_request_and_relays_nothing(self) -> None:
        forge = FakeGitLab(open_url=MR_URL)
        with forge_only_branch(forge) as relayed:
            result = open_the_branch()

        assert (result["skipped"], result["url"]) == ("open PR exists", MR_URL)
        assert relayed == []
        assert "waiting_for" in result

    def test_a_writer_that_does_not_list_the_project_is_one_named_request(self) -> None:
        refused = httpx.Response(403, json={"refused": "the writer user authorization does not list this project"})
        with forge_only_branch(FakeGitLab(), refused):
            first = open_the_branch()
            second = open_the_branch()

        assert str(first["error"]).startswith(f"capability_missing: mr_write on {SKILLS}:")
        assert "FACTORY_GITLAB_USER_FALLBACK_SECRET" in str(first["error"])
        assert second["error"] == first["error"]
        assert ForgeWrite.objects.filter(method="REQUEST", kind="capability_missing", project_path=SKILLS).count() == 1
        assert not ForgeWrite.objects.filter(status="landed").exists()

    def test_a_write_cap_the_writer_reached_is_its_own_refusal_not_an_access_request(self) -> None:
        capped = httpx.Response(429, json={"refused": "the daily write cap is reached"})
        with forge_only_branch(FakeGitLab(), capped):
            result = open_the_branch()

        assert result["error"] == "the daily write cap is reached"
        assert not ForgeWrite.objects.filter(method="REQUEST").exists()

    def test_a_writer_that_is_out_of_reach_names_the_host_that_holds_it(self) -> None:
        with forge_only_branch(FakeGitLab()) as relayed, patch.dict("os.environ", {"FACTORY_FORGE_WRITER_SOCKET": ""}):
            result = open_the_branch()

        assert str(result["error"]).startswith(f"capability_missing: mr_write on {SKILLS}:")
        assert "not reachable from this venue" in str(result["error"])
        assert "run it on the worker host" in str(result["error"])
        assert relayed == []
        assert ForgeWrite.objects.filter(method="REQUEST", kind="capability_missing", project_path=SKILLS).count() == 1

    def test_a_personal_instance_with_no_writer_opens_it_with_its_owners_own_login(self) -> None:
        write_pass(user_entry(OWNER), OWNER_TOKEN)
        forge = OwnLoginGitLab()
        with forge_only_branch(forge) as relayed, personal_without_a_writer():
            result = open_the_branch()

        assert "error" not in result, result
        assert result["url"] == MR_URL
        assert relayed == []
        assert [(method, url.endswith("/merge_requests")) for method, url in forge.writes] == [("POST", True)]
        assert forge.write_tokens == [OWNER_TOKEN]
        written = ForgeWrite.objects.get(kind="mr_create")
        assert (written.status, written.identity_kind, written.account) == ("landed", "user_fallback", OWNER)

    def test_a_bot_that_is_a_developer_opens_it_itself_and_the_writer_is_never_asked(self) -> None:
        forge = FakeGitLab(bot_level=30)
        with forge_only_branch(forge) as relayed:
            result = open_the_branch()

        assert relayed == []
        assert [method for method, _url in forge.writes] == ["POST"]
        assert result["url"] == MR_URL
