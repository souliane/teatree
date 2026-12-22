"""The factory is Linux only, so Mac wording has one home: the interactive skill.

``skills/interactive/SKILL.md`` is where an attended Mac session is described. Every other tracked file that
names macOS, a Mac or Darwin is listed below as work still to remove, and the list can only shrink: a new file
that matches turns the first test red, and a listed file that no longer matches turns the second red until its
entry is deleted.
"""

import re
from pathlib import Path

from teatree.utils.run import run_checked

_ROOT = Path(__file__).resolve().parents[2]
_MAC_WORDING = re.compile(r"macos|\bmac\b|darwin", re.IGNORECASE)
_HOME = "skills/interactive/SKILL.md"
_THIS_FILE = "tests/conformance/test_mac_wording_has_one_home.py"
_SKIPPED_SUFFIXES = (".png", ".jpg", ".gz", ".ico", ".woff2", ".sqlite3", ".lock")
_SKIPPED_PREFIXES = ("docs/plans/",)
_SKIPPED_FILES = frozenset({"dev/test_durations.json"})

_STILL_TO_REMOVE = frozenset(
    {
        "docs/BLUEPRINT.md",
        "dev/test-affected.sh",
        "hooks/scripts/run-hook.sh",
        "hooks/scripts/statusline.sh",
        "hooks/scripts/track-active-repo.sh",
        "scripts/hooks/gitleaks.py",
        "scripts/hooks/lib/resolve-uv.sh",
        "scripts/hooks/refuse-push-to-foreign-mr.sh",
        "skills/e2e/references/pixel-stable-snapshots.md",
        "skills/setup/references/plugin-packaging.md",
        "skills/ship/references/hook-opened-pr-ledger.md",
        "skills/work-disposition/SKILL.md",
        "skills/workspace/references/prerequisites.md",
        "skills/workspace/references/troubleshooting.md",
        "src/teatree/backends/notion/attachments.py",
        "src/teatree/cli/eval/label.py",
        "src/teatree/hooks/unbounded_wait_detect.py",
        "src/teatree/mcp/serve_lifecycle.py",
        "src/teatree/ops/migrations/0001_postgres_start.py",
        "src/teatree/utils/django_db/reconcile.py",
        "src/teatree/utils/mcp_stdio_proxy.py",
        "src/teatree/utils/venv_artifacts.py",
        "tests/conformance/test_factory_is_linux_only.py",
        "tests/eval_replay/test_command_span.py",
        "tests/teatree_cli/doctor/test_checks_interpreter_plane.py",
        "tests/teatree_cli/doctor/test_venv_interpreter_check.py",
        "tests/teatree_cli/doctor/test_worktree_health_check.py",
        "tests/teatree_cli/setup/test_git_hooks_installer.py",
        "tests/teatree_core/cleanup/test_artifact_eviction.py",
        "tests/teatree_core/management_commands/test_handover.py",
        "tests/teatree_core/management_commands/test_lifecycle.py",
        "tests/teatree_core/management_commands/test_workspace_relocate.py",
        "tests/teatree_core/test_prek_hook.py",
        "tests/teatree_core/test_resolve.py",
        "tests/teatree_core/worktree/test_ticket_workspace.py",
        "tests/teatree_core/worktree/test_venue_safe_registry.py",
        "tests/teatree_hooks/test_hook_scripts_py_version_compat.py",
        "tests/teatree_hooks/test_privacy_generic_detectors.py",
        "tests/teatree_hooks/test_privacy_scan_script.py",
        "tests/teatree_utils/django_db/test_runner.py",
        "tests/teatree_utils/test_mcp_stdio_proxy.py",
        "tests/teatree_utils/test_venv_artifacts.py",
        "tests/test_claude_statusline.py",
        "tests/test_hook_shell_portability.py",
        "tests/test_hook_uv_resolution_cache.py",
        "tests/test_refuse_push_to_foreign_mr.py",
        "tests/teatree_ticket_intake/test_factory_presence.py",
        "tests/teatree_owner_asks/test_owner_asks_store.py",
        "tests/teatree_box_probe/test_pressure_finding_evidence.py",
    }
)


def _matching_files() -> set[str]:
    listing = run_checked(["git", "-C", str(_ROOT), "ls-files", "-z"]).stdout
    matching: set[str] = set()
    for name in filter(None, listing.split("\0")):
        if name == _THIS_FILE or name in _SKIPPED_FILES or name.startswith(_SKIPPED_PREFIXES):
            continue
        if name.endswith(_SKIPPED_SUFFIXES):
            continue
        try:
            text = (_ROOT / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        if _MAC_WORDING.search(text):
            matching.add(name)
    return matching


def test_no_new_file_names_a_mac() -> None:
    assert _matching_files() - _STILL_TO_REMOVE - {_HOME} == set()


def test_a_listed_file_that_no_longer_names_a_mac_leaves_the_list() -> None:
    assert _STILL_TO_REMOVE - _matching_files() == set()
