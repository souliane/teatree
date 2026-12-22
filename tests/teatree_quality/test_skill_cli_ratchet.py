"""Fitness function: skills don't regress to raw ``gh``/``glab``/``sentry-cli`` calls.

Forward-guard for the MCP-serves-everything migration. The
current raw-call surface is grandfathered as a per-item LEDGER
(``[tool.teatree.skill_cli_ratchet] baseline_file``); the gate turns RED only
when a NEW shell-out appears or a ledgered key no longer occurs (forced banking).

Load-bearing halves:

:class:`TestLiveTree` is the gate itself — no live raw call is un-grandfathered
and no ledger key is stale, and the committed ledger equals the live set.

:class:`TestUnknownCall` / :class:`TestForcedBanking` are the anti-vacuity
proofs: a NEW raw ``gh`` call not in the ledger is RED (named), a stale ledger
key is RED.

:class:`TestProhibitionAndPragma` proves the classifier does NOT flag a
prohibition example ("never ``gh pr merge``") or a ``mcp-ratchet: allow`` line —
the trap the migration must not invert.

:class:`TestCodeContext` proves a bare prose mention of ``gh`` is not an
invocation, only a fenced/inline-backtick command is.
"""

from pathlib import Path

import pytest

from teatree.quality import skill_cli_ratchet
from teatree.quality.skill_cli_ratchet import (
    ALLOW_PRAGMA,
    T3_MCP_COVERED,
    Ledger,
    RatchetConfig,
    RatchetReport,
    RawCall,
    build_report,
    find_raw_calls,
    is_already_migrated,
    is_prohibition,
    load_config,
    raw_calls_in,
    run,
    signatures_in_fragment,
    t3_signatures_in_fragment,
    update_baseline,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _plant_skill(root: Path, name: str, body: str) -> Path:
    path = root / "skills" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


_FENCED_CALL = "```bash\ngh issue create --title x --body y\n```\n"


class TestLiveTree:
    def test_live_tree_ledger_is_exact(self) -> None:
        config = load_config(_REPO_ROOT / "pyproject.toml")
        report = build_report(root=_REPO_ROOT, config=config)
        assert not report.failed, (
            f"{len(report.unknown_calls)} new raw call(s):\n"
            + "\n".join(report.summary_lines())
            + f"\n{len(report.stale_entries)} stale ledger entry(ies):\n"
            + "\n".join(report.stale_lines())
        )

    def test_committed_ledger_matches_live_set(self) -> None:
        config = load_config(_REPO_ROOT / "pyproject.toml")
        report = build_report(root=_REPO_ROOT, config=config)
        assert config.grandfathered == report.live_keys

    def test_ledger_is_non_empty(self) -> None:
        config = load_config(_REPO_ROOT / "pyproject.toml")
        assert config.grandfathered, "an empty ledger makes every live raw call an un-grandfathered RED"


class TestUnknownCall:
    def test_new_raw_call_not_in_ledger_is_red_and_named(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "probe/SKILL.md", _FENCED_CALL)
        report = build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset()))
        assert report.failed
        assert [call.key for call in report.unknown_calls] == ["skills/probe/SKILL.md::gh issue create"]
        assert "skills/probe/SKILL.md" in "\n".join(report.summary_lines())

    def test_grandfathered_call_is_not_flagged(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "probe/SKILL.md", _FENCED_CALL)
        config = RatchetConfig(grandfathered=frozenset({"skills/probe/SKILL.md::gh issue create"}))
        assert not build_report(root=tmp_path, config=config).failed


class TestForcedBanking:
    def test_stale_ledger_key_is_red(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "probe/SKILL.md", "no commands here\n")
        config = RatchetConfig(grandfathered=frozenset({"skills/probe/SKILL.md::gh issue create"}))
        report = build_report(root=tmp_path, config=config)
        assert report.failed
        assert report.stale_entries == ("skills/probe/SKILL.md::gh issue create",)
        assert "remove it from the ledger" in "\n".join(report.stale_lines())

    def test_migrated_call_leaves_a_stale_key(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "probe/SKILL.md", "Use `mcp__teatree__gitlab_issue` instead.\n")
        config = RatchetConfig(grandfathered=frozenset({"skills/probe/SKILL.md::gh issue view"}))
        assert build_report(root=tmp_path, config=config).failed


