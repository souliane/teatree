"""``t3 <overlay> events hooks``: only GitLab is faked; the command, the settings and the hook rules run for real."""

import base64
from datetime import UTC, datetime
from io import StringIO
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from django.core.management import call_command

from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo
from teatree.backends.gitlab.project_hooks import HOOK_EVENTS, HooksReading
from teatree.core.intake.forge_ingest_counting import arrival_kind
from teatree.core.models import ForgeIngestCounter, PullRequest, Ticket

URL = "https://relay.example/hooks"
SIGNING_TOKEN = "whsec_" + base64.b64encode(bytes(range(32))).decode()


class FakeGitLab:
    def __init__(
        self, hooks: dict[str, list[dict[str, Any]]] | None = None, *, refuses: dict[str, int] | None = None
    ) -> None:
        self.hooks = hooks or {}
        self.refuses = refuses or {}
        self.writes: list[tuple[str, str, dict[str, Any]]] = []

    def resolve_project(self, path: str) -> ProjectInfo | None:
        if path.startswith("missing"):
            return None
        return ProjectInfo(project_id=len(path), path_with_namespace=path, short_name=path, default_branch="main")

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, Any]]:
        _ = require_list
        if status := self.refuses.get(endpoint):
            response = httpx.Response(status, request=httpx.Request("GET", f"https://gitlab.com/api/v4/{endpoint}"))
            message = f"HTTP {status}"
            raise httpx.HTTPStatusError(message, request=response.request, response=response)
        return self.hooks.get(endpoint, [])

    def post_json(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.writes.append(("POST", endpoint, payload))
        return {}

    def put_json(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.writes.append(("PUT", endpoint, payload))
        return {}


def run(
    fake: FakeGitLab | GitLabAPI, *args: str, stdin: str = SIGNING_TOKEN, url: str = URL, signed: bool = True
) -> tuple[str, str, int]:
    out, err = StringIO(), StringIO()
    code = 0
    if signed and "--list" not in args and "--signing-token-stdin" not in args:
        args = (*args, "--signing-token-stdin")
    with (
        patch("teatree.ops.management.commands.events.GitLabAPI", return_value=fake),
        patch("sys.stdin", StringIO(stdin)),
    ):
        try:
            call_command("events", "hooks", *(("--url", url) if url else ()), *args, stdout=out, stderr=err)
        except SystemExit as exit_:
            code = int(exit_.code or 0)
    return out.getvalue(), err.getvalue(), code


@pytest.mark.django_db
class TestIncompleteHookInventory:
    @pytest.mark.parametrize(
        ("options", "failure"),
        [
            (("--dry-run",), "bad page"),
            ((), "bad page"),
            (("--list",), "bad page"),
            ((), "missing URL"),
            (("--list",), "bad cursor"),
            (("--dry-run",), "project timed out"),
        ],
    )
    def test_a_partial_project_is_reported_and_left_alone_while_the_next_one_is_examined(
        self, options: tuple[str, ...], failure: str
    ) -> None:
        writes: list[str] = []

        def serve(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method != "GET":
                writes.append(path)
                return httpx.Response(200, json={})
            if path.endswith("/hooks"):
                if path.endswith("/1/hooks"):
                    if request.url.params["page"] == "1":
                        return httpx.Response(200, json=[], headers={"x-next-page": "2"})
                    return {
                        "bad cursor": httpx.Response(200, json=[], headers={"x-next-page": "later"}),
                        "missing URL": httpx.Response(200, json=[{"id": 9}]),
                        "bad page": httpx.Response(200, json={"result": "temporarily unavailable"}),
                    }[failure]
                return httpx.Response(200, json=[{"id": 8, "url": URL, **HOOK_EVENTS}])
            slug = path.removeprefix("/api/v4/projects/")
            if slug == "org/first" and failure == "project timed out":
                raise httpx.ReadTimeout(failure, request=request)
            return httpx.Response(
                200, json={"id": 1 if slug == "org/first" else 2, "path_with_namespace": slug, "path": slug}
            )

        api = GitLabAPI(token="stub", base_url="https://gitlab.example/api/v4", max_retries=0)
        with (
            httpx.Client(transport=httpx.MockTransport(serve)) as client,
            patch("teatree.backends.gitlab.http_client.client_for_url", return_value=client),
        ):
            out, err, code = run(api, "--project", "org/first", "--project", "org/second", *options)

        assert all("/1/hooks" not in path for path in writes)
        assert code == 1
        assert "unreadable" in (out + err).lower()
        assert "org/first" in out + err
        assert "org/second" in out


class TestEnsureHooks:
    def test_a_project_without_the_hook_gets_it_with_the_signing_token_and_every_event_family(self) -> None:
        fake = FakeGitLab()

        out, _, code = run(fake, "--project", "org/repo")

        assert code == 0
        ((method, endpoint, payload),) = fake.writes
        assert (method, endpoint) == ("POST", "projects/8/hooks")
        assert payload == {"url": URL, "enable_ssl_verification": True, **HOOK_EVENTS, "signing_token": SIGNING_TOKEN}
        assert "org/repo: created" in out
        assert SIGNING_TOKEN not in out

    def test_a_hook_made_before_push_and_issue_events_were_wanted_is_updated_to_receive_them(self) -> None:
        earlier = {"merge_requests_events": True, "note_events": True, "pipeline_events": True}
        fake = FakeGitLab({"projects/8/hooks": [{"id": 5, "url": URL, **earlier, "push_events": False}]})

        out, _, _ = run(fake, "--project", "org/repo")

        assert fake.writes == [("PUT", "projects/8/hooks/5", {**HOOK_EVENTS, "signing_token": SIGNING_TOKEN})]
        assert "org/repo: given its signing token" in out

    def test_a_hook_for_another_url_is_left_alone_and_ours_is_added(self) -> None:
        fake = FakeGitLab({"projects/8/hooks": [{"id": 5, "url": "https://other.example", **HOOK_EVENTS}]})

        run(fake, "--project", "org/repo")

        assert [write[0] for write in fake.writes] == ["POST"]

    @pytest.mark.django_db
    def test_with_no_project_named_every_followed_gitlab_project_gets_it(self) -> None:
        fake = FakeGitLab()
        ticket = Ticket.objects.create(overlay="example", role=Ticket.Role.AUTHOR)
        PullRequest.objects.create(
            ticket=ticket, url="https://gitlab.com/org/repo/-/merge_requests/3", repo="org/repo", iid="3"
        )

        out, _, code = run(fake)

        assert (code, "org/repo: created" in out) == (0, True)
        assert [write[1] for write in fake.writes] == ["projects/8/hooks"]

    def test_dry_run_writes_nothing_and_says_so(self) -> None:
        fake = FakeGitLab()

        out, _, _ = run(fake, "--project", "org/repo", "--dry-run")

        assert fake.writes == []
        assert "org/repo: would be created" in out

    def test_an_unknown_project_is_reported_and_the_others_still_run(self) -> None:
        fake = FakeGitLab()

        _, err, code = run(fake, "--project", "missing/one", "--project", "org/repo")

        assert code == 1
        assert "missing/one: no such project" in err
        assert [write[1] for write in fake.writes] == ["projects/8/hooks"]


class TestSigningToken:
    """The relay refuses a delivery GitLab did not sign, and GitLab signs only for a hook that holds the token."""

    def test_a_new_hook_is_created_with_the_signing_token_and_the_value_is_never_printed(self) -> None:
        fake = FakeGitLab()

        out, err, code = run(fake, "--project", "org/repo", "--signing-token-stdin", stdin=SIGNING_TOKEN + "\n")

        assert code == 0
        ((_, _, payload),) = fake.writes
        assert payload["signing_token"] == SIGNING_TOKEN
        assert "org/repo: created" in out
        assert SIGNING_TOKEN not in out + err

    def test_an_existing_hook_is_given_the_signing_token_on_every_run_which_also_rotates_it(self) -> None:
        fake = FakeGitLab({"projects/8/hooks": [{"id": 5, "url": URL, **HOOK_EVENTS}]})

        for _ in range(2):
            out, _, _ = run(fake, "--project", "org/repo", "--signing-token-stdin", stdin=SIGNING_TOKEN)

        assert fake.writes == [("PUT", "projects/8/hooks/5", {**HOOK_EVENTS, "signing_token": SIGNING_TOKEN})] * 2
        assert "org/repo: given its signing token" in out

    def test_dry_run_with_the_signing_token_writes_nothing(self) -> None:
        fake = FakeGitLab({"projects/8/hooks": [{"id": 5, "url": URL, **HOOK_EVENTS}]})

        out, _, _ = run(fake, "--project", "org/repo", "--dry-run", "--signing-token-stdin", stdin=SIGNING_TOKEN)

        assert fake.writes == []
        assert "org/repo: would be given its signing token" in out

    @pytest.mark.parametrize(
        "bad", ["", "not-a-token", "whsec_not base64!", "whsec_" + base64.b64encode(b"short").decode()]
    )
    def test_a_token_that_is_not_whsec_base64_of_32_bytes_is_refused_without_quoting_it(self, bad: str) -> None:
        fake = FakeGitLab()

        _, err, code = run(fake, "--project", "org/repo", "--signing-token-stdin", stdin=bad)

        assert code == 2
        assert "the signing token must be whsec_<base64 of a 32-byte key>" in err
        if bad.strip():
            assert bad.strip() not in err
        assert fake.writes == []


@pytest.mark.django_db
class TestListHooks:
    def test_a_healthy_project_is_listed_with_its_hook_families_and_last_arrival_and_nothing_is_written(self) -> None:
        fake = FakeGitLab({"projects/8/hooks": [{"id": 5, "url": URL, **HOOK_EVENTS}]})
        ForgeIngestCounter.objects.add(
            window_start=datetime(2026, 11, 27, 9, 33, tzinfo=UTC), kind=arrival_kind("gitlab", "org/repo"), count=3
        )

        out, err, code = run(fake, "--project", "org/repo", "--list")

        assert (code, err, fake.writes) == (0, "", [])
        assert f"org/repo: hook 5 {URL}  families issue, merge_request, note, pipeline, push" in out
        assert "last arrival 2026-11-27 09:33 UTC" in out
        assert "RED" not in out

    def test_a_project_with_no_hook_is_red_and_the_run_exits_one(self) -> None:
        out, _, code = run(FakeGitLab(), "--project", "org/repo", "--list")

        assert (code, "org/repo: RED no hook delivers to " + URL in out) == (1, True)

    def test_a_hook_for_another_url_is_red_and_names_the_hooks_it_has(self) -> None:
        fake = FakeGitLab({"projects/8/hooks": [{"id": 5, "url": "https://other.example", **HOOK_EVENTS}]})

        out, _, code = run(fake, "--project", "org/repo", "--list")

        assert code == 1
        assert f"RED no hook delivers to {URL} (it has https://other.example)" in out

    def test_a_hook_missing_a_family_is_red_naming_the_family(self) -> None:
        fake = FakeGitLab({"projects/8/hooks": [{"id": 5, "url": URL, **HOOK_EVENTS, "issues_events": False}]})

        out, _, code = run(fake, "--project", "org/repo", "--list")

        assert code == 1
        assert "org/repo: RED hook 5 lacks issue events" in out

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_project_the_token_cannot_read_is_unreadable_never_no_hook(self, status: int) -> None:
        fake = FakeGitLab(refuses={"projects/8/hooks": status})

        out, _, code = run(fake, "--project", "org/repo", "--list")

        assert code == 1
        assert f"org/repo: RED unreadable, HTTP {status} (needs Maintainer)" in out
        assert "no hook" not in out

    def test_an_unknown_project_is_red_and_the_others_are_still_listed(self) -> None:
        fake = FakeGitLab({"projects/8/hooks": [{"id": 5, "url": URL, **HOOK_EVENTS}]})

        out, _, code = run(fake, "--project", "missing/one", "--project", "org/repo", "--list")

        assert code == 1
        assert "missing/one: RED no such project" in out
        assert f"org/repo: hook 5 {URL}" in out

    def test_without_a_url_every_hook_is_listed_and_only_a_project_with_none_is_red(self) -> None:
        fake = FakeGitLab({"projects/8/hooks": [{"id": 5, "url": "https://other.example", **HOOK_EVENTS}]})

        out, _, code = run(fake, "--project", "org/repo", "--list", url="")

        assert (code, "org/repo: hook 5 https://other.example" in out) == (0, True)

    @pytest.mark.django_db
    def test_with_no_project_named_it_lists_every_followed_project(self) -> None:
        fake = FakeGitLab({"projects/8/hooks": [{"id": 5, "url": URL, **HOOK_EVENTS}]})
        ticket = Ticket.objects.create(overlay="example", role=Ticket.Role.AUTHOR)
        PullRequest.objects.create(
            ticket=ticket, url="https://gitlab.com/org/repo/-/merge_requests/3", repo="org/repo", iid="3"
        )

        out, _, code = run(fake, "--list")

        assert (code, f"org/repo: hook 5 {URL}" in out) == (0, True)


def test_a_reading_that_could_not_be_made_has_no_problems_of_its_own_and_is_never_read_as_no_hook() -> None:
    assert HooksReading("org/repo", unreadable="HTTP 403 (needs Maintainer)").problems(URL) == []


def test_without_a_url_and_without_list_it_refuses_and_writes_nothing() -> None:
    fake = FakeGitLab()

    _, err, code = run(fake, "--project", "org/repo", url="")

    assert code == 2
    assert "refusing: --url names where GitLab delivers" in err
    assert fake.writes == []


def test_without_the_signing_token_it_refuses_and_writes_nothing() -> None:
    fake = FakeGitLab()

    _, err, code = run(fake, "--project", "org/repo", signed=False)

    assert code == 2
    assert "refusing: --signing-token-stdin is required" in err
    assert fake.writes == []
