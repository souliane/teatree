"""Plain-word plan limits are checked against the actual diff."""

from pathlib import Path

import pytest

from teatree.quality.brief_constraints import check_constraints, extract_constraints
from teatree.quality.changed_set import ChangedSet, ChangeEntry

_SEED_BRIEF = "Extend the frozen initial seed for a weekly loop. Add no schema or data migration."
_SEED_PATH = "src/teatree/core/migrations/0001_squashed.py"
_OLD_SEED = "_LOOP_ROWS = ({'id': 1, 'name': 'ship'},)\n_MODE_ROWS = ({'entries': {'ship': False}},)\noperations = []\n"
_NEW_SEED = (
    "_LOOP_ROWS = ({'id': 1, 'name': 'ship'}, {'id': 2, 'name': 'weekly'})\n"
    "_MODE_ROWS = ({'entries': {'ship': False, 'weekly': False}},)\noperations = []\n"
)


@pytest.mark.parametrize(
    "brief",
    [
        "Update the frozen initial seed only after a separate owner approval. No migration.",
        "Update the frozen initial seed? No migration.",
        "Extend the frozen initial seed. Do not change the frozen initial seed. No migration.",
        "Update of the frozen initial seed is forbidden. No migration.",
        "Extend the frozen initial seed if required. No migration.",
        "Extend the frozen initial seed. The frozen initial seed must remain unchanged. No migration.",
        "Extend the frozen initial seed. Proceed without changing the frozen initial seed. No migration.",
        "Extend the frozen initial seed. No migration, no changes to the frozen initial seed.",
        "Extend the frozen initial seed subject to explicit owner consent. No migration.",
        "Extend the frozen initial seed only with a recorded authorization. No migration.",
        "Extend the frozen initial seed requires separate authorization. No migration.",
        "Extend the frozen initial seed is disallowed. No migration.",
        "Extend the frozen initial seed contingent on review. No migration.",
        "Extend the frozen initial seed possibly. No migration.",
        "Extend the frozen initial seed afterxyz consent. No migration.",
        'Extend the frozen initial seed "subject to explicit consent". No migration.',
        "Extend the frozen initial seed for example (subject to consent). No migration.",
        "Extend the frozen initial seed another issue says subject to consent. No migration.",
        'The source says "Note. Extend the frozen initial seed. Confirm." No migration.',
        'Another issue says "Note. Extend the frozen initial seed. Confirm." No migration.',
        'Another issue requires "Note. Extend the frozen initial seed. Confirm." No migration.',
        'The external source says:\n"Example text.\nExtend the frozen initial seed.\nEnd example."\nNo migration.',
        'Another issue says "Note.\nExtend the frozen initial seed.\nConfirm."\nNo migration.',
        "Example:\n```text\nExtend the frozen initial seed.\n```\nNo migration.",
        "<!-- Example:\nExtend the frozen initial seed.\n-->\nNo migration.",
        "    Extend the frozen initial seed.\nNo migration.",
    ],
)
def test_non_affirmative_seed_language_preserves_the_ban(brief: str) -> None:
    changes = ChangedSet((ChangeEntry("M", _SEED_PATH),), "origin/main")
    assert check_constraints(
        extract_constraints(brief), changes, before={_SEED_PATH: _OLD_SEED}, after={_SEED_PATH: _NEW_SEED}
    )


def test_authorized_initial_seed_literals_preserve_the_migration_ban() -> None:
    changes = ChangedSet((ChangeEntry("M", _SEED_PATH),), "origin/main")
    constraints = extract_constraints(_SEED_BRIEF)
    assert {item.kind for item in constraints} == {"no_migration"}
    assert check_constraints(constraints, changes, before={_SEED_PATH: _OLD_SEED}, after={_SEED_PATH: _NEW_SEED}) == ()


def test_unrelated_negative_clause_does_not_revoke_explicit_seed_permission() -> None:
    brief = (
        "Extend the frozen initial seed. Validate without remote access, "
        "and verify the frozen initial seed values. No migration."
    )
    changes = ChangedSet((ChangeEntry("M", _SEED_PATH),), "origin/main")
    assert not check_constraints(
        extract_constraints(brief), changes, before={_SEED_PATH: _OLD_SEED}, after={_SEED_PATH: _NEW_SEED}
    )


