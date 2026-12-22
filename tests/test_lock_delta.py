"""Tests for the weekly lock-refresh delta classifier.

The refresh pull request's body says whether every move is patch-level inside its pinned series (merge on green) or
crosses a boundary (review required). The classifier is the seam that tells those apart, so its FALSE verdicts are
the tests that matter: a minor move, a major move, and a version string it cannot parse must all withhold the
patch-only verdict. A classifier that only ever says ``true`` guards nothing.

``scripts/ci/lock_delta.py`` imports no ``teatree``: it classifies the resolve
before the job materialises any environment, so reaching into the package would
pull a full install ahead of that step.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci.lock_delta import Level, Move, auto_merge_safe, classify, compute_delta, main, parse_lock, render_body

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "ci" / "lock_delta.py"


def _lock(*packages: tuple[str, str]) -> str:
    header = 'version = 1\nrequires-python = ">=3.13"\n'
    blocks = "".join(f'\n[[package]]\nname = "{name}"\nversion = "{version}"\n' for name, version in packages)
    return header + blocks


def _write_lock(path: Path, *packages: tuple[str, str]) -> Path:
    path.write_text(_lock(*packages), encoding="utf-8")
    return path


class TestClassify:
    @pytest.mark.parametrize(
        ("before", "after", "expected"),
        [
            ("1.2.3", "1.2.4", Level.PATCH),
            ("6.0.7", "6.0.8", Level.PATCH),
            ("1.2", "1.2.1", Level.PATCH),
            ("2.0.0b1", "2.0.0", Level.PATCH),
            ("1.2.4", "1.2.3", Level.DOWNGRADE),
            ("6.0.7", "6.1", Level.MINOR),
            ("0.9.1", "0.10.0", Level.MINOR),
            ("1.2.3", "2.0.0", Level.MAJOR),
            ("2.0.0", "1.9.0", Level.DOWNGRADE),
            pytest.param("1.2.4-custom", "1.2.3-custom", Level.DOWNGRADE, id="non-pep440-falls-back-to-release"),
            pytest.param("2.0.0a1", "2.0.0.dev1", Level.DOWNGRADE, id="dev-release-sorts-before-alpha"),
            pytest.param("1!1.0.0", "2.0.0", Level.DOWNGRADE, id="epoch-outranks-release"),
        ],
    )
    def test_boundary_level(self, before: str, after: str, expected: Level) -> None:
        assert classify(before, after) is expected

    @pytest.mark.parametrize(("before", "after"), [("abc", "1.2.3"), ("1.2.3", ""), ("", "")])
    def test_unparsable_version_is_unknown_not_patch(self, before: str, after: str) -> None:
        assert classify(before, after) is Level.UNKNOWN


_COOLDOWN_DOWNGRADES = (("mcp", "2.3.0", "2.2.0"), ("tach", "0.35.2", "0.35.1"))


class TestDowngrade:
    @pytest.mark.parametrize(
        ("before", "after"), [("1.2.3.20261005", "1.2.3.20260901"), ("1.0.0.post1", "1.0.0"), ("2.0.0", "2.0.0rc1")]
    )
    def test_a_downgrade_past_the_third_segment_is_still_a_downgrade(self, before: str, after: str) -> None:
        assert classify(before, after) is Level.DOWNGRADE
        assert classify(after, before) is Level.PATCH

    def test_a_downgrade_withholds_auto_merge(self) -> None:
        before = parse_lock(_lock(*((name, old) for name, old, _ in _COOLDOWN_DOWNGRADES)))
        after = parse_lock(_lock(*((name, new) for name, _, new in _COOLDOWN_DOWNGRADES)))
        delta = compute_delta(before, after)
        assert [move.name for move in delta.blockers] == ["mcp", "tach"]
        assert auto_merge_safe(delta) is False

    def test_a_downgrade_leads_the_body(self) -> None:
        before = parse_lock(_lock(("aaa", "1.0.0"), *((name, old) for name, old, _ in _COOLDOWN_DOWNGRADES)))
        after = parse_lock(_lock(("aaa", "2.0.0"), *((name, new) for name, _, new in _COOLDOWN_DOWNGRADES)))
        body = render_body(compute_delta(before, after))
        assert "| --- | --- | --- | --- |\n| `mcp` | 2.3.0 | 2.2.0 | downgrade |\n| `tach`" in body
        verdict = body.split("### Version moves")[0]
        assert verdict.index("`mcp` 2.3.0 → 2.2.0") < verdict.index("`tach`") < verdict.index("`aaa`")
        assert "older release" in verdict


class TestComputeDelta:
    def test_reports_upgrades_additions_and_removals(self) -> None:
        before = parse_lock(_lock(("django", "6.0.7"), ("gone", "1.0.0")))
        after = parse_lock(_lock(("django", "6.0.8"), ("fresh", "2.0.0")))
        delta = compute_delta(before, after)
        assert delta.upgrades == (Move("django", "6.0.7", "6.0.8", Level.PATCH),)
        assert delta.added == (("fresh", "2.0.0"),)
        assert delta.removed == (("gone", "1.0.0"),)

    def test_unchanged_packages_are_not_moves(self) -> None:
        lock = parse_lock(_lock(("django", "6.0.7")))
        assert compute_delta(lock, lock).upgrades == ()

    def test_upgrades_are_ordered_most_severe_first(self) -> None:
        before = parse_lock(_lock(("a", "1.0.0"), ("b", "1.0.0"), ("c", "1.0.0")))
        after = parse_lock(_lock(("a", "1.0.1"), ("b", "2.0.0"), ("c", "1.1.0")))
        assert [move.name for move in compute_delta(before, after).upgrades] == ["b", "c", "a"]


class TestAutoMergeVerdict:
    def test_patch_only_resolve_is_safe(self) -> None:
        before = parse_lock(_lock(("django", "6.0.7")))
        after = parse_lock(_lock(("django", "6.0.8")))
        assert auto_merge_safe(compute_delta(before, after)) is True

    def test_a_feature_series_move_refuses_auto_merge(self) -> None:
        before = parse_lock(_lock(("django", "6.0.7")))
        after = parse_lock(_lock(("django", "6.1")))
        assert auto_merge_safe(compute_delta(before, after)) is False

    def test_a_major_move_refuses_auto_merge(self) -> None:
        before = parse_lock(_lock(("django", "6.0.7")))
        after = parse_lock(_lock(("django", "7.0.0")))
        assert auto_merge_safe(compute_delta(before, after)) is False

    def test_an_unparsable_version_refuses_auto_merge(self) -> None:
        before = parse_lock(_lock(("weird", "1.0.0")))
        after = parse_lock(_lock(("weird", "not-a-version")))
        assert auto_merge_safe(compute_delta(before, after)) is False

    def test_additions_and_removals_alone_stay_safe(self) -> None:
        before = parse_lock(_lock(("gone", "1.0.0")))
        after = parse_lock(_lock(("fresh", "2.0.0")))
        assert auto_merge_safe(compute_delta(before, after)) is True


class TestRenderBody:
    def test_names_every_move_and_the_enabled_verdict(self) -> None:
        before = parse_lock(_lock(("django", "6.0.7")))
        after = parse_lock(_lock(("django", "6.0.8")))
        body = render_body(compute_delta(before, after))
        assert "django" in body
        assert "6.0.7" in body
        assert "6.0.8" in body
        assert "verdict: patch-only" in body.lower()

    def test_names_the_boundary_crossing_package_when_review_is_required(self) -> None:
        before = parse_lock(_lock(("django", "6.0.7"), ("quiet", "1.0.0")))
        after = parse_lock(_lock(("django", "6.1"), ("quiet", "1.0.1")))
        body = render_body(compute_delta(before, after))
        assert "review required" in body.lower()
        assert "factory cold-reviews" in body
        assert "never refused" in body
        assert "django" in body
        assert "quiet" in body

    def test_rows_stay_contiguous_so_github_renders_a_table(self) -> None:
        before = parse_lock(_lock(("django", "6.0.7"), ("httpx", "0.28.1")))
        after = parse_lock(_lock(("django", "6.0.8"), ("httpx", "0.28.2")))
        body = render_body(compute_delta(before, after))
        assert "| --- | --- | --- | --- |\n| `django` | 6.0.7 | 6.0.8 | patch |\n| `httpx`" in body, (
            "A blank line between rows renders as literal pipes, not a table."
        )

    def test_states_what_moved_even_when_nothing_crosses_a_boundary(self) -> None:
        before = parse_lock(_lock(("gone", "1.0.0")))
        after = parse_lock(_lock(("fresh", "2.0.0")))
        body = render_body(compute_delta(before, after))
        assert "fresh" in body
        assert "gone" in body


class TestMain:
    def test_writes_the_body_and_a_true_verdict(self, tmp_path: Path) -> None:
        before = _write_lock(tmp_path / "before.lock", ("django", "6.0.7"))
        after = _write_lock(tmp_path / "after.lock", ("django", "6.0.8"))
        body, output = tmp_path / "body.md", tmp_path / "gh-output"
        exit_code = main(
            [
                "--before",
                str(before),
                "--after",
                str(after),
                "--body-out",
                str(body),
                "--github-output",
                str(output),
            ]
        )
        assert exit_code == 0
        assert "6.0.8" in body.read_text(encoding="utf-8")
        assert "auto-merge=true" in output.read_text(encoding="utf-8")

    def test_writes_a_false_verdict_on_a_feature_move(self, tmp_path: Path) -> None:
        before = _write_lock(tmp_path / "before.lock", ("django", "6.0.7"))
        after = _write_lock(tmp_path / "after.lock", ("django", "6.1"))
        body, output = tmp_path / "body.md", tmp_path / "gh-output"
        assert (
            main(
                [
                    "--before",
                    str(before),
                    "--after",
                    str(after),
                    "--body-out",
                    str(body),
                    "--github-output",
                    str(output),
                ]
            )
            == 0
        )
        assert "auto-merge=false" in output.read_text(encoding="utf-8")

    def test_a_missing_lockfile_fails_loud_and_writes_no_verdict(self, tmp_path: Path) -> None:
        after = _write_lock(tmp_path / "after.lock", ("django", "6.0.8"))
        body, output = tmp_path / "body.md", tmp_path / "gh-output"
        exit_code = main(
            [
                "--before",
                str(tmp_path / "absent.lock"),
                "--after",
                str(after),
                "--body-out",
                str(body),
                "--github-output",
                str(output),
            ]
        )
        assert exit_code != 0
        assert not output.exists() or "auto-merge=true" not in output.read_text(encoding="utf-8")

    def test_an_unparsable_lockfile_fails_loud(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        before = _write_lock(tmp_path / "before.lock", ("django", "6.0.7"))
        after = tmp_path / "after.lock"
        after.write_text("this is not = = toml", encoding="utf-8")
        exit_code = main(
            [
                "--before",
                str(before),
                "--after",
                str(after),
                "--body-out",
                str(tmp_path / "body.md"),
                "--github-output",
                str(tmp_path / "gh-output"),
            ]
        )
        assert exit_code != 0
        assert "::error::" in capsys.readouterr().err

    def test_runs_on_stdlib_alone(self, tmp_path: Path) -> None:
        before = _write_lock(tmp_path / "before.lock", ("django", "6.0.7"))
        after = _write_lock(tmp_path / "after.lock", ("django", "6.0.8"))
        completed = subprocess.run(
            [
                sys.executable,
                "-S",
                str(_SCRIPT),
                "--before",
                str(before),
                "--after",
                str(after),
                "--body-out",
                str(tmp_path / "body.md"),
                "--github-output",
                str(tmp_path / "gh-output"),
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=tmp_path,
        )
        assert completed.returncode == 0, completed.stderr
