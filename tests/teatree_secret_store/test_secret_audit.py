"""`t3 teatree factory_secrets audit` — every label, where it is held and what is wrong with it; never a value."""

import json
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.forge_identity import entries
from teatree.secret_store import secret_registry as registry
from teatree.secret_store.secret_audit import ExportRefusedError, Row, Status, Venue, audit, read_export, render
from teatree.secret_store.secret_registry import SecretStore
from tests._factory_store_fakes import CANARY, fake_venue

UNKNOWN_ID = "some-container-nobody-reads"


def _row(rows: list[Row], label: str) -> Row:
    return next(row for row in rows if row.label == label)


def _statuses(venue: Venue, label: str) -> set[Status]:
    return set(_row(audit(venue), label).statuses)


def _host(**facts: object) -> Venue:
    return Venue(SecretStore.HOST, **facts)


def _cluster(**facts: object) -> Venue:
    return Venue(SecretStore.CLUSTER, **facts)


class TestUsed:
    def test_a_label_its_mounted_file_holds_is_used(self) -> None:
        row = _row(audit(_cluster(mounted=frozenset({registry.NOTION.ids.cluster}))), registry.NOTION.label)

        assert row.statuses == (Status.USED,)
        assert row.secret_id == registry.NOTION.ids.cluster
        assert row.seen == ("mount",)


class TestUnused:
    @pytest.mark.parametrize("source", ["mounted", "exported"])
    def test_a_secret_manager_id_the_venue_lists_and_no_label_reads_is_unused(self, source: str) -> None:
        assert _statuses(_cluster(**{source: frozenset({UNKNOWN_ID})}), UNKNOWN_ID) == {Status.UNUSED}


class TestMissing:
    def test_an_id_the_mount_does_not_hold_is_missing(self) -> None:
        venue = _cluster(mounted=frozenset({registry.SLACK_BOT.ids.cluster}))

        assert Status.MISSING in _statuses(venue, registry.SENTRY.label)
        assert Status.MISSING not in _statuses(venue, registry.SLACK_BOT.label)

    def test_an_id_the_export_does_not_list_is_missing(self) -> None:
        venue = _cluster(exported=frozenset({registry.SLACK_BOT.ids.cluster}))

        assert Status.MISSING in _statuses(venue, registry.SENTRY.label)
        assert Status.MISSING not in _statuses(venue, registry.SLACK_BOT.label)

    def test_an_id_is_not_judged_where_no_listing_of_ids_exists(self) -> None:
        assert Status.MISSING not in _statuses(_cluster(), registry.SENTRY.label)

    def test_a_deployed_label_with_no_cluster_container_is_missing_where_secrets_are_mounted(self) -> None:
        mounted = _cluster(mounted=frozenset({UNKNOWN_ID}))

        assert Status.MISSING in _statuses(mounted, registry.GITLAB_USER_FALLBACK.label)
        assert Status.MISSING not in _statuses(_host(), registry.GITLAB_USER_FALLBACK.label)

    def test_a_workstation_label_is_not_missing_on_a_deployed_venue(self) -> None:
        venue = _cluster(mounted=frozenset({UNKNOWN_ID}))

        assert Status.MISSING not in _statuses(venue, registry.DEV_DB_PASSWORD.label)


class TestDuplicate:
    def test_two_labels_reading_one_secret_id_are_both_duplicates(self) -> None:
        rows = audit(_host())

        assert {row.label for row in rows if Status.DUPLICATE in row.statuses} == {
            entries.PAT_ENTRY,
            entries.FACTORY_BOT_ENTRY,
        }


class TestUnmapped:
    def test_an_entry_a_person_provisions_with_no_secret_manager_id_is_unmapped(self) -> None:
        unmapped = {row.label for row in audit(_host()) if Status.UNMAPPED in row.statuses}

        assert {registry.E2E_LOGIN.label, "dev/psql", "slack/user-oauth-token"} <= unmapped
        assert "teatree/slack-app-config-token" not in unmapped
        assert registry.GITLAB_USER_TOKENS.label not in unmapped
        assert registry.NOTION.label not in unmapped


class TestTemporary:
    def test_each_shared_container_of_a_persons_token_says_what_replaces_it(self) -> None:
        for secret in (registry.GITLAB_ADMIN_POOL, registry.GITLAB_USER_FALLBACK):
            row = _row(audit(_cluster()), secret.label)
            assert row.lifetime == "temporary"
            assert row.replaced_by == secret.replaced_by == "factory-user-gitlab-<handle>"


class TestTheStoreAudited:
    def test_a_label_is_judged_by_its_id_in_the_store_audited(self) -> None:
        claude = registry.CLAUDE_LOGIN

        assert _row(audit(_host()), claude.label).secret_id == ""
        assert _row(audit(_cluster()), claude.label).secret_id == claude.ids.cluster