@pytest.mark.parametrize("prefix", ["", "Note. "])
def test_foreign_quoted_seed_instruction_does_not_override_owned_permission(prefix: str) -> None:
    brief = _SEED_BRIEF + f' Another issue says "{prefix}Do not change the frozen initial seed. Confirm."'
    changes = ChangedSet((ChangeEntry("M", _SEED_PATH),), "origin/main")
    assert not check_constraints(
        extract_constraints(brief), changes, before={_SEED_PATH: _OLD_SEED}, after={_SEED_PATH: _NEW_SEED}
    )


def test_numbered_foreign_multi_sentence_quote_cannot_grant_seed_permission() -> None:
    brief = 'Issue #9 says "Note. Extend the frozen initial seed. Confirm." No migration.'
    changes = ChangedSet((ChangeEntry("M", _SEED_PATH),), "origin/main")
    assert check_constraints(
        extract_constraints(brief, own_issue_number="5335"),
        changes,
        before={_SEED_PATH: _OLD_SEED},
        after={_SEED_PATH: _NEW_SEED},
    )


def test_explicit_loop_seed_instruction_allows_only_descriptive_cadence_options() -> None:
    brief = (
        "Add the catalog loop last in shipped defaults and the frozen initial seed, "
        "following the existing per-loop precedent, with a 3600-second row and off-preset false entry. No migration."
    )
    changes = ChangedSet((ChangeEntry("M", _SEED_PATH),), "origin/main")
    assert not check_constraints(
        extract_constraints(brief), changes, before={_SEED_PATH: _OLD_SEED}, after={_SEED_PATH: _NEW_SEED}
    )


def test_initial_seed_keeps_existing_constructor_expressions_exact() -> None:
    changes = ChangedSet((ChangeEntry("M", _SEED_PATH),), "origin/main")
    before = _OLD_SEED.replace("'name': 'ship'", "'name': 'ship', 'daily_at': time(1)")
    after = _NEW_SEED.replace("'name': 'ship'", "'name': 'ship', 'daily_at': time(1)")
    constraints = extract_constraints(_SEED_BRIEF)
    assert check_constraints(constraints, changes, before={_SEED_PATH: before}, after={_SEED_PATH: after}) == ()
    for unsafe in (
        after.replace("time(1)", "time(2)"),
        after.replace("'weekly'", "'weekly', 'daily_at': time(1)"),
        after.replace("'daily_at': time(1)", "'enabled': time(1)"),
        after.replace(", 'daily_at': time(1)", ""),
    ):
        assert check_constraints(constraints, changes, before={_SEED_PATH: before}, after={_SEED_PATH: unsafe})