class TestProhibitionAndPragma:
    def test_prohibition_example_is_not_a_raw_call(self, tmp_path: Path) -> None:
        body = "Never merge by hand:\n\n```bash\ngh pr merge 5   # FORBIDDEN — mechanically refused\n```\n"
        _plant_skill(tmp_path, "probe/SKILL.md", body)
        assert build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset())).raw_calls == ()

    def test_allow_pragma_line_is_excluded(self, tmp_path: Path) -> None:
        body = f"    gh run watch  <!-- {ALLOW_PRAGMA}: ratified long-running exception -->\n"
        _plant_skill(tmp_path, "probe/SKILL.md", "```bash\n" + body + "```\n")
        assert build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset())).raw_calls == ()

    @pytest.mark.parametrize(
        "marker",
        [
            "forbidden",
            "mechanically refused",
            "out of scope",
            "not authorized",
            "never run",
            "never use",
            "not via",
            "raw `gh",
            "do not call",
            "must not run",
        ],
    )
    def test_markers_classify_as_prohibition(self, marker: str) -> None:
        assert is_prohibition(f"the rule: {marker} `gh pr merge` here")

    def test_absent_marker_is_not_prohibition(self) -> None:
        assert not is_prohibition("fetch the PR state with `gh pr view 5`")

    def test_ubiquitous_prose_word_is_not_a_marker(self) -> None:
        assert not is_prohibition("Never pull fresh tickets; fall back to `gh issue list` when down.")

    @pytest.mark.parametrize(
        "line",
        [
            "pass `action_held=…` when you run `t3 review-request post`",
            "read `forbidden_egress` before you run `t3 review-request post`",
            "read `egress-forbidden` before you run `t3 review-request post`",
        ],
    )
    def test_a_marker_inside_an_identifier_does_not_suppress(self, line: str) -> None:
        """A marker matching inside a symbol name would drop that line's raw calls from the ledger."""
        assert not is_prohibition(line)


class TestGenuineProhibitionStillIgnored:
    @pytest.mark.parametrize(
        "line",
        [
            "Never run raw `gh pr merge` here — the keystone owns the merge.\n",
            "The merge commands are out of scope: `gh pr merge` / `glab mr merge`.\n",
            "Never use `glab auth token` — it outputs help text, not the token.\n",
            "record it — never raw `glab mr approve` / `gh pr review`.\n",
            "Set a reviewer through review-request, not via `glab mr update --reviewer`.\n",
        ],
    )
    def test_prohibition_line_yields_no_raw_call(self, line: str) -> None:
        assert raw_calls_in(line, "skills/x.md") == []


class TestCodeContext:
    def test_prose_mention_of_command_is_not_flagged(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "probe/SKILL.md", "The gh CLI handles auth for you automatically.\n")
        assert find_raw_calls(tmp_path) == []

    def test_backticked_tool_name_alone_is_not_an_invocation(self) -> None:
        assert raw_calls_in("Prefer the `gh` tool over `glab` when possible.\n", "skills/x.md") == []

    def test_inline_backtick_command_is_flagged(self) -> None:
        calls = raw_calls_in("Read it with `gh pr view <N> --json state`.\n", "skills/x.md")
        assert [c.signature for c in calls] == ["gh pr view"]

    def test_fenced_comment_line_is_ignored(self) -> None:
        source = "```bash\n# gh api returns the title field\ngh issue view <N>\n```\n"
        assert [c.signature for c in raw_calls_in(source, "skills/x.md")] == ["gh issue view"]

    def test_mcp_tool_name_is_not_a_forge_cli_command(self) -> None:
        assert raw_calls_in("Call `mcp__teatree__gitlab_issue(url)` first.\n", "skills/x.md") == []


