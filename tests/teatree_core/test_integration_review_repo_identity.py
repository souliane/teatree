"""Two spellings of one declared GitLab project are one repo to the integration-review gate."""

import pytest

from teatree.core.gates.integration_review_gate import distinct_repos
from teatree.core.modelkit.project_repo_identity import project_repo_identity_for_ticket
from teatree.core.models import DeferredQuestion, PlanArtifact, PullRequest, ReviewEvidence, Ticket
from teatree.core.tasks import execute_retrospect
from tests.factories import MergeAuditFactory

pytestmark = pytest.mark.usefixtures("factory_scene")

_FULL_PATH = "example-group/tooling/example-factory"
_OTHER_NAMESPACE = "other-group/example-factory"
_SHA = "1" * 40
_MERGED_SHA = "1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a"


def _retro_recorded(repos: list[str]) -> Ticket:
    ticket = Ticket.objects.create(
        state=Ticket.State.RETRO_RECORDED,
        overlay="t3-teatree",
        repos=repos,
        extra={
            "forge_merge_evidence": {
                "slug": _FULL_PATH,
                "pr_id": 530,
                "merged_sha": _MERGED_SHA,
                "merged_by": "factory-bot",
            }
        },
    )
    PlanArtifact.record_bypass(ticket=ticket, plan_text="Nothing to grade.", recorded_by="owner")
    PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url=f"https://gitlab.com/{_FULL_PATH}/-/merge_requests/530",
        repo=_FULL_PATH,
        iid="530",
        state=PullRequest.State.MERGED,
    )
    return ticket


def _state(ticket: Ticket) -> str:
    return Ticket.objects.get(pk=ticket.pk).state


def _wedge_rows() -> list[str]:
    return list(DeferredQuestion.pending().filter(dedupe_marker__contains=":retro:").values_list("question", flat=True))


@pytest.mark.django_db
class TestOneProjectSpelledTwiceIsOneRepo:
    @pytest.mark.parametrize("repos", [["example-factory", _FULL_PATH], [_FULL_PATH, "example-factory"]])
    def test_a_ticket_naming_its_project_twice_is_delivered_without_an_integration_review(
        self, repos: list[str]
    ) -> None:
        ticket = _retro_recorded(repos)

        outcome = execute_retrospect.call(ticket.pk)

        assert outcome["ok"] is True
        assert _state(ticket) == Ticket.State.DELIVERED
        assert _wedge_rows() == []

    @pytest.mark.parametrize(
        ("repos", "asked_for"),
        [
            (["example-factory", _FULL_PATH], ["example-factory"]),
            ([_FULL_PATH, "example-factory", "teatree"], [_FULL_PATH, "teatree"]),
            ([" example-factory ", "", _FULL_PATH, "  "], ["example-factory"]),
            ([" teatree ", "", "example-factory", "  "], ["teatree", "example-factory"]),
        ],
        ids=[
            "one-project-twice",
            "first-spelling-kept-beside-another-project",
            "padded-spelling-folds-after-strip",
            "padded-and-blank-entries-as-before",
        ],
    )
    def test_the_recorder_asks_for_one_repo_per_project_in_the_first_spelling(
        self, repos: list[str], asked_for: list[str]
    ) -> None:
        assert distinct_repos(_retro_recorded(repos)) == asked_for

    def test_two_declared_projects_keep_their_integration_review_gate(self) -> None:
        ticket = _retro_recorded(["teatree", "example-factory"])

        execute_retrospect.call(ticket.pk)

        assert _state(ticket) == Ticket.State.RETRO_RECORDED
        [wedge] = _wedge_rows()
        assert "touches 2 repos (teatree, example-factory)" in wedge

    def test_the_same_basename_in_another_namespace_is_another_project(self) -> None:
        ticket = _retro_recorded(["example-factory", _OTHER_NAMESPACE])

        execute_retrospect.call(ticket.pk)

        assert _state(ticket) == Ticket.State.RETRO_RECORDED
        [wedge] = _wedge_rows()
        assert f"touches 2 repos (example-factory, {_OTHER_NAMESPACE})" in wedge

    def test_an_integration_review_recorded_with_the_spellings_the_ticket_uses_still_covers(self) -> None:
        ticket = _retro_recorded(["teatree", "example-factory"])
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="pass",
            head_sha=_SHA,
            repos=["teatree", "example-factory"],
            reviewed_heads=dict.fromkeys(["teatree", "example-factory"], _SHA),
        )
        identity = project_repo_identity_for_ticket(ticket)
        for repo in ("teatree", "example-factory"):
            spelled = identity.canonical(repo)
            MergeAuditFactory(clear__ticket=ticket, clear__slug=spelled, clear__reviewed_sha=_SHA, repo_slug=spelled)

        execute_retrospect.call(ticket.pk)

        assert _state(ticket) == Ticket.State.DELIVERED
        assert _wedge_rows() == []