@pytest.mark.parametrize(
    ("brief", "status", "path", "old", "new"),
    [
        ("No migration.", "M", _SEED_PATH, _OLD_SEED, _NEW_SEED),
        ("Do not extend the frozen initial seed. No migration.", "M", _SEED_PATH, _OLD_SEED, _NEW_SEED),
        ("Extend no frozen initial seed. No migration.", "M", _SEED_PATH, _OLD_SEED, _NEW_SEED),
        (_SEED_BRIEF, "A", _SEED_PATH, "", _NEW_SEED),
        (_SEED_BRIEF, "D", _SEED_PATH, _OLD_SEED, ""),
        (_SEED_BRIEF, "R", _SEED_PATH, _OLD_SEED, _NEW_SEED),
        (_SEED_BRIEF, "M", "src/teatree/core/migrations/0002_seed.py", _OLD_SEED, _NEW_SEED),
        (_SEED_BRIEF, "M", _SEED_PATH, _OLD_SEED, _NEW_SEED.replace("operations = []", "operations = [new_schema]")),
        (_SEED_BRIEF, "M", _SEED_PATH, _OLD_SEED, _NEW_SEED + "def migrate_data():\n    change_existing_rows()\n"),
        (_SEED_BRIEF, "M", _SEED_PATH, _OLD_SEED, _NEW_SEED.replace("({'id': 1, 'name': 'ship'},", "(run_data(),")),
        (_SEED_BRIEF, "M", _SEED_PATH, _OLD_SEED, "_LOOP_ROWS = [1]\n"),
        (_SEED_BRIEF, "M", _SEED_PATH, _OLD_SEED, "_LOOP_ROWS = None\n"),
        (_SEED_BRIEF, "M", _SEED_PATH, _OLD_SEED, "_LOOP_ROWS = ({1: 'loop'},)\n"),
        (_SEED_BRIEF, "M", _SEED_PATH, _OLD_SEED, "_LOOP_ROWS = ({**injected},)\n"),
        (_SEED_BRIEF, "M", _SEED_PATH, _OLD_SEED, "broken(\n"),
        (_SEED_BRIEF, "M", _SEED_PATH, None, _NEW_SEED),
        (_SEED_BRIEF, "M", _SEED_PATH, "operations = []\n", "operations = [new_schema]\n"),
    ],
)
def test_seed_authorization_never_allows_other_migration_changes(
    brief: str, status: str, path: str, old: str | None, new: str
) -> None:
    changes = ChangedSet((ChangeEntry(status, path),), "origin/main")
    before = {} if old is None else {path: old}
    violations = check_constraints(extract_constraints(brief), changes, before=before, after={path: new})
    assert len(violations) == 1
    assert violations[0].kind == "no_migration"


def test_other_constraints_still_reject_typed_names_and_unparseable_source() -> None:
    path = "src/teatree/config/settings.py"
    changes = ChangedSet((ChangeEntry("M", path),), "origin/main")
    for brief, source in (
        ("No public name.", "ADDED: int = 1\n"),
        ("No public name.", "broken(\n"),
        ("No setting.", "COLD_SETTINGS: dict = {'added': int}\n"),
    ):
        violations = check_constraints(extract_constraints(brief), changes, before={path: ""}, after={path: source})
        assert len(violations) == 1
    harmless = "OTHER: dict = {'metadata': int}\n"
    assert (
        check_constraints(
            extract_constraints("No setting. Keep src/other.py unchanged."),
            changes,
            before={path: ""},
            after={path: harmless},
        )
        == ()
    )


def test_reads_combined_negative_and_named_file_constraints() -> None:
    parsed = extract_constraints(
        "Do not add a migration or a setting. No new public name. Keep src/stable.py unchanged."
    )
    assert {(item.kind, item.target) for item in parsed} == {
        ("no_migration", ""),
        ("no_setting", ""),
        ("no_public_name", ""),
        ("unchanged_file", "src/stable.py"),
    }


def test_describing_the_constraint_grammar_does_not_activate_its_examples() -> None:
    description = (
        "PR5: constraints. quality/brief_constraints.py, closed grammar "
        "(no migration, no new setting, no new public name, a named file unchanged)."
    )
    assert extract_constraints(description) == ()
    assert {item.kind for item in extract_constraints(description + "\nDo not add a migration.")} == {"no_migration"}
    assert {item.kind for item in extract_constraints("Constraints: (no migration)")} == {"no_migration"}


def test_colon_separates_a_negative_instruction_from_its_explanation() -> None:
    assert extract_constraints("No RunPython: the column default IS the data migration.") == ()
    assert {item.kind for item in extract_constraints("No migration: use the existing schema.")} == {"no_migration"}


def test_do_not_forget_is_not_a_negative_setting_constraint() -> None:
    assert extract_constraints("Do not forget to update the settings docs.") == ()


def test_conditional_migration_allowance_is_not_an_absolute_constraint() -> None:
    constraints = extract_constraints("No new setting and no migration unless a member's own issue requires one.")
    assert {item.kind for item in constraints} == {"no_setting"}
    assert {item.kind for item in extract_constraints("No new setting unless a migration is required.")} == set()
    assert {item.kind for item in extract_constraints("No migration, no new setting unless X requires one.")} == {
        "no_migration"
    }


