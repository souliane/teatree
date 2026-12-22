"""The four rules every e2e spec meets are written once, reached by every writer and reviewer, and held by review."""

import ast
import re
from collections.abc import Iterable
from pathlib import Path

from tests.conformance._src_tree import every_src_module, import_targets, python_files

_ROOT = Path(__file__).resolve().parents[2]
_HOME = "skills/e2e/SKILL.md"
_SECTION = "Four rules every spec meets"

_RULES = {
    "The tenant's language and roles.": "as the target tenant's users see it",
    "Test id first.": "A text or label locator is not the fallback",
    "Shared accounts are left as found.": "whether the test passed or failed",
    "Passed on its target before merge.": (
        "Local-only, skipped, missing, red, wrong-tenant or wrong-environment runs block merging; "
        "they cannot become follow-ups."
    ),
}

_POINTERS = (
    "agents/e2e-review.md",
    "agents/e2e.md",
    "skills/code/SKILL.md",
    "skills/e2e-review/SKILL.md",
    "skills/test/SKILL.md",
)

_TEXT_LOCATOR = re.compile(r"getBy(?:Text|Label|Placeholder)\(|getByRole\([^)]*name|hasText")
_TS_BLOCK = re.compile(r"^ *```(?:ts|typescript)\n(.*?)^ *```", re.MULTILINE | re.DOTALL)


def _words(relative: str) -> str:
    return " ".join((_ROOT / relative).read_text(encoding="utf-8").split())


def _instruction_files() -> list[Path]:
    return sorted([*(_ROOT / "skills").rglob("*.md"), *(_ROOT / "agents").rglob("*.md")])


def test_each_rule_is_written_in_the_e2e_skill_and_nowhere_else() -> None:
    section = (_ROOT / _HOME).read_text(encoding="utf-8").split(f"### {_SECTION}", 1)[1].split("\n### ", 1)[0]
    assert re.findall(r"^\d\. \*\*(.+?)\*\*", section, re.MULTILINE) == list(_RULES)
    names = [str(path.relative_to(_ROOT)) for path in _instruction_files()]
    for sentence in _RULES.values():
        assert [name for name in names if sentence in _words(name)] == [_HOME], sentence


def test_every_surface_that_writes_or_judges_a_spec_points_at_the_rules() -> None:
    assert [name for name in _POINTERS if _SECTION not in _words(name)] == []
    assert "HARD GATE H9" in _words("skills/review/SKILL.md")


def test_the_review_records_hold_for_a_breach_of_any_rule() -> None:
    review = _words("skills/e2e-review/SKILL.md")
    gate = review.split("**HARD GATE H9", 1)[1].split("### Weighted criteria", 1)[0]
    assert "A breach of any one records `hold`." in gate
    assert "It is not a nit, a should-fix, a note or `BLOCKED`" in gate
    assert "a record you cannot find or read means the spec was not run" in gate
    assert "all ten hard gates pass" in review


def test_no_example_an_author_copies_locates_by_text_or_label() -> None:
    offenders = [
        f"{path.relative_to(_ROOT)}: {line.strip()}"
        for path in _instruction_files()
        for block in _TS_BLOCK.findall(path.read_text(encoding="utf-8"))
        for line in block.splitlines()
        if _TEXT_LOCATOR.search(line)
    ]
    assert offenders == []


def test_rule_four_requires_deployed_backend_and_recorded_lane() -> None:
    section = _words(_HOME).split(f"### {_SECTION}", 1)[1].split(" ### ", 1)[0]
    assert "serve this change's frontend against that environment's API until the frontend is deployed" in section
    assert "Undeployed backend behaviour waits for deployment." in section
    assert "Record the lane's `--tenant` and `--target`" in section
    stale = "a stack running this change with that tenant's configuration"
    names = [str(path.relative_to(_ROOT)) for path in _instruction_files()]
    assert [name for name in names if stale in _words(name)] == []


def test_a_changed_spec_counts_on_its_leg_through_one_home() -> None:
    sources = {
        path.relative_to(_ROOT).as_posix(): path.read_text(encoding="utf-8") for path in python_files(_ROOT / "src")
    }
    assert [name for name, text in sources.items() if "SPEC_TARGETS = " in text] == [
        "src/teatree/core/modelkit/e2e_lane.py"
    ]
    assert [name for name, text in sources.items() if "def uncovered(self, legs" in text] == [
        "src/teatree/core/models/e2e_mandatory_run.py"
    ]
    users = sorted(name for name, text in sources.items() if ".satisfies(" in text)
    assert users == ["src/teatree/core/gates/dod_gate.py", "src/teatree/core/models/e2e_mandatory_run.py"]


