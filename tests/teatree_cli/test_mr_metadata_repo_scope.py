"""A product's MR-metadata rules govern only repos whose own CI runs them.

Workspace OWNERSHIP and MR-metadata POLICY are different axes. The target-keyed
``t3 tool validate-mr`` path resolves the overlay through ``get_workspace_repos``
— ownership — and then grades the MR under that overlay's rules, so every
declared repo inherits the ticket/type policy whether or not its CI runs a
``check-title`` job. ``example-group/skills`` runs none, so its titles are free.

VISIBILITY is a third, independent axis (the forge's own answer). The guard below pins
that narrowing the policy scope leaves it resolving ``example-group/*`` as PRIVATE.
"""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from teatree.cli import app
from teatree.config.repos_row import declared_row
from teatree.hooks import _repo_visibility
from teatree.hooks.publish_destination import Destination, is_public_destination
from tests._declared_repos import declaring, entry, pin_row

runner = CliRunner()

# A title with a type the product does not allow, and no ticket.
SKILLS_TITLE = "docs(export): explain the invoice columns"
SKILLS_DESCRIPTION = f"{SKILLS_TITLE}\n\n## What\nDocument it.\n\n## Why\nIt was undocumented."


def _validate_mr(repo: str) -> "object":
    payload = json.dumps({"title": SKILLS_TITLE, "description": SKILLS_DESCRIPTION})
    return runner.invoke(app, ["tool", "validate-mr", "--repo", repo], input=payload)


class TestPolicyScopeFollowsTheRepoOwnCi:
    def test_skills_repo_is_not_graded_by_factory_rules(self) -> None:
        result = _validate_mr("example-group/skills")

        assert result.exit_code == 0, result.output

    @pytest.mark.parametrize(
        ("slug", "governed"),
        [
            ("example-group/skills", False),
            ("example-group/tooling/billingapi", False),
            ("example-group/tooling/example-factory", False),
            ("example-group/charts", False),
            ("example-group/infra", False),
            ("some-unowned-org/skills", False),
        ],
    )
    def test_scope_matches_each_repo_own_ci(self, slug: str, *, governed: bool) -> None:
        assert declared_row().governs_mr_metadata(slug) is governed

    def test_unresolved_target_keeps_the_full_policy(self) -> None:
        # The cwd-keyed path names no target; narrowing must never fail open there.
        assert declared_row().governs_mr_metadata("") is True


_UNTYPED = "Update the readme"


def _graded(repo: str) -> bool:
    payload = json.dumps({"title": _UNTYPED, "description": f"{_UNTYPED}\n\n## What\nIt.\n\n## Why\nIt was stale."})
    return runner.invoke(app, ["tool", "validate-mr", "--repo", repo], input=payload).exit_code != 0


class TestTheTitleRuleGradesOnlyTheDeclaredRepos:
    def test_a_declared_repo_is_graded_and_another_is_not(self) -> None:
        with declaring([entry("product", "acme/product", enforces_mr_metadata=True)]):
            assert _graded("acme/product")
            assert not _graded("acme/elsewhere")

    def test_an_unread_table_keeps_the_full_policy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(monkeypatch, None, readable=False)

        assert declared_row().governs_mr_metadata("acme/elsewhere")


_PRIVATE_GROUP = "gitlab.com/example-group"
_PUBLIC_UPSTREAM = "github.com/souliane/teatree"
_SKILLS = Destination(slug="example-group/skills", via="flag", forge="gitlab")


class TestVisibilityAxisIsUntouched:
    """The regression to fear: a narrowed policy scope flipping a repo to public."""

    @pytest.fixture(autouse=True)
    def _isolated_cache(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_repo_visibility, "_visibility_cache_path", lambda: tmp_path / "visibility-cache.json")

    @staticmethod
    def _forge_answers(monkeypatch: pytest.MonkeyPatch, *, private_group: str | None) -> None:
        def answer(slug: str) -> str | None:
            if slug == _PUBLIC_UPSTREAM:
                return "PUBLIC"
            return "PRIVATE" if private_group and slug.startswith(f"{private_group}/") else None

        monkeypatch.setattr(_repo_visibility, "probe_visibility", answer)

    def test_a_repo_outside_the_policy_scope_is_still_private(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._forge_answers(monkeypatch, private_group=_PRIVATE_GROUP)

        assert declared_row().governs_mr_metadata(_SKILLS.slug) is False
        assert is_public_destination(_SKILLS) is False

    def test_without_the_forge_proving_it_the_same_repo_reads_public(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._forge_answers(monkeypatch, private_group=None)

        assert is_public_destination(_SKILLS) is True

    def test_the_visibility_resolver_can_still_say_public(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._forge_answers(monkeypatch, private_group=_PRIVATE_GROUP)
        upstream = Destination(slug="souliane/teatree", via="flag", forge="github")

        assert is_public_destination(upstream) is True
