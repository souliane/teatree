"""Anti-vacuity + collision-pin for the shared per-file deferred-import peg ledger.

The real-tree gate lives in the intra-core / intra-loop ratchet test files; this
file proves the shared machinery (``teatree.quality.deferred_imports``) is neither vacuous nor
over-blocking, and pins the concurrent-merge property the per-file keying buys:
two disjoint peg bumps merged together keep the gate green — the scenario a
single repo-wide ``_FROZEN`` integer went red on (two independent +1s cannot
union into +2).
"""

from pathlib import Path

from teatree.quality.deferred_imports import (
    DEFERRED_IMPORT_LEDGER,
    count_deferred_imports,
    diff_pegs,
    load_pegs,
    package_deferred_imports,
    per_file_counts,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LEDGER = _REPO_ROOT / DEFERRED_IMPORT_LEDGER


class TestCountDeferredImports:
    def test_counts_only_function_scoped_matching_prefix(self, tmp_path: Path) -> None:
        src = tmp_path / "m.py"
        src.write_text(
            "from teatree.core.a import x\n"  # module scope: not counted
            "import os\n"
            "def f():\n"
            "    from teatree.core.b import y\n"  # function scope, matches: +1
            "    from teatree.other import z\n"  # function scope, wrong prefix: not counted
            "    import teatree.core.c\n",  # function-scope import, matches: +1
            encoding="utf-8",
        )
        assert count_deferred_imports(src, "teatree.core") == 2

    def test_zero_when_no_deferred_match(self, tmp_path: Path) -> None:
        src = tmp_path / "m.py"
        src.write_text("from teatree.core.a import x\ndef f():\n    return 1\n", encoding="utf-8")
        assert count_deferred_imports(src, "teatree.core") == 0

    def test_counts_only_real_source_files(self, tmp_path: Path) -> None:
        src = tmp_path / "source.py"
        src.write_text("def load():\n    import teatree.core.a\n", encoding="utf-8")
        alias = tmp_path / "alias.py"
        alias.symlink_to(src)
        directory = tmp_path / "python_dir.py"
        directory.mkdir()
        assert per_file_counts([alias, src], "teatree.core", repo_root=tmp_path.resolve()) == {"source.py": 1}
        assert per_file_counts([directory], "teatree.core", repo_root=tmp_path.resolve()) == {}

    def test_a_sibling_package_sharing_the_prefix_is_not_counted(self, tmp_path: Path) -> None:
        """A sibling package sharing the prefix is a different tach node.

        A bare `startswith` read `teatree.loops` as inside `teatree.loop`, so a
        cross-package import was charged to a ratchet that does not govern it and the
        file's peg had to absorb an edge it never made.

        Both halves are load-bearing: without the second the predicate could pass by
        counting nothing at all.
        """
        src = tmp_path / "m.py"
        src.write_text(
            "def f():\n"
            "    from teatree.loops.enable_verdict import EnablePlanes\n"  # sibling package
            "    import teatree.loopsy\n"  # sibling module, same collision shape
            "    from teatree.loop.scanners.base import ScanSignal\n",  # genuinely intra-package
            encoding="utf-8",
        )

        assert count_deferred_imports(src, "teatree.loop") == 1
        assert count_deferred_imports(src, "teatree.loops") == 1


class TestDiffPegsAntiVacuity:
    def test_over_peg_is_flagged_and_named(self) -> None:
        drift = diff_pegs({"src/a.py": 4}, {"src/a.py": 3})
        assert drift.over_peg == (("src/a.py", 4, 3),)
        assert not drift.ok
        assert "src/a.py" in "\n".join(drift.over_lines())

    def test_under_peg_is_not_drift(self) -> None:
        # Severing an edge is the improvement the ledger exists to encourage, so
        # a count below its peg is clean. Lowering the entry banks the headroom
        # and stays welcome; nothing compels it.
        assert diff_pegs({"src/a.py": 2}, {"src/a.py": 3}).ok

    def test_exact_match_is_ok(self) -> None:
        assert diff_pegs({"src/a.py": 3}, {"src/a.py": 3}).ok

    def test_unlisted_file_with_a_deferral_pegs_at_zero(self) -> None:
        drift = diff_pegs({"src/new.py": 1}, {})
        assert drift.over_peg == (("src/new.py", 1, 0),)

    def test_stale_peg_with_no_live_deferral_is_ok(self) -> None:
        assert diff_pegs({}, {"src/gone.py": 2}).ok


class TestCollisionPin:
    def test_two_disjoint_peg_bumps_merge_green(self) -> None:
        # PR-A pegs file_a to match its new deferral; PR-B pegs file_b. git unions
        # the two independent TOML keys, and the merged live tree carries both
        # deferrals -> green.
        merged_live = {"src/a.py": 1, "src/b.py": 1, "src/base.py": 5}
        merged_pegs = {"src/a.py": 1, "src/b.py": 1, "src/base.py": 5}
        assert diff_pegs(merged_live, merged_pegs).ok
        # Non-vacuity: with only ONE PR's peg edit, the merged tree is RED — the
        # other file over-pegs. So the green above is the union doing the work.
        partial_pegs = {"src/a.py": 1, "src/base.py": 5}
        assert diff_pegs(merged_live, partial_pegs).over_peg == (("src/b.py", 1, 0),)


class TestPegTablesLoad:
    def test_both_tables_present_and_nonempty(self) -> None:
        assert load_pegs("intra_core", toml_path=_LEDGER)
        assert load_pegs("intra_loop", toml_path=_LEDGER)

    def test_committed_pegs_have_no_live_drift(self) -> None:
        # Cutover smoke on the real tree: both committed peg maps equal the live
        # per-file deferred-import counts exactly (no headroom, no stale pegs).
        assert diff_pegs(
            package_deferred_imports(_REPO_ROOT, "intra_core"),
            load_pegs("intra_core", toml_path=_LEDGER),
        ).ok
        assert diff_pegs(
            package_deferred_imports(_REPO_ROOT, "intra_loop"),
            load_pegs("intra_loop", toml_path=_LEDGER),
        ).ok
