"""Every GitHub write passes the forge-write guard: recorded once when it lands, refused unsent otherwise."""

import json
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.github import GitHubCodeHost
from teatree.backends.github.api import api_get, api_write
from teatree.backends.github.pull_graphql import pull_request
from teatree.config.closed_projects import ProjectWriteRefusedError
from teatree.core.backend_protocols import IssueCloseReason, PrReview, PrReviewComment
from teatree.core.review.posted_threads import REVIEW_MARKER_PREFIX, point_on_the_merge_request, posted_threads
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.ops.models import ForgeWrite
from teatree.utils.forge import GITHUB_API_URL
from teatree.utils.run import CommandFailedError
from tests._declared_repos import declaring, entry
from tests._forge_write_kit import BOT, FakeSlackLog
from tests._github_api_fake import TOKEN, FakeGitHub

SLUG = "example-owner/example-repo"
ISSUE_URL = f"https://github.com/{SLUG}/issues/41"
PR_URL = f"https://github.com/{SLUG}/pull/7"
HEAD = "c" * 40
NO_THREADS = {
    "data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}}
}
THREAD_REPOSITORY = {"data": {"node": {"pullRequest": {"repository": {"nameWithOwner": SLUG}}}}}
RESOLVED = {"data": {"resolveReviewThread": {"thread": {"id": "T1", "isResolved": True}}}}
_RESOLVE_THREAD = (
    "mutation resolveReviewThread($thread: ID!) { resolveReviewThread(input: {threadId: $thread}) { thread { id } } }"
)