def _src_users(needle: str) -> list[str]:
    return sorted(
        path.relative_to(_ROOT).as_posix()
        for path in python_files(_ROOT / "src")
        if needle in path.read_text(encoding="utf-8")
    )


def test_only_the_e2e_overlay_maps_a_spec_to_its_lane_settings() -> None:
    home = ["src/teatree/core/overlays/e2e.py"]
    assert _src_users("def e2e_spec_legs(") == home
    assert _src_users(".e2e_lanes()") == home
    assert _src_users("def run_provenance(") == home
    assert _src_users(".run_provenance(") == home


def test_runner_documentation_uses_named_lane_settings_and_the_unnamed_hook() -> None:
    docs = _words("docs/blueprint/evals.md")
    assert "`e2e_lanes()` supplies named-lane runner settings" in docs
    assert "`playwright_args()` is the unnamed-lane fallback" in docs


def test_only_the_coverage_checked_reader_requests_spec_legs() -> None:
    gate = "src/teatree/core/gates/e2e_mandatory_gate.py"
    assert _src_users(".e2e_spec_legs(") == [gate]
    assert _src_users("_required_spec_legs(") == [gate]
    assert (_ROOT / gate).read_text().count(".e2e_spec_legs(") == 1


def test_clear_and_unowned_merges_use_the_same_changed_spec_selection() -> None:
    assert _src_users(".changed_e2e_specs(") == [
        "src/teatree/core/gates/e2e_mandatory_gate.py",
        "src/teatree/merge_gates/merge_e2e.py",
    ]
    assert _src_users(".e2e_specs_to_run(") == [
        "src/teatree/core/overlays/e2e.py",
        "src/teatree/seam_default/e2e_path_facet.py",
    ]


def test_runtime_frontend_code_is_judged_in_one_place() -> None:
    assert _src_users("changes_runtime_frontend") == [
        "src/teatree/core/gates/e2e_mandatory_gate.py",
        "src/teatree/seam_default/e2e_path_facet.py",
        "src/teatree/utils/overlay_hooks.py",
    ]
    assert _src_users("frontend_source_changed(") == [
        "src/teatree/merge_gates/e2e_need_paths.py",
        "src/teatree/seam_default/e2e_path_facet.py",
    ]


def test_e2e_gate_inputs_and_evidence_reads_live_in_the_model_layer() -> None:
    models = "teatree/core/models"
    home = f"{models}/e2e_gate_inputs.py"
    definitions = {"GateInputs", "lacks_a_spec", "evidence_serves", "passes_without_bypass"}
    readers = {f"{models}/{module}.py" for module in ("e2e_checkout_inputs", "e2e_task_reason", "ticket_e2e_route")}
    gate = "teatree.core.gates.e2e_mandatory_gate"
    input_type = "teatree.core.models.e2e_gate_inputs.GateInputs"
    required = readers | {home}
    for path, tree in every_src_module():
        required.discard(path)
        found = {
            node.name for node in ast.walk(tree) if isinstance(node, (ast.ClassDef, ast.FunctionDef))
        } & definitions
        assert found == (definitions if path == home else set()), path
        if path.startswith(f"{models}/"):
            package = path.rsplit("/", 1)[0].replace("/", ".")
            imports = {
                name
                for node in ast.walk(tree)
                if isinstance(node, (ast.Import, ast.ImportFrom))
                for name in import_targets(node, package=package)
            }
            assert not any(name == gate or name.startswith(f"{gate}.") for name in imports), path
            if path in readers:
                assert input_type in imports, path
    assert not required, sorted(required)


def test_an_e2e_waiver_is_recorded_in_one_place() -> None:
    assert _src_users("E2EBypassApproval.record(") == ["src/teatree/core/gates/e2e_waiver.py"]
    assert _src_users("record_e2e_waiver(") == [
        "src/teatree/core/gates/e2e_waiver.py",
        "src/teatree/started_tickets/e2e_waiver.py",
    ]


def test_a_review_request_is_asked_about_in_one_place_and_no_answer_waives_its_gates() -> None:
    assert _src_users('"Post the review request"') == ["src/teatree/core/review/mr_state_question.py"]
    assert _src_users("WAIVABLE_REVIEW_GATES") == []
    assert _src_users("admin_waiver_at_head(") == []
    assert _src_users("ask_owner_to_post(") == [
        "src/teatree/core/review/mr_state_question.py",
        "src/teatree/loop/scanners/review_request_send.py",
    ]