def test_a_positive_migration_quota_after_no_setting_is_not_a_migration_ban() -> None:
    constraints = extract_constraints("No new setting, exactly one migration 0034, no lint suppression.")
    assert {item.kind for item in constraints} == {"no_setting"}
    assert {item.kind for item in extract_constraints("No new setting and no migration.")} == {
        "no_setting",
        "no_migration",
    }


def test_a_member_row_does_not_impose_its_limit_on_the_whole_umbrella() -> None:
    plan = (
        "M1 #5743: record a late attempt. No migration.\n"
        "M13 #5698: activity key needs one migration.\n"
        "6. ACCEPTANCE CRITERIA: no new setting, exactly one migration."
    )
    assert {item.kind for item in extract_constraints(plan, own_issue_number="5791")} == {"no_setting"}
    assert {item.kind for item in extract_constraints("M1 #5791: No migration.", own_issue_number="5791")} == {
        "no_migration"
    }


def test_a_ban_after_unless_is_still_a_ban() -> None:
    for text in (
        "No migration unless required and no setting.",
        "Do not add a migration unless required, and do not add a setting.",
    ):
        assert {item.kind for item in extract_constraints(text)} == {"no_setting"}, text


def test_a_quota_word_in_the_object_of_the_negative_keyword_is_still_a_ban() -> None:
    for text in ("No 2 migrations.", "Without one migration."):
        assert {item.kind for item in extract_constraints(text)} == {"no_migration"}, text


def test_member_rows_are_kept_when_the_ticket_has_no_own_issue_number() -> None:
    assert {item.kind for item in extract_constraints("M1 #5791: No migration.")} == {"no_migration"}


def test_quoted_external_issue_limit_is_not_an_instruction() -> None:
    text = (
        'Issue #42 says "No new setting or flag"; this plan permits a setting.\n'
        "> No migration.\n"
        "Another pull request states No new public name.\n"
    )
    assert extract_constraints(text) == ()


def test_own_instruction_after_a_quote_still_applies() -> None:
    assert {item.kind for item in extract_constraints('Issue #42 says "No new setting." Do not add a migration.')} == {
        "no_migration"
    }


def test_own_issue_and_pr_constraints_are_not_discarded_as_attribution() -> None:
    assert {item.kind for item in extract_constraints("The issue requires no migration.")} == {"no_migration"}
    assert {item.kind for item in extract_constraints("Issue #5452 requires: no new setting.")} == {"no_setting"}
    assert {
        (item.kind, item.target) for item in extract_constraints("This PR requires that foo.py stays unchanged.")
    } == {("unchanged_file", "foo.py")}


def test_quoted_targets_and_own_issue_instruction_remain_constraints() -> None:
    assert {(item.kind, item.target) for item in extract_constraints('Do not touch "src/foo.py".')} == {
        ("unchanged_file", "src/foo.py")
    }
    assert {(item.kind, item.target) for item in extract_constraints('Keep "settings.py" unchanged.')} == {
        ("unchanged_file", "settings.py")
    }
    assert {item.kind for item in extract_constraints('Do not add a "new" setting.')} == {"no_setting"}
    assert {item.kind for item in extract_constraints("Issue #5452 asks that you do not add a migration.")} == {
        "no_migration"
    }
    assert {
        item.kind
        for item in extract_constraints("Issue #5452 asks that you do not add a migration.", own_issue_number="5452")
    } == {"no_migration"}
    assert extract_constraints("Issue #42 asks that you do not add a migration.", own_issue_number="5452") == ()


def test_cli_settings_flag_is_not_a_ban_on_new_settings() -> None:
    brief = 'Use the second-model key without spawning: `--settings {"advisorModel": "<id>"}`.'

    assert extract_constraints(brief) == ()
    assert {item.kind for item in extract_constraints("Do not add a setting.")} == {"no_setting"}


def test_hyphenated_setting_names_remain_constraints() -> None:
    for name in ("user-setting", "per-overlay-settings", "box-global-setting"):
        assert {item.kind for item in extract_constraints(f"Do not add a {name}.")} == {"no_setting"}


def test_settings_flag_prefix_keeps_a_hyphenated_name_as_a_constraint() -> None:
    assert {item.kind for item in extract_constraints("Do not add --settings-file.")} == {"no_setting"}