class TestSignatures:
    @pytest.mark.parametrize(
        ("fragment", "expected"),
        [
            ("gh issue view <N> --repo x/y", ["gh issue view"]),
            ("gh --repo souliane/teatree issue create --title x", ["gh issue create"]),
            ("glab mr list --source-branch b", ["glab mr list"]),
            ("gh api repos/x/y/issues", ["gh api"]),
            ("sentry-cli issues list", ["sentry-cli issues list"]),
            ("gh auth status", ["gh auth status"]),
        ],
    )
    def test_signature_extraction(self, fragment: str, expected: list[str]) -> None:
        assert signatures_in_fragment(fragment) == expected

    def test_bare_command_yields_no_signature(self) -> None:
        assert signatures_in_fragment("gh") == []

    def test_gh_cli_prose_is_not_a_signature(self) -> None:
        assert signatures_in_fragment("the gh CLI isn't available here") == []

    def test_gh_cli_prose_does_not_shadow_a_real_call_on_the_line(self) -> None:
        assert signatures_in_fragment("the gh CLI: run gh pr view <N>") == ["gh pr view"]

    @pytest.mark.parametrize(
        ("fragment", "expected"),
        [
            ("/usr/bin/gh pr list --state all", ["gh pr list"]),
            ("./gh pr view <N>", ["gh pr view"]),
            ("command gh issue view <N>", ["gh issue view"]),
        ],
    )
    def test_path_and_prefix_forms_extract_signature(self, fragment: str, expected: list[str]) -> None:
        assert signatures_in_fragment(fragment) == expected


class TestLedgerConfig:
    def test_baseline_file_resolves_relative_to_pyproject(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text(
            '[tool.teatree.skill_cli_ratchet]\nbaseline_file = "sub/ledger.txt"\n', encoding="utf-8"
        )
        assert Ledger.path_for(tmp_path / "pyproject.toml") == tmp_path / "sub" / "ledger.txt"

    def test_missing_baseline_file_yields_empty_config(self, tmp_path: Path) -> None:
        config = load_config(tmp_path / "pyproject.toml")
        assert config.grandfathered == frozenset()

    def test_ledger_round_trips_ignoring_comments_and_blanks(self, tmp_path: Path) -> None:
        ledger = tmp_path / "ledger.txt"
        Ledger.write(ledger, ["skills/b.md::gh pr view", "skills/a.md::gh issue view"])
        assert Ledger.load(ledger) == frozenset({"skills/a.md::gh issue view", "skills/b.md::gh pr view"})

    def test_write_is_sorted_and_deduplicated(self, tmp_path: Path) -> None:
        ledger = tmp_path / "ledger.txt"
        Ledger.write(ledger, ["skills/z.md::gh x", "skills/a.md::gh x", "skills/a.md::gh x"])
        body = [line for line in ledger.read_text(encoding="utf-8").splitlines() if not line.startswith("#")]
        assert body == ["skills/a.md::gh x", "skills/z.md::gh x"]


class TestCollisionPin:
    def test_disjoint_ledger_edits_union_stays_green(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "a/SKILL.md", "```bash\ngh pr view <N>\n```\n")
        _plant_skill(tmp_path, "b/SKILL.md", "```bash\ngh pr list --state open\n```\n")
        key_a, key_b = "skills/a/SKILL.md::gh pr view", "skills/b/SKILL.md::gh pr list"
        union = build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset({key_a, key_b})))
        assert not union.failed
        partial = build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset({key_a})))
        assert partial.failed
        assert [c.key for c in partial.unknown_calls] == [key_b]