class TestTheClusterContainers:
    def test_the_names_one_map_container_holds_are_no_duplicates(self) -> None:
        venue = _cluster(exported=frozenset({registry.E2E_LOGINS_ID}))

        for secret in (registry.E2E_LOGIN,):
            assert _statuses(venue, secret.label) == {Status.USED}, secret.label

    def test_a_persons_pattern_is_held_where_the_export_names_it(self, tmp_path: Path) -> None:
        export = tmp_path / "ids.txt"
        export.write_text(f"{registry.CLAUDE_LOGIN.ids.cluster}\n", encoding="utf-8")

        venue = _cluster(exported=read_export(export))

        assert Status.MISSING not in _statuses(venue, registry.CLAUDE_LOGIN.label)
        assert Status.MISSING in _statuses(venue, registry.ANTHROPIC_API_KEY.label)

    def test_a_mounted_persons_file_counts_for_its_pattern_and_is_no_unused_row(self) -> None:
        venue = _cluster(mounted=frozenset({"factory-user-claude-ada-byron--max"}))
        rows = audit(venue)

        assert Status.MISSING not in _row(rows, registry.CLAUDE_LOGIN.label).statuses
        assert "factory-user-claude-ada-byron--max" not in {row.label for row in rows}


class TestRender:
    def test_the_table_names_each_label_its_store_scope_lifetime_and_status(self) -> None:
        venue = _host()
        text = render(audit(venue), venue)

        assert text.splitlines()[0].split() == ["LABEL", "STORE", "SCOPE", "LIFETIME", "STATUS", "SEEN"]
        line = next(line for line in text.splitlines() if line.startswith(f"{entries.FACTORY_BOT_ENTRY} "))
        assert line.split()[1:5] == ["secret-manager-reference", "every-venue", "temporary", "duplicate-by-secret-id"]


class TestExport:
    def test_one_id_a_line_with_comments_and_blank_lines(self, tmp_path: Path) -> None:
        export = tmp_path / "ids.txt"
        export.write_text("# from the manifest\nfirst-id\n\n  second-id  \n", encoding="utf-8")

        assert read_export(export) == frozenset({"first-id", "second-id"})

    def test_a_line_that_is_no_label_refuses_the_file_and_is_never_quoted(self, tmp_path: Path) -> None:
        export = tmp_path / "ids.txt"
        export.write_text(f"first-id\nTOKEN={CANARY}\n", encoding="utf-8")

        with pytest.raises(ExportRefusedError) as refused:
            read_export(export)

        assert "line 2" in str(refused.value)
        assert CANARY not in str(refused.value)


def _audit(*args: str) -> tuple[str, int]:
    out = StringIO()
    with pytest.raises(SystemExit) as exited:
        call_command("factory_secrets", "audit", *args, stdout=out, stderr=out)
    return out.getvalue(), int(exited.value.code or 0)


class TestCommand(TestCase):
    def test_a_mounted_file_is_listed_by_name_and_never_opened(self) -> None:
        with fake_venue() as venue:
            venue.mount_file(UNKNOWN_ID, CANARY)
            (venue.mount / UNKNOWN_ID).chmod(0o000)
            (venue.mount / "..data").mkdir()
            text, code = _audit()

        assert code == 1
        assert CANARY not in text
        assert "audited the cluster secret store" in text
        assert any(line.startswith(f"{UNKNOWN_ID} ") and "unused" in line for line in text.splitlines())
        assert "..data" not in text

    def test_json_carries_every_row_and_the_sources_that_were_listed(self) -> None:
        with fake_venue(mounted=False):
            text, code = _audit("--json")

        report = json.loads(text)
        assert code == 1
        assert report["secret_store"] == "host"
        assert report["listed"] == {"mounted": False, "exported": False}
        by_label = {row["label"]: row for row in report["rows"]}
        assert by_label[entries.FACTORY_BOT_ENTRY]["statuses"] == ["duplicate-by-secret-id"]
        assert set(by_label[entries.PAT_ENTRY]) == {
            "label", "secret_id", "store", "scope", "lifetime", "statuses", "seen", "replaced_by", "removal_condition"
        }  # fmt: skip

    def test_the_export_file_names_the_ids_the_cluster_holds(self) -> None:
        with fake_venue(mounted=False) as venue:
            export = venue.root / "ids.txt"
            export.write_text(f"{UNKNOWN_ID}\n{registry.NOTION.ids.cluster}\n", encoding="utf-8")
            text, _ = _audit("--external-secret-keys", str(export), "--json")

        by_label = {row["label"]: row for row in json.loads(text)["rows"]}
        assert by_label[UNKNOWN_ID]["statuses"] == ["unused"]
        assert "missing" in by_label[registry.SENTRY.label]["statuses"]
        assert "missing" not in by_label[registry.NOTION.label]["statuses"]

    def test_a_bad_export_file_is_refused(self) -> None:
        with fake_venue() as venue:
            export = venue.root / "ids.txt"
            export.write_text(f"KEY={CANARY}\n", encoding="utf-8")
            text, code = _audit("--external-secret-keys", str(export))

        assert code == 1
        assert "refused" in text
        assert CANARY not in text
