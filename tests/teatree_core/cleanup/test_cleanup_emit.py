"""Structured EMIT records + their credential scan — pure-logic units."""

from teatree.core.cleanup.cleanup_emit import EMIT_SCHEMA_VERSION, CleanupEmitRecord, credential_scan


class TestCredentialScan:
    def test_empty_inputs_are_unknown(self) -> None:
        assert credential_scan([]) == "unknown"
        assert credential_scan(["", "  "]) == "unknown"

    def test_clean_text_is_clean(self) -> None:
        assert credential_scan(["feat: add a dark mode toggle"]) == "clean"

    def test_words_about_secrets_and_a_home_path_are_not_a_credential(self) -> None:
        assert credential_scan(["fix: remove the leaked password from /Users/alice/notes"]) == "clean"

    def test_a_credential_shape_is_contains(self) -> None:
        assert credential_scan(["config token " + "glpat-" + "A" * 20]) == "contains"


class TestCleanupEmitRecordSchema:
    def test_to_dict_carries_schema_version_and_all_fields(self) -> None:
        record = CleanupEmitRecord(
            path="/ws/feat-x",
            branch="feat-x",
            kind="worktree",
            unique_commit_shas=["abc123"],
            merged_with_post_merge_work=True,
            content_verified=True,
            verdict_source="not-redundant",
            credential_scan="contains",
            liveness="",
            last_commit_date="2026-06-27T10:00:00+00:00",
            owner="souliane",
        )
        data = record.to_dict()
        assert data["schema_version"] == EMIT_SCHEMA_VERSION
        assert data == {
            "schema_version": EMIT_SCHEMA_VERSION,
            "path": "/ws/feat-x",
            "branch": "feat-x",
            "kind": "worktree",
            "unique_commit_shas": ["abc123"],
            "uncommitted_paths": [],
            "merged_with_post_merge_work": True,
            "content_verified": True,
            "verdict_source": "not-redundant",
            "credential_scan": "contains",
            "liveness": "",
            "last_commit_date": "2026-06-27T10:00:00+00:00",
            "owner": "souliane",
        }

    def test_the_provenance_fields_default_to_unverified(self) -> None:
        record = CleanupEmitRecord(path="/ws/feat-x", branch="feat-x", kind="worktree")

        assert record.content_verified is False, "a record nobody proved must never read as verified"
        assert record.verdict_source == "inconclusive"

    def test_the_provenance_and_uncommitted_fields_are_a_breaking_schema_change(self) -> None:
        assert EMIT_SCHEMA_VERSION == 5, (
            "content_verified changes what an empty unique_commit_shas means, "
            "uncommitted_paths adds a second kind of work the record must carry, "
            "orphan-worktree is a kind a consumer switching on 'worktree' mis-routes, "
            "and credential_scan replaced the term status fields"
        )