def test_an_e2e_run_is_owed_by_the_merges_own_repository_rule_in_one_place() -> None:
    route = "src/teatree/core/models/ticket_e2e_route.py"
    assert _src_users("def change_needs_e2e") == [route]
    assert _src_users('_schedule_phase_task("e2e"') == [route]
    assert _src_users("def repo_outside_mandatory_e2e") == ["src/teatree/core/gates/e2e_repo_scope.py"]
    assert _src_users('get_resolver("mandatory_e2e_repo_outside")') == ["src/teatree/core/models/ticket_e2e_heads.py"]
    methods = {"mandatory_e2e_repo_slugs", "mandatory_e2e_exempt_repo_slugs"}
    readers = {
        (path, node.attr)
        for path, tree in every_src_module()
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in methods
    }
    assert readers == {("teatree/core/gates/e2e_repo_scope.py", method) for method in methods}


def test_the_merge_backends_and_receipts_share_the_forge_diff_decoder() -> None:
    for path in ("backends/github/merge_reads.py", "backends/gitlab/merge_rpc.py"):
        source = (_ROOT / "src/teatree" / path).read_text()
        assert "ForgeDiff(" in source
    receipt = (_ROOT / "src/teatree/forge_client/github_pull_request.py").read_text()
    assert 'return self._listed("files", "changed files")' in receipt


def test_e2e_checkout_routing_and_exemptions_resolve_declared_projects_the_same_way() -> None:
    for path in ("core/models/ticket_e2e_heads.py", "merge_gates/mandatory_e2e_ticket_repos.py"):
        source = (_ROOT / "src/teatree" / path).read_text()
        assert ".declared_project(" in source


def test_a_merge_held_for_e2e_queues_its_run_through_one_entry_point() -> None:
    assert _src_users(".schedule_e2e_at_head(") == ["src/teatree/core/models/ticket_e2e_route.py"]
    assert _src_users(".schedule_e2e_held_at_merge(") == [
        "src/teatree/core/merge/ticket_gates.py",
        "src/teatree/merge_gates/merge_e2e.py",
        "src/teatree/merge_gates/renovate_fix.py",
    ]


def _compares_with_a_configured_server(modules: Iterable[tuple[str, ast.Module]]) -> list[str]:
    return [
        f"{path}:{node.lineno}"
        for path, tree in modules
        if path != "teatree/utils/forge_server.py"
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and any(isinstance(part, ast.Attribute) and part.attr == "gitlab_url" for part in ast.walk(node))
    ]


def test_a_request_url_is_matched_to_its_configured_server_in_one_place() -> None:
    assert _src_users("netloc}/api/v4") == []
    assert _src_users("class UntrustedForgeHostError") == ["src/teatree/utils/forge_server.py"]
    assert _src_users("configured_server(") == [
        "src/teatree/core/merge/ci_rollup.py",
        "src/teatree/core/overlay_url.py",
        "src/teatree/forge_client/trusted_forge.py",
        "src/teatree/utils/forge_server.py",
    ]
    assert _compares_with_a_configured_server(every_src_module()) == []


def test_the_configured_server_scan_sees_a_hand_written_comparison() -> None:
    planted = {
        "teatree/utils/forge_server.py": "same = parts.hostname == urlsplit(config.gitlab_url).hostname",
        "teatree/loop/sweep.py": "same = host == urlsplit(overlay.config.gitlab_url).netloc.casefold()",
        "teatree/core/identity.py": "host = urlparse(overlay.config.gitlab_url).hostname or ''",
    }

    assert _compares_with_a_configured_server((name, ast.parse(source)) for name, source in planted.items()) == [
        "teatree/loop/sweep.py:1"
    ]


def test_the_gate_and_scheduler_share_the_evidence_requirement() -> None:
    assert _src_users(".requires_evidence") == [
        "src/teatree/core/models/e2e_checkout_inputs.py",
        "src/teatree/core/models/e2e_gate_inputs.py",
        "src/teatree/core/models/ticket_e2e_route.py",
    ]


def test_the_run_and_gate_share_the_publication_query() -> None:
    home = "src/teatree/core/models/e2e_mandatory_run.py"
    assert _src_users("receipt__posted_url=models.F") == [home]
    model = (_ROOT / home).read_text()
    property_body = model.split("def evidence_published(", 1)[1].split("    @classmethod", 1)[0]
    assert ".published()" in property_body
