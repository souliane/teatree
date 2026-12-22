"""A colleague's merge request as the review publication reads it."""

from collections.abc import Mapping

from teatree.core.backend_protocols import PrOpenState, PrReview

_ADDED_LINES = "@@ -0,0 +1,12 @@\n" + "".join(f"+line {number}\n" for number in range(1, 13))
_DIFFS = {"a.py": _ADDED_LINES, "pyproject.toml": "@@ -170 +171 @@\n-a\n+b\n"}


class ColleagueForge:
    """A colleague's merge request: it takes reviews and shows them back, and sees nothing else of ours."""

    def __init__(self, *, head: str, diffs: Mapping[str, str] = _DIFFS) -> None:
        self.head = head
        self.diffs = dict(diffs)
        self.reviews: list[PrReview] = []

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        return "carol"

    def current_user(self) -> str:
        return "alice"

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        _ = pr_url
        return PrOpenState.OPEN

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        _ = slug, pr_id
        return self.head

    def get_pr_file_diffs(self, *, repo: str, pr_iid: int) -> dict[str, str]:
        _ = repo, pr_iid
        return dict(self.diffs)

    def find_pr_review(self, *, repo: str, pr_iid: int, marker: str) -> bool:
        _ = repo, pr_iid
        return any(review.marker == marker for review in self.reviews)

    def list_review_threads(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        _ = repo, pr_iid
        comments = [comment for review in self.reviews for comment in review.comments]
        return [
            {"id": f"thread-{number}", "resolved": False, "notes": [{"body": comment.body, "id": number}]}
            for number, comment in enumerate(comments, 1)
        ]

    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> dict[str, str]:
        self.reviews.append(review)
        return {"html_url": f"https://forge.test/{repo}/pull/{pr_iid}#review-{len(self.reviews)}"}

    def __getattr__(self, name: str) -> object:
        msg = f"the colleague's repository was asked for {name}"
        raise AssertionError(msg)