def _make_repo(root: Path, *, grandfathered: list[str], with_call: bool) -> None:
    (root / "pyproject.toml").write_text(
        '[tool.teatree.skill_cli_ratchet]\nbaseline_file = "ledger.txt"\n', encoding="utf-8"
    )
    Ledger.write(root / "ledger.txt", grandfathered)
    if with_call:
        _plant_skill(root, "probe/SKILL.md", _FENCED_CALL)


class TestRunner:
    def test_run_exits_zero_when_ledger_exact(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _make_repo(tmp_path, grandfathered=["skills/probe/SKILL.md::gh issue create"], with_call=True)
        assert run(tmp_path) == 0
        assert "OK" in capsys.readouterr().out

    def test_run_exits_nonzero_and_names_new_call(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _make_repo(tmp_path, grandfathered=[], with_call=True)
        assert run(tmp_path) == 1
        assert "skills/probe/SKILL.md" in capsys.readouterr().out

    def test_run_exits_nonzero_on_stale_entry(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _make_repo(tmp_path, grandfathered=["skills/gone/SKILL.md::gh issue view"], with_call=False)
        assert run(tmp_path) == 1
        assert "remove it from the ledger" in capsys.readouterr().out

    def test_update_baseline_rewrites_ledger_to_live_set(self, tmp_path: Path) -> None:
        _make_repo(tmp_path, grandfathered=["skills/gone/SKILL.md::gh issue view"], with_call=True)
        assert update_baseline(tmp_path) == 0
        assert load_config(tmp_path / "pyproject.toml").grandfathered == frozenset(
            {"skills/probe/SKILL.md::gh issue create"}
        )

    def test_update_baseline_reports_missing_config(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        (tmp_path / "pyproject.toml").write_text("[tool.teatree]\n", encoding="utf-8")
        assert update_baseline(tmp_path) == 1
        assert "no [tool.teatree.skill_cli_ratchet]" in capsys.readouterr().out

    def test_repo_root_resolves_to_a_real_pyproject(self) -> None:
        assert (skill_cli_ratchet._repo_root() / "pyproject.toml").is_file()


class TestDegradation:
    def test_main_on_real_tree_is_green(self) -> None:
        assert skill_cli_ratchet._main([]) == 0

    def test_read_unreadable_path_yields_empty(self, tmp_path: Path) -> None:
        assert skill_cli_ratchet._read(tmp_path / "missing.md") == ""

    def test_load_missing_ledger_is_empty(self, tmp_path: Path) -> None:
        assert Ledger.load(tmp_path / "absent.txt") == frozenset()

    def test_no_skills_dir_yields_no_calls(self, tmp_path: Path) -> None:
        assert find_raw_calls(tmp_path) == []


class TestReportShape:
    def test_summary_only_covers_unknown_calls(self) -> None:
        calls = (
            RawCall(path="skills/a.md", signature="gh pr view", line_no=3, text="gh pr view"),
            RawCall(path="skills/b.md", signature="gh issue view", line_no=4, text="gh issue view"),
        )
        report = RatchetReport(raw_calls=calls, grandfathered=frozenset({"skills/a.md::gh pr view"}))
        assert len(report.summary_lines()) == 1
        assert "skills/b.md" in report.summary_lines()[0]

    def test_duplicate_signature_in_file_collapses_to_one_unknown(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "probe/SKILL.md", "```bash\ngh pr view 1\ngh pr view 2\n```\n")
        report = build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset()))
        assert [c.key for c in report.unknown_calls] == ["skills/probe/SKILL.md::gh pr view"]


class TestNearbyLineMarkerDoesNotSuppress:
    """A real call stays DETECTED when a ubiquitous prohibition word is nearby.

    The old ±2-line window swallowed real call sites that merely sat near common
    prose words (`never`, `don't`, `do not`, `instead of`).
    """

    @pytest.mark.parametrize("marker", ["never", "don't", "do not", "instead of", "not available"])
    def test_real_call_with_marker_on_prior_line_is_detected(self, marker: str) -> None:
        body = f"```bash\n# {marker} pull fresh tickets\ngh pr list --state open\n```\n"
        assert [c.signature for c in raw_calls_in(body, "skills/x.md")] == ["gh pr list"]

    @pytest.mark.parametrize("marker", ["never", "don't", "do not", "instead of"])
    def test_real_call_with_marker_on_following_line_is_detected(self, marker: str) -> None:
        body = f"```bash\ngh pr list --state open\n# {marker} do that\n```\n"
        assert [c.signature for c in raw_calls_in(body, "skills/x.md")] == ["gh pr list"]

    def test_fallback_call_beside_unrelated_never_clause_same_line_is_detected(self) -> None:
        line = "fall back to `gh issue list` when the MCP server is down. Never pull fresh tickets.\n"
        assert [c.signature for c in raw_calls_in(line, "skills/wip/SKILL.md")] == ["gh issue list"]

    def test_recipe_call_with_never_merge_on_following_line_is_detected(self) -> None:
        body = "search `gh pr list --search x` or git log.\nOr mark it a never-merge dev override.\n"
        assert "gh pr list" in [c.signature for c in raw_calls_in(body, "skills/workspace/SKILL.md")]


class TestPathAndPrefixProbesDetected:
    @pytest.mark.parametrize(
        "body",
        [
            "Run `gh pr list --state open`.\n",
            "```bash\ngh pr list --state open\n```\n",
            "```bash\nx=$(gh pr list --state open)\n```\n",
            '```python\nBash(command="gh pr list --state open")\n```\n',
            "```bash\ncat <<EOF\ngh pr list --state open\nEOF\n```\n",
            "```bash\ngh pr list \\\n  --state open\n```\n",
            "```bash\ncommand gh pr list --state open\n```\n",
            "```bash\n/usr/bin/gh pr list --state open\n```\n",
            "```bash\n./gh pr list --state open\n```\n",
        ],
    )
    def test_probe_form_is_detected(self, body: str) -> None:
        assert "gh pr list" in [c.signature for c in raw_calls_in(body, "skills/x.md")]


class TestT3Lane:
    """The narrow lane over teatree's OWN CLI: only MCP-served pairs are findings."""

    def test_mcp_served_pair_is_flagged(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "probe/SKILL.md", "```bash\nt3 teatree ticket merge 42\n```\n")
        report = build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset()))
        assert [call.key for call in report.unknown_calls] == ["skills/probe/SKILL.md::t3 ticket merge"]

    @pytest.mark.parametrize(
        "invocation",
        ["t3 ticket merge 42", "t3 teatree ticket merge 42", "t3 <overlay> ticket merge <clear_id>"],
    )
    def test_the_overlay_word_never_shifts_the_match(self, invocation: str) -> None:
        body = f"```bash\n{invocation}\n```\n"
        assert [c.signature for c in raw_calls_in(body, "skills/x.md")] == ["t3 ticket merge"]

    @pytest.mark.parametrize(
        "invocation",
        [
            "t3 teatree worktree provision --ticket 42",
            "t3 doctor check",
            "t3 teatree run tests",
            "t3 teatree db refresh",
            "t3 teatree review approve-on-behalf acme/w!7",
            "t3 setup",
        ],
    )
    def test_a_command_kept_for_a_recorded_reason_is_not_a_finding(self, invocation: str) -> None:
        assert raw_calls_in(f"```bash\n{invocation}\n```\n", "skills/x.md") == []

    def test_a_command_with_no_tool_and_no_recorded_reason_is_a_finding(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "probe/SKILL.md", "```bash\nt3 teatree frobnicate now --fast\n```\n")
        report = build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset()))
        assert [call.key for call in report.unknown_calls] == ["skills/probe/SKILL.md::t3 frobnicate now"]
        assert "T3_CLI_ONLY" in report.summary_lines()[0]

    @pytest.mark.parametrize(
        "text",
        [
            "Load `/t3:code` and `t3:review` first.\n",
            "```text\n2. **Investigate the t3 overlay/core code** to find WHY it failed.\n```\n",
            "Read it with `t3 … list --json`.\n",
        ],
    )
    def test_a_skill_name_or_prose_after_t3_is_not_a_command(self, text: str) -> None:
        assert raw_calls_in(text, "skills/x.md") == []

    def test_a_factory_host_reference_keeps_its_commands(self) -> None:
        body = "```bash\nt3 <overlay> questions answer-as-owner 7 'yes'\nt3 teatree frobnicate now\n```\n"
        assert raw_calls_in(body, "skills/interactive/references/factory-host-session.md") == []
        assert raw_calls_in(body, "skills/interactive/SKILL.md") != []

    def test_every_mapped_tool_name_is_snake_case_and_unprefixed(self) -> None:
        for pair, tool in T3_MCP_COVERED.items():
            assert not tool.startswith("mcp__"), f"{pair} maps to a prefixed name; the message adds the prefix"
            assert tool == tool.lower()

    def test_message_names_the_tool_and_asks_for_a_demotion(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "probe/SKILL.md", "```bash\nt3 teatree notify send 'hi'\n```\n")
        report = build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset()))
        message = report.summary_lines()[0]
        assert "mcp__teatree__notify_user" in message
        assert "demote it rather than delete it" in message

    def test_prohibition_example_is_not_a_t3_finding(self, tmp_path: Path) -> None:
        body = "```bash\nt3 teatree ticket merge 42   # FORBIDDEN — never run this by hand\n```\n"
        _plant_skill(tmp_path, "probe/SKILL.md", body)
        assert build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset())).raw_calls == ()

    def test_allow_pragma_excludes_a_t3_line(self, tmp_path: Path) -> None:
        body = f"```bash\nt3 teatree tasks list  <!-- {ALLOW_PRAGMA}: ratified -->\n```\n"
        _plant_skill(tmp_path, "probe/SKILL.md", body)
        assert build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset())).raw_calls == ()

    def test_prose_mention_outside_code_is_not_an_invocation(self) -> None:
        assert raw_calls_in("the t3 ticket merge step is gated\n", "skills/x.md") == []

    def test_inline_backticked_call_is_detected(self) -> None:
        line = "Read the queue with `t3 <overlay> tasks list` before dispatching.\n"
        assert [c.signature for c in raw_calls_in(line, "skills/x.md")] == ["t3 tasks list"]

    def test_signature_helper_returns_empty_for_a_command_kept_for_a_reason(self) -> None:
        assert t3_signatures_in_fragment("t3 doctor check") == []