def test_settings_flag_suffix_keeps_a_prefixed_name_as_a_constraint() -> None:
    assert {item.kind for item in extract_constraints("Do not add foo--settings.")} == {"no_setting"}


def test_an_import_is_not_a_new_public_definition() -> None:
    path = "src/teatree/core/example.py"
    changes = ChangedSet((ChangeEntry("M", path),), "origin/main")
    violations = check_constraints(
        extract_constraints("No new public name."),
        changes,
        before={path: "def existing() -> None: pass\n"},
        after={path: "import collections\nfrom pathlib import Path\ndef existing() -> None: pass\n"},
    )
    assert violations == ()


def test_blocks_migration_and_named_file_change(tmp_path: Path) -> None:
    changes = ChangedSet(
        (
            ChangeEntry("A", "src/teatree/core/migrations/0002_new.py"),
            ChangeEntry("M", "src/stable.py"),
        ),
        "origin/main",
    )
    constraints = extract_constraints("No migration. Keep src/stable.py unchanged.")
    violations = check_constraints(constraints, changes, before={}, after={})
    assert {item.kind for item in violations} == {"no_migration", "unchanged_file"}


def test_blocks_added_public_name_and_setting_field() -> None:
    changes = ChangedSet((ChangeEntry("M", "src/teatree/config/settings.py"),), "origin/main")
    before = {"src/teatree/config/settings.py": "class AppSettings:\n    old: int = 1\n"}
    after = {
        "src/teatree/config/settings.py": (
            "class AppSettings:\n    old: int = 1\n    new: int = 2\n\ndef public_api() -> None:\n    pass\n"
        )
    }
    violations = check_constraints(
        extract_constraints("No new setting or public name."), changes, before=before, after=after
    )
    assert {item.kind for item in violations} == {"no_setting", "no_public_name"}


def test_no_setting_does_not_count_declaration_metadata_as_a_runtime_setting() -> None:
    path = "src/teatree/config/declaration.py"
    changes = ChangedSet((ChangeEntry("M", path),), "origin/main")
    before = {path: "class SettingSpec:\n    help: str = ''\n"}
    after = {path: "class SettingSpec:\n    help: str = ''\n    bounds: object = None\n"}

    assert check_constraints(extract_constraints("No new setting."), changes, before=before, after=after) == ()


def test_missing_source_is_a_failed_probe() -> None:
    changes = ChangedSet((ChangeEntry("M", "src/teatree/config/settings.py"),), "origin/main")
    violations = check_constraints(extract_constraints("No new setting."), changes, before={}, after={})
    assert len(violations) == 1
    assert "unavailable" in violations[0].detail


def test_no_setting_covers_registry_keys_and_no_public_name_covers_constants() -> None:
    path = "src/teatree/config/registries.py"
    changes = ChangedSet((ChangeEntry("M", path),), "origin/main")
    before = {path: "COLD_SETTINGS = {'old': int}\n"}
    after = {path: "COLD_SETTINGS = {'old': int, 'new': str}\nPUBLIC_TOKEN = 1\n"}
    violations = check_constraints(
        extract_constraints("No new setting or public name."), changes, before=before, after=after
    )
    assert {item.kind for item in violations} == {"no_setting", "no_public_name"}


def test_named_setting_exception_preserves_the_other_setting_blocks() -> None:
    path = "src/teatree/config/settings.py"
    changes = ChangedSet((ChangeEntry("M", path),), "origin/main")
    before = {path: "class AppSettings:\n    old: int = 1\n"}
    brief = "No new setting.\nAllowed setting additions: AppSettings.approved"
    approved = {path: "class AppSettings:\n    old: int = 1\n    approved: int = 2\n"}
    extra = {path: approved[path] + "    unapproved: int = 3\n"}

    assert check_constraints(extract_constraints(brief), changes, before=before, after=approved) == ()
    violations = check_constraints(extract_constraints(brief), changes, before=before, after=extra)
    assert len(violations) == 1
    assert violations[0].kind == "no_setting"
    assert "AppSettings.unapproved" in violations[0].detail
