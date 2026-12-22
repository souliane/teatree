"""The declared-trunk invariant: a repo's declared trunk must be a branch that exists.

The ``target_is_default_branch`` merge rule treats
``RepoSpec.default_branch`` as the single permitted merge target for a repo, so
a declared trunk that names a deleted branch does not degrade one decision — it
blocks and escalates every merge request on that repo, quoting a branch name
nobody can find.

``TestDeclaredTrunkIsNotATopicBranch`` is the always-on layer and is what makes
this file worth having: it is offline, deterministic, cannot be skipped, and
fails on the live table the moment somebody declares a topic branch as a trunk.

``TestDanglingDeclaredTrunkIsReported`` pins the literal invariant against
injected probes, so the RED case is proved without a network round trip.

``TestDeclaredTrunksResolveOnTheForge`` runs the real ``glab`` probe against a stand-in ``glab`` on ``PATH``,
so it needs neither the binary nor a forge.
"""

import os
from pathlib import Path
from urllib.parse import quote

import pytest

from teatree.seam_default import repos
from teatree.seam_default.declared_trunk import (
    dangling_declared_trunks,
    forge_branch_exists,
    topic_shaped_declared_trunks,
)
from tests._declared_repos import declare, entry


def _spec(name: str, default_branch: str) -> repos.RepoSpec:
    return repos.RepoSpec(
        name=name,
        default_branch=default_branch,
        project_path=f"example-group/{name}",
        owner=repos.RepoOwner.ENGINEERING,
        review=repos.REVIEWED_BY_FACTORY,
        enforces_mr_metadata=False,
    )


class _StandInForge:
    """A ``glab`` on ``PATH`` that answers branch reads from a list and records what it was asked."""

    def __init__(self, root: Path) -> None:
        self.held, self.log, self.outage = root / "held", root / "asked", root / "outage"
        self.held.write_text("")
        self.log.write_text("")
        glab = root / "glab"
        glab.write_text(
            "#!/bin/sh\n"
            '[ "$1" = api ] || exit 2\n'
            f'echo "$2" >> "{self.log}"\n'
            f'[ -e "{self.outage}" ] && echo "dial tcp: no route to host" >&2 && exit 1\n'
            f'grep -qxF -- "$2" "{self.held}" && exit 0\n'
            'echo "glab: 404 Branch Not Found (HTTP 404)" >&2\n'
            "exit 1\n"
        )
        glab.chmod(0o755)

    def holds(self, *specs: repos.RepoSpec) -> None:
        self.held.write_text(
            "".join(
                f"projects/{quote(spec.project_path, safe='')}/repository/branches/"
                f"{quote(spec.default_branch, safe='')}\n"
                for spec in specs
            )
        )

    def asked(self) -> list[str]:
        return self.log.read_text().splitlines()


@pytest.fixture
def forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _StandInForge:
    stand_in = _StandInForge(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return stand_in


class TestDeclaredTrunkIsNotATopicBranch:
    """A trunk is a single path segment; a ``<type>/`` namespace means topic branch.

    This runs against the LIVE table on every unit run — it is the layer that
    would have caught ``chore/tidy-imports`` at the moment it was
    written, with no forge access.
    """

    def test_no_declared_trunk_in_the_live_table_is_a_topic_branch(self) -> None:
        offenders = topic_shaped_declared_trunks()

        assert offenders == {}, (
            f"declared trunk(s) name a topic branch, which is deleted on merge: {offenders}. "
            "A trunk is a single path segment (main / master / development)."
        )

    def test_flags_a_topic_shaped_trunk(self) -> None:
        offenders = topic_shaped_declared_trunks([_spec("some-repo", "chore/tidy-imports")])

        assert offenders == {"some-repo": "chore/tidy-imports"}

    def test_accepts_a_single_segment_trunk(self) -> None:
        assert topic_shaped_declared_trunks([_spec("some-repo", "main")]) == {}


class TestDanglingDeclaredTrunkIsReported:
    """The literal invariant, driven by an injected existence probe."""

    def test_reports_a_trunk_the_probe_cannot_resolve(self) -> None:
        specs = [_spec("live-repo", "main"), _spec("dead-repo", "chore/tidy-imports")]

        offenders = dangling_declared_trunks(lambda spec: spec.default_branch == "main", specs)

        assert offenders == {"dead-repo": "chore/tidy-imports"}

    def test_reports_nothing_when_every_trunk_resolves(self) -> None:
        specs = [_spec("live-repo", "main"), _spec("other-repo", "master")]

        assert dangling_declared_trunks(lambda _spec: True, specs) == {}


class TestDeclaredTrunksResolveOnTheForge:
    """Every declared trunk is read as a branch of its project through ``glab``."""

    def test_every_declared_trunk_is_asked_and_a_missing_one_is_named(
        self, forge: _StandInForge, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        present = repos.declared_repos().specs
        declare(monkeypatch, [entry("gone-repo", "example-group/gone-repo", default_branch="release")])
        forge.holds(*present)

        assert dangling_declared_trunks(forge_branch_exists) == {"gone-repo": "release"}
        assert len(forge.asked()) == len(present) + 1 > 1

    def test_reports_a_trunk_the_forge_does_not_have(self, forge: _StandInForge) -> None:
        live, gone = _spec("live-repo", "main"), _spec("dead-repo", "release")
        forge.holds(live)

        assert dangling_declared_trunks(forge_branch_exists, [live, gone]) == {"dead-repo": "release"}
        assert forge.asked() == [
            "projects/example-group%2Flive-repo/repository/branches/main",
            "projects/example-group%2Fdead-repo/repository/branches/release",
        ]

    def test_a_forge_that_cannot_answer_is_not_a_missing_branch(self, forge: _StandInForge) -> None:
        forge.outage.touch()

        with pytest.raises(RuntimeError, match="could not answer"):
            forge_branch_exists(_spec("some-repo", "main"))
