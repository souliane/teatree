"""A self-improve ticket detects its stack from the overlay's own checkout, not the first customer repo cloned."""

from pathlib import Path
from unittest.mock import patch

import pytest

import teatree.ops
from teatree.agents.skill_bundle import resolve_skill_bundle
from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.clone_paths import dispatch_detection_root
from teatree.seam_default.overlay import DefaultOverlay
from tests.teatree_core.fleet._git_origin import init_with_origin

SELF_IMPROVE = {"source": "self_improve"}
BILLINGAPI_ISSUE = "https://gitlab.com/example-group/tooling/billingapi/-/work_items/5"
PHASES = ("planning", "coding")

pytestmark = pytest.mark.django_db


def _clone_root(tmp_path: Path) -> Path:
    billingapi = tmp_path / "billingapi"
    init_with_origin(billingapi, "https://gitlab.com/example-group/tooling/billingapi.git")
    (billingapi / "pyproject.toml").write_text('[project]\nname = "billingapi"\ndependencies = ["fastapi>=0.115"]\n')
    (tmp_path / "example-factory" / ".git").mkdir(parents=True)
    (tmp_path / "example-factory" / "manage.py").write_text("# django\n")
    return tmp_path


def _root(ticket: Ticket, clones: Path) -> Path | None:
    with patch("teatree.core.worktree.clone_paths.clone_root", return_value=clones):
        return dispatch_detection_root(ticket)


def _bundle(phase: str, root: Path | None) -> list[str]:
    return resolve_skill_bundle(
        phase=phase,
        overlay_skill_metadata=DefaultOverlay().get_skill_metadata(),
        detection_root=root,
    )


def _ticket(**fields: object) -> Ticket:
    return Ticket.objects.create(overlay="t3-teatree", **fields)


class TestSelfImproveRepo:
    def test_a_self_improve_ticket_with_no_checkout_detects_from_the_overlays_own_checkout(
        self, tmp_path: Path
    ) -> None:
        clones = _clone_root(tmp_path)

        root = _root(_ticket(extra=SELF_IMPROVE), clones)

        assert root is not None
        assert root.resolve() == Path(teatree.ops.__file__).resolve().parents[3]

    @pytest.mark.parametrize("phase", PHASES)
    def test_a_self_improve_dispatch_is_not_asked_for_fastapi(self, tmp_path: Path, phase: str) -> None:
        clones = _clone_root(tmp_path)

        bundle = _bundle(phase, _root(_ticket(extra=SELF_IMPROVE), clones))

        assert "ac-django" in bundle
        assert "fastapi" not in bundle

    @pytest.mark.parametrize(
        "extra", [{}, {"source": "intake"}, ["self_improve"]], ids=["empty", "other", "not-a-dict"]
    )
    def test_a_ticket_naming_no_repository_has_no_product_clone(self, tmp_path: Path, extra: object) -> None:
        clones = _clone_root(tmp_path)

        assert _root(_ticket(extra=extra), clones) is None

    def test_a_self_improve_ticket_with_a_worktree_detects_from_it(self, tmp_path: Path) -> None:
        clones = _clone_root(tmp_path)
        checkout = init_with_origin(tmp_path / "checkout", "https://example.com/acme/example-factory.git")
        ticket = _ticket(extra=SELF_IMPROVE)
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=ticket,
            repo_path="acme/example-factory",
            branch="b",
            extra={"worktree_path": str(checkout)},
        )

        assert _root(ticket, clones) == checkout

    @pytest.mark.parametrize(
        "fields",
        [{"repos": ["example-group/tooling/billingapi"]}, {"issue_url": BILLINGAPI_ISSUE}],
        ids=["own-repos", "issue-url"],
    )
    def test_a_self_improve_ticket_keeps_the_repo_it_names(self, tmp_path: Path, fields: dict[str, object]) -> None:
        clones = _clone_root(tmp_path)

        assert _root(_ticket(extra=SELF_IMPROVE, **fields), clones) == clones / "billingapi"

    def test_a_self_improve_ticket_of_an_unknown_overlay_resolves_none_never_a_customer_repo(
        self, tmp_path: Path
    ) -> None:
        clones = _clone_root(tmp_path)
        ticket = Ticket.objects.create(overlay="no-such-overlay", extra=SELF_IMPROVE)

        assert _root(ticket, clones) is None
