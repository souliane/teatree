"""The smoke's ci row of a GitHub pull request: the required checks at its head, judged as the merge judges them."""

from teatree.smoke import smoke_rubric
from teatree.smoke.smoke_followup import ci_entry
from teatree.utils.pr_ref import PrRef

_HEAD = "f" * 40


class _ChecksHost:
    forge = "github"

    def __init__(self, *checks: dict[str, object]) -> None:
        self.checks = list(checks)

    @staticmethod
    def fetch_live_head_sha(**_: object) -> str:
        return _HEAD

    def fetch_required_checks_rollup(self, **_: object) -> list[dict[str, object]]:
        return self.checks


def _check(name: str, *, status: str = "COMPLETED", conclusion: str = "SUCCESS") -> dict[str, object]:
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion}


class TestTheCiRowReadsTheRequiredChecksOfTheGitHubPullRequest:
    REF = PrRef("acme-gh/factory", 12, "github")

    def _row(self, *checks: dict[str, object]) -> smoke_rubric.Entry:
        return ci_entry(_ChecksHost(*checks), self.REF)

    def test_required_checks_that_passed_make_the_row_worked(self) -> None:
        assert self._row(_check("test (3.13)"), _check("lint")).result == smoke_rubric.WORKED

    def test_a_failed_required_check_fails_the_row_and_names_the_check(self) -> None:
        row = self._row(_check("test (3.13)", conclusion="FAILURE"), _check("lint"))

        assert row.result == smoke_rubric.FAILED
        assert "test (3.13)" in row.evidence
        assert row.fix

    def test_checks_still_running_or_none_at_the_head_leave_the_row_not_testable(self) -> None:
        assert self._row(_check("test (3.13)", status="IN_PROGRESS", conclusion="")).result == smoke_rubric.NOT_TESTABLE
        assert self._row().result == smoke_rubric.NOT_TESTABLE