@pytest.mark.usefixtures("on_the_built_in_overlay")
class TestGitHubWritesPassTheGuard(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.forge_writes.guard.self_identity_set", return_value={BOT}))
        self.enterContext(patch("teatree.forge_writes.guard.current_session_id", return_value="run-1"))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        self.enterContext(
            declaring(
                [
                    entry(
                        "example",
                        SLUG,
                        forge="github",
                        actions=["read", "review", "comment", "write_issue", "write_repository"],
                    )
                ]
            )
        )
        self.fake = FakeGitHub(graphql=self._thread_answer)
        self.fake.answer("GET", f"/repos/{SLUG}", {"full_name": SLUG})
        self.enterContext(self.fake.serving())
        self.host = GitHubCodeHost(token=TOKEN)

    @staticmethod
    def _thread_answer(query: str, variables: dict[str, object]) -> object:
        if query.startswith("query"):
            assert variables == {"id": "T1"}
            return THREAD_REPOSITORY
        return RESOLVED

    def test_a_listed_issue_keeps_its_comment_route(self) -> None:
        self._item(41, BOT)
        self.fake.answer("POST", f"/repos/{SLUG}/issues/41/comments", {"id": 5, "html_url": f"{ISSUE_URL}#c5"})
        with declaring([entry("repo", SLUG, closed=True, closed_exempt_issues=[41])]):
            self.host.post_issue_comment(issue_url=ISSUE_URL, body="a note")
        assert self.fake.targets.count(f"POST /repos/{SLUG}/issues/41/comments") == 1

    def test_exempt_comment_writes_accept_the_repository_name_from_github(self) -> None:
        canonical_name = "Example-Owner/Example-Repo"
        path = f"/repos/{SLUG}/issues/comments/3"
        own = {"id": 3, "user": {"login": BOT}, "issue_url": f"{GITHUB_API_URL}/repos/{canonical_name}/issues/41"}
        self.fake.answer("GET", f"/repos/{SLUG}", {"full_name": canonical_name})
        self._item(41, BOT)
        self.fake.answer("GET", path, own)
        self.fake.answer("PATCH", path, own)
        self.fake.answer("DELETE", path, None, status=204)
        with declaring([entry("repo", SLUG, closed=True, closed_exempt_issues=[41])]):
            for verb, payload in (("PATCH", {"body": "updated"}), ("DELETE", None)):
                with self.subTest(verb=verb):
                    api_write(path, payload, method=verb, token=TOKEN)
                    assert self.fake.targets.count(f"{verb} {path}") == 1

    def test_an_exempt_issue_must_be_named_by_its_own_api_url(self) -> None:
        path = f"/repos/{SLUG}/issues/comments/3"
        cases = (
            f"https://elsewhere.example.invalid/repos/{SLUG}/issues/41",
            f"http://api.github.com/repos/{SLUG}/issues/41",
            f"{GITHUB_API_URL}/repos/example-owner/other-repo/issues/41",
            f"{GITHUB_API_URL}/{SLUG}/issues/41",
            f"{GITHUB_API_URL}/repos/{SLUG}/issues/41?unexpected=yes",
            f"{GITHUB_API_URL}/repos/{SLUG}/issues/42",
            f"https://[invalid/repos/{SLUG}/issues/41",
            None,
        )
        self._item(41, BOT)
        with declaring([entry("repo", SLUG, closed=True, closed_exempt_issues=[41])]):
            for url in cases:
                with self.subTest(url=url):
                    self.fake.answer("GET", path, {"id": 3, "user": {"login": BOT}, "issue_url": url})
                    with pytest.raises(ProjectWriteRefusedError):
                        api_write(path, None, method="DELETE", token=TOKEN)
        assert self.fake.targets == [f"GET /repos/{SLUG}", f"GET {path}"] * len(cases)

    def test_the_named_mutation_reads_the_thread_bound_to_its_root(self) -> None:
        query = (
            "mutation resolveReviewThread($thread: ID!) {"
            " resolveReviewThread(input: {threadId: $thread}) { thread { id isResolved } } }"
        )
        assert (
            api_write("graphql", {"query": query, "variables": {"thread": "T1"}}, method="GRAPHQL", token=TOKEN)
            == RESOLVED
        )
        assert self.fake.targets == ["POST /graphql", "POST /graphql", "POST /graphql"]
        assert [json.loads(request.content)["variables"] for request in self.fake.requests[:2]] == [{"id": "T1"}] * 2
        assert ForgeWrite.objects.get().status == ForgeWrite.Status.LANDED

    def _item(self, number: int, author: str) -> None:
        self.fake.answer("GET", f"/repos/{SLUG}/issues/{number}", {"user": {"login": author}, "number": number})

    def test_the_guard_itself_refuses_a_thread_mutation_on_a_closed_repository(self) -> None:
        closed = entry("example", SLUG, forge="github", closed=True, actions=["read", "comment"])
        with (
            declaring([closed]),
            patch("teatree.backends.github.api.refuse_write"),
            pytest.raises(ForgeWriteRefusedError, match="closed to the factory"),
        ):
            api_write(
                "graphql", {"query": _RESOLVE_THREAD, "variables": {"thread": "T1"}}, method="GRAPHQL", token=TOKEN
            )

        assert self.fake.targets == ["POST /graphql", "POST /graphql"]
        assert ForgeWrite.objects.get().status == ForgeWrite.Status.REFUSED

    def test_a_thread_mutation_whose_repository_cannot_be_established_is_refused_unsent(self) -> None:
        self.fake.graphql = lambda query, _variables: (
            {"data": {"node": None}} if query.startswith("query") else RESOLVED
        )

        with pytest.raises(ProjectWriteRefusedError, match="could not be established"):
            api_write(
                "graphql", {"query": _RESOLVE_THREAD, "variables": {"thread": "T1"}}, method="GRAPHQL", token=TOKEN
            )

        assert self.fake.targets == ["POST /graphql"]
        assert not ForgeWrite.objects.exists()

    def test_a_renamed_open_repository_is_written_at_its_canonical_route(self) -> None:
        old = "example-owner/old-repo"
        self.fake.answer("GET", f"/repos/{old}", {"full_name": SLUG})
        self.fake.answer("POST", f"/repos/{SLUG}/pulls", {"number": 7})

        with declaring([entry("example", SLUG, forge="github", actions=["read", "open_mr"])]):
            assert api_write(f"repos/{old}/pulls", {"title": "Title"}, method="POST", token=TOKEN) == {"number": 7}
        assert self.fake.targets == [f"GET /repos/{old}", f"POST /repos/{SLUG}/pulls"]

    def test_each_routed_write_is_sent_once_and_lands_in_the_ledger(self) -> None:
        self._item(41, BOT)
        self.fake.answer("POST", f"/repos/{SLUG}/issues/41/comments", {"id": 5, "html_url": f"{ISSUE_URL}#c5"})
        self.fake.answer("PATCH", f"/repos/{SLUG}/issues/41", {"number": 41, "html_url": ISSUE_URL})
        self.fake.answer("POST", f"/repos/{SLUG}/issues/41/labels", [{"name": "factory::box-a"}])
        self.fake.answer("POST", f"/repos/{SLUG}/pulls/7/reviews", {"id": 9})

        self.host.post_issue_comment(issue_url=ISSUE_URL, body="a note")
        self.host.close_issue(issue_url=ISSUE_URL, reason=IssueCloseReason.COMPLETED)
        self.host.edit_issue_labels(issue_url=ISSUE_URL, add=("factory::box-a",), remove=())
        review = PrReview(commit_sha=HEAD, body="looks fine", comments=(), marker="")
        self.host.submit_pr_review(repo=SLUG, pr_iid=7, review=review)
        self.host.resolve_review_thread(repo=SLUG, pr_iid=7, thread_id="T1")

        graphql = [
            json.loads(request.content)["query"] for request in self.fake.requests if request.url.path == "/graphql"
        ]
        assert [query.split("(")[0].split()[0] for query in graphql] == ["query", "query", "mutation"]
        writes = [
            target
            for target in self.fake.targets
            if target.startswith(("POST ", "PATCH ")) and target != "POST /graphql"
        ]
        assert writes == [
            f"POST /repos/{SLUG}/issues/41/comments",
            f"PATCH /repos/{SLUG}/issues/41",
            f"POST /repos/{SLUG}/issues/41/labels",
            f"POST /repos/{SLUG}/pulls/7/reviews",
        ]
        landed = ForgeWrite.objects.filter(status=ForgeWrite.Status.LANDED).order_by("pk")
        assert [row.kind for row in landed] == ["note", "issue_edit", "label_add", "review", "graphql_mutation"]
        assert landed[0].url == f"{ISSUE_URL}#c5"

    def _submit(self, *comments: PrReviewComment, marker: str = "<!-- m -->") -> dict[str, object]:
        self.fake.answer("POST", f"/repos/{SLUG}/pulls/7/reviews", {"id": 9})
        self.fake.answer(
            "GET",
            f"/repos/{SLUG}/pulls/7/files?per_page=100",
            [{"filename": "a.py", "status": "modified", "patch": "@@ -8,2 +8,4 @@\n line8\n+x\n+y\n line9\n"}],
        )
        self.host.submit_pr_review(
            repo=SLUG, pr_iid=7, review=PrReview(commit_sha=HEAD, body="", comments=comments, marker=marker)
        )
        [sent] = [json.loads(r.content) for r in self.fake.requests if r.url.path == f"/repos/{SLUG}/pulls/7/reviews"]
        return sent

    def test_a_nit_on_a_line_the_diff_shows_is_sent_inline_and_every_other_one_goes_in_the_review_body(self) -> None:
        sent = self._submit(
            PrReviewComment(path="", line=0, body="Nit: name the retry"),
            PrReviewComment(path="a.py", line=0, body="Nit: split it"),
            PrReviewComment(path="a.py", line=8, body="Nit: reword"),
            PrReviewComment(path="a.py", line=9, body="Nit: rename"),
            PrReviewComment(path="a.py", line=99, body="Nit: move it"),
            PrReviewComment(path="b.py", line=3, body="Nit: drop it"),
        )

        assert sent["body"] == (
            "- Nit: name the retry\n- `a.py`: Nit: split it\n- `a.py:99`: Nit: move it\n- `b.py:3`: Nit: drop it"
            "\n\n<!-- m -->"
        )
        assert sent["comments"] == [
            {"path": "a.py", "line": 8, "side": "RIGHT", "body": "Nit: reword"},
            {"path": "a.py", "line": 9, "side": "RIGHT", "body": "Nit: rename"},
        ]

    def test_a_point_our_review_body_lists_is_read_back_as_on_the_pull_request_at_the_next_head(self) -> None:
        sent = self._submit(
            PrReviewComment(path="", line=0, body="Nit: name the retry"),
            PrReviewComment(path="b.py", line=3, body="the loop never ends"),
            marker=f"{REVIEW_MARKER_PREFIX} pk=1 sha={HEAD} -->",
        )
        review = {"id": 9, "user": {"login": BOT, "type": "User"}, "state": "COMMENTED", "body": sent["body"]}
        self.fake.answer("GET", f"/repos/{SLUG}/pulls/7/reviews?per_page=100", [{**review, "html_url": PR_URL}])
        self.fake.graphql = lambda _query, _variables: NO_THREADS

        threads = self.host.list_review_threads(repo=SLUG, pr_iid=7)

        shown = posted_threads(threads, own_authors=frozenset({BOT}), pr_url=PR_URL)
        assert point_on_the_merge_request(shown, file="", text="Nit: name the retry", blocking=False)
        assert point_on_the_merge_request(shown, file="b.py", text="the loop never ends", blocking=True)
        assert [thread["isResolved"] for thread in threads] == [True]

    def test_a_redirect_answer_to_a_write_raises_and_is_recorded_as_failed(self) -> None:
        self._item(41, BOT)
        self.fake.answer("POST", f"/repos/{SLUG}/issues/41/comments", {"message": "Moved"}, status=307)

        with pytest.raises(CommandFailedError, match="HTTP 307"):
            self.host.post_issue_comment(issue_url=ISSUE_URL, body="a note")

        assert ForgeWrite.objects.get().status == ForgeWrite.Status.FAILED

    def test_an_edit_of_someone_else_s_issue_is_refused_unsent_and_recorded(self) -> None:
        self._item(41, "someone-else")
        self.fake.answer("GET", "/user", {"login": BOT})

        with pytest.raises(ForgeWriteRefusedError, match="not by us"):
            self.host.update_issue(issue_url=ISSUE_URL, body="rewritten")

        assert f"PATCH /repos/{SLUG}/issues/41" not in self.fake.targets
        assert ForgeWrite.objects.get(status=ForgeWrite.Status.REFUSED).kind == "issue_edit"

    def test_a_label_outside_the_allowlist_is_refused_unsent(self) -> None:
        self._item(41, BOT)

        with pytest.raises(ForgeWriteRefusedError, match="outside the allowlist"):
            self.host.edit_issue_labels(issue_url=ISSUE_URL, add=(), remove=("someone-else-s-label",))

        assert [target for target in self.fake.targets if target.startswith("DELETE")] == []

    def test_a_comment_is_edited_or_deleted_only_when_it_is_our_own(self) -> None:
        own = {"id": 3, "user": {"login": BOT}}
        cases = (
            ("own", own, 200, ""),
            ("a colleague's", {"id": 3, "user": {"login": "someone-else"}}, 200, "not by us"),
            ("unreadable", ["not", "a", "comment"], 200, "did not come back as a comment"),
            ("deleted", {"message": "Not Found"}, 404, "could not be read"),
        )
        self.fake.answer("GET", "/user", {"login": BOT})
        self.fake.answer("PATCH", f"/repos/{SLUG}/issues/comments/3", own)
        self.fake.answer("DELETE", f"/repos/{SLUG}/issues/comments/3", None, status=204)
        for name, comment, status, refused in cases:
            for act in ("edit", "delete"):
                with self.subTest(comment=name, act=act):
                    self.fake.answer("GET", f"/repos/{SLUG}/issues/comments/3", comment, status=status)
                    sent_before = len([t for t in self.fake.targets if not t.startswith("GET ")])

                    def write(act: str = act) -> object:
                        if act == "edit":
                            return self.host.update_issue_comment(issue_url=ISSUE_URL, comment_id=3, body="b")
                        return self.host.delete_issue_comment(issue_url=ISSUE_URL, comment_id=3)

                    if refused:
                        with pytest.raises(ForgeWriteRefusedError, match=refused):
                            write()
                    else:
                        write()
                    sent = len([t for t in self.fake.targets if not t.startswith("GET ")]) - sent_before
                    assert sent == (0 if refused else 1)

    def test_a_repository_hook_reaches_the_receiver_alone_and_an_existing_one_is_left_as_it_is(self) -> None:
        hooks = f"/repos/{SLUG}/hooks"
        self.fake.answer("GET", f"{hooks}?per_page=100", [])
        self.fake.answer("POST", hooks, {"id": 3, "config": {"url": "https://hooks.example.invalid/hooks/github/"}})
        receiver = {"url": "https://hooks.example.invalid/hooks/github/", "secret": "an-invented-hook-secret"}

        with patch.dict("os.environ", {"FACTORY_WEBHOOK_PUBLIC_URL": "https://hooks.example.invalid"}):
            assert self.host.ensure_repository_hook(SLUG, **receiver) == "created"
            with pytest.raises(ForgeWriteRefusedError, match="delivers elsewhere than the receiver"):
                self.host.ensure_repository_hook(SLUG, url="https://elsewhere.example.invalid/x", secret="x")
            self.fake.answer("GET", f"{hooks}?per_page=100", [{"id": 3, "config": {"url": receiver["url"]}}])
            assert self.host.ensure_repository_hook(SLUG, **receiver) == "present"

        assert [target for target in self.fake.targets if target.startswith("POST")] == [f"POST {hooks}"]
        assert ForgeWrite.objects.get(status=ForgeWrite.Status.LANDED).kind == "hook_create"

    def test_a_listed_repository_without_read_cannot_be_requested(self) -> None:
        self._item(41, BOT)
        with (
            declaring([entry("example", SLUG, forge="github", actions=["comment"])]),
            pytest.raises(CommandFailedError, match=r"read.*example-owner/example-repo"),
        ):
            api_get(f"repos/{SLUG}/issues/41", token=TOKEN)
        assert not self.fake.targets

    def test_a_listed_repository_without_read_cannot_be_queried(self) -> None:
        self.fake.graphql = lambda _query, _variables: {"data": {"repository": {"pullRequest": {"title": "Title"}}}}
        with declaring([entry("example", SLUG, forge="github", actions=["comment"])]):
            assert pull_request(SLUG, 7, "title", token=TOKEN) is None
        assert not self.fake.targets