class TestAlreadyMigrated:
    """An MCP-first line keeping its CLI fallback is DONE — never ledgered as debt."""

    def test_line_naming_the_tool_is_not_a_finding(self) -> None:
        line = "Read it with `mcp__teatree__task_list`; fall back to `t3 <overlay> tasks list` if not connected.\n"
        assert raw_calls_in(line, "skills/x.md") == []

    def test_line_naming_a_different_tool_is_still_a_finding(self) -> None:
        line = "Use `mcp__teatree__task_list`, then merge it with `t3 <overlay> ticket merge <id>`.\n"
        assert [c.signature for c in raw_calls_in(line, "skills/x.md")] == ["t3 ticket merge"]

    def test_migration_removes_the_finding_so_the_floor_shrinks(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "probe/SKILL.md", "Queue: `t3 <overlay> tasks list`.\n")
        before = build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset()))
        assert [c.key for c in before.unknown_calls] == ["skills/probe/SKILL.md::t3 tasks list"]

        _plant_skill(tmp_path, "probe/SKILL.md", "Queue: `mcp__teatree__task_list`, else `t3 <overlay> tasks list`.\n")
        after = build_report(root=tmp_path, config=RatchetConfig(grandfathered=frozenset()))
        assert after.raw_calls == ()

    def test_is_already_migrated_ignores_an_unmapped_signature(self) -> None:
        assert not is_already_migrated("`mcp__teatree__task_list` and `gh pr list`", "gh pr list")

    def test_mcp_sentence_above_a_fenced_block_clears_the_site(self) -> None:
        """The house style cannot put an MCP name inside a ```bash fence — it is not shell."""
        body = (
            "Prefer the `mcp__teatree__pr_create` MCP tool; fall back to the CLI when it is not connected:\n"
            "\n"
            "```bash\n"
            "t3 <overlay> pr create <ticket-id>\n"
            "```\n"
        )
        assert raw_calls_in(body, "skills/x.md") == []

    def test_a_tool_name_too_far_above_does_not_clear_the_site(self) -> None:
        body = "`mcp__teatree__pr_create`\n" + "\nfiller\n" * 6 + "```bash\nt3 <overlay> pr create x\n```\n"
        assert [c.signature for c in raw_calls_in(body, "skills/x.md")] == ["t3 pr create"]

    def test_one_sentence_above_a_fence_clears_every_command_in_it(self) -> None:
        """Lookback is measured from the fence opener, so a long block is not half-cleared."""
        body = (
            "Prefer the `mcp__teatree__config_setting_set` MCP tool; else the CLI:\n"
            "\n"
            "```bash\n"
            "t3 <overlay> config_setting set a 1\n"
            "t3 <overlay> config_setting set b 2\n"
            "t3 <overlay> config_setting set c 3\n"
            "t3 <overlay> config_setting set d 4\n"
            "t3 <overlay> config_setting set e 5\n"
            "t3 <overlay> config_setting set f 6\n"
            "```\n"
        )
        assert raw_calls_in(body, "skills/x.md") == []

    def test_a_different_tool_above_does_not_clear_the_site(self) -> None:
        body = "Prefer `mcp__teatree__task_list`.\n\n```bash\nt3 <overlay> pr create x\n```\n"
        assert [c.signature for c in raw_calls_in(body, "skills/x.md")] == ["t3 pr create"]


_AUTHOR_CARVE_OUT = "authored under a non-owner credential"


def _recipes_missing_the_author_carve_out(root: Path) -> list[str]:
    recipes = {call.path for call in find_raw_calls(root) if call.signature == "glab mr create"}
    return sorted(path for path in recipes if _AUTHOR_CARVE_OUT not in (root / path).read_text(encoding="utf-8"))


class TestARawMrCreateRecipeCarriesTheAuthorCarveOut:
    """``glab`` writes as the machine's default login (the owner), and a forge bars an author approving their own MR.

    A skill that documents the raw create therefore says, in the same file, that a repo whose MRs
    are authored under a non-owner credential never takes it; without that, the recipe is read as
    the way to open an MR on such a repo, and the MR is one nobody can approve.
    """

    def test_every_live_skill_documenting_the_raw_create_names_the_carve_out(self) -> None:
        assert _recipes_missing_the_author_carve_out(_REPO_ROOT) == []

    def test_the_live_scan_does_find_a_raw_create_recipe(self) -> None:
        assert any(call.signature == "glab mr create" for call in find_raw_calls(_REPO_ROOT))

    def test_a_recipe_without_the_carve_out_is_named(self, tmp_path: Path) -> None:
        _plant_skill(tmp_path, "ship.md", "```bash\nglab mr create --title t\n```\n")

        assert _recipes_missing_the_author_carve_out(tmp_path) == ["skills/ship.md"]

    def test_a_recipe_beside_the_carve_out_passes(self, tmp_path: Path) -> None:
        body = f"On a repo {_AUTHOR_CARVE_OUT}, never run `glab mr create`.\n```bash\nglab mr create --title t\n```\n"
        _plant_skill(tmp_path, "ship.md", body)

        assert _recipes_missing_the_author_carve_out(tmp_path) == []


def test_a_tool_cli_reference_is_not_mistaken_for_a_subcommand() -> None:
    assert signatures_in_fragment("glab CLI") == []
    assert signatures_in_fragment("glab mr view 7") == ["glab mr view"]
