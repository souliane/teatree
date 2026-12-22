"""The owner's recorded words: the store, its verbs, and every gate that consults it."""

import json
from dataclasses import asdict
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from typer.testing import CliRunner

from teatree.cli.tools import tool_app
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.models import DeferredQuestion, GateEscape, OwnerGrant, OwnerGrantUse
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrantError
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.loop import statusline_loops
from teatree.loop.statusline_loops import PresetLineHandles
from tests._owner_grant_kit import (
    SLACK_CHANNEL,
    SLACK_SOURCE,
    SLACK_TS,
    hook_call,
    hook_module,
    install_in_process_t3,
    pre_tool_use,
    widest_grant,
)

pytestmark = pytest.mark.django_db

KILL_SWITCH = "t3 teatree gate disable"
OWNER_SETTING = "t3 teatree config_setting set foreign_branch_push_gate_enabled false"
RAW_MERGE = "gh pr merge 5 --squash"


@pytest.fixture
def hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    install_in_process_t3(monkeypatch)


def _guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, *, call_id: str = "call-1") -> bool:
    """Whether the gate-bypass hook denied *command*."""
    data = hook_call(tmp_path, command, call_id=call_id)
    pre_tool_use(monkeypatch, data)
    return hook_module(monkeypatch, "gate_bypass_guard").handle_block_gate_bypass(data)


def _escape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, gate: str, *, call_id: str = "call-1"
) -> bool:
    """Whether the escape seam let *command* through its *gate*."""
    return hook_module(monkeypatch, "gate_escape").escape_allows(hook_call(tmp_path, command, call_id=call_id), gate)


@pytest.fixture
def own_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.management.commands.grant.direct_owner_action", lambda: True)


class TestOnlyTheListenerRecordsOwnerGrants:
    @pytest.mark.parametrize(
        ("variable", "value"), [("T3_DISPATCHED_AGENT", "1"), ("CLAUDECODE", "1"), ("CODEX_THREAD_ID", "thread-1")]
    )
    def test_record_refuses_an_agent_even_on_a_terminal(
        self, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
    ) -> None:
        monkeypatch.setattr("teatree.core.management.commands.owner_action_auth.sys.stdin.isatty", lambda: True)
        monkeypatch.setenv(variable, value)
        err = StringIO()

        with pytest.raises(SystemExit) as refusal:
            call_command("grant", "record", "--quote", "merge it", "--source", SLACK_SOURCE, stderr=err)

        assert (refusal.value.code, OwnerGrant.objects.count()) == (2, 0)
        assert "only the Slack listener" in err.getvalue()
        assert "grant record" not in err.getvalue()

    @pytest.mark.usefixtures("hooks")
    def test_the_gate_bypass_gate_refuses_grant_record_even_under_the_widest_grant(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        widest_grant()

        denied = _guard(monkeypatch, tmp_path, f"t3 teatree grant record --quote 'go' --source {SLACK_SOURCE}")

        assert (denied, OwnerGrantUse.objects.count(), OwnerGrant.objects.count()) == (True, 0, 1)


@pytest.mark.usefixtures("own_terminal")
class TestTheRecordVerbAndTheListVerb:
    def test_a_grant_keeps_its_words_source_time_scope_and_mark(self) -> None:
        PendingChatInjection.objects.create(channel=SLACK_CHANNEL, slack_ts=SLACK_TS, text="please merge it now")

        call_command(
            "grant", "record", "--quote", "merge it", "--source", SLACK_SOURCE, "--gate", "held_file",
            "--subject", "https://forge.invalid/x/-/issues/5", "--by", "coordinator",
        )  # fmt: skip

        grant = OwnerGrant.objects.get()
        assert (grant.quote, grant.source, grant.quote_found) == ("merge it", SLACK_SOURCE, True)
        assert (grant.gates, grant.subject, grant.recorded_by) == (
            ["held_file"],
            "https://forge.invalid/x/-/issues/5",
            "coordinator",
        )
        assert grant.said_at is not None

    def test_the_list_verb_shows_each_grant_and_whether_its_quote_was_found(self) -> None:
        OwnerGrant.objects.record(quote="go ahead", source="session note 3", recorded_by="cli")
        out = StringIO()

        call_command("grant", "list", stdout=out)

        assert "go ahead" in out.getvalue()
        assert "NOT FOUND" in out.getvalue()
        assert "session note 3" in out.getvalue()

    @pytest.mark.parametrize(
        ("quote", "source"), [("", SLACK_SOURCE), ("  ", SLACK_SOURCE), ("go on", ""), ("go on", " ")]
    )
    def test_an_empty_quote_or_an_empty_source_is_refused(self, quote: str, source: str) -> None:
        err = StringIO()

        with pytest.raises(SystemExit) as refusal:
            call_command("grant", "record", "--quote", quote, "--source", source, stderr=err)

        assert refusal.value.code == 2
        assert "refusing" in err.getvalue()
        assert OwnerGrant.objects.count() == 0


@pytest.mark.usefixtures("hooks")
class TestTheGateBypassGate:
    def test_a_covered_command_passes_and_the_log_line_names_the_grant(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        grant = widest_grant()

        denied = _guard(monkeypatch, tmp_path, KILL_SWITCH)

        assert denied is False
        assert f'owner grant {grant.pk}: "yes, go ahead with all of it"' in capsys.readouterr().err

    def test_without_a_grant_a_setting_the_admin_decides_is_held_and_one_card_asks_him(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        held = [_guard(monkeypatch, tmp_path, OWNER_SETTING) for _ in range(2)]

        assert held == [True, True]
        assert DeferredQuestion.objects.filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION).count() == 1

    def test_without_a_grant_any_other_bypass_is_held_and_raises_no_card(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        assert _guard(monkeypatch, tmp_path, KILL_SWITCH) is True
        assert not DeferredQuestion.objects.exists()

    def test_a_grant_scoped_to_another_gate_does_not_pass_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        OwnerGrant.objects.record(
            quote="merge it", source=SLACK_SOURCE, recorded_by="cli", scope=GrantScope(gates=("held_file",))
        )

        assert _guard(monkeypatch, tmp_path, KILL_SWITCH) is True


@pytest.mark.usefixtures("hooks")
class TestTheEscapeToken:
    def test_a_grant_scoped_to_raw_merge_passes_the_raw_merge_gate_and_its_id_is_stored(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        grant = OwnerGrant.objects.record(
            quote="merge it",
            source=SLACK_SOURCE,
            recorded_by="cli",
            scope=GrantScope(gates=("raw_merge",)),
            witness=GrantWitness(quote_found=True),
        )

        allowed = _escape(
            monkeypatch, tmp_path, f"{RAW_MERGE} [gate-escape:raw_merge: grant {grant.pk}]", "out_of_band_merge"
        )

        escape = GateEscape.objects.get()
        assert (allowed, escape.grant_id, escape.issuer_kind) == (True, grant.pk, GateEscape.Issuer.GRANT)  # ty: ignore[unresolved-attribute]

    def test_an_unknown_grant_id_is_refused(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        allowed = _escape(
            monkeypatch, tmp_path, f"{RAW_MERGE} [gate-escape:raw_merge: grant 4041]", "out_of_band_merge"
        )

        assert (allowed, GateEscape.objects.count()) == (False, 0)

    def test_a_grant_whose_scope_excludes_the_gate_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        grant = OwnerGrant.objects.record(
            quote="merge it", source=SLACK_SOURCE, recorded_by="cli", scope=GrantScope(gates=("held_file",))
        )

        allowed = _escape(
            monkeypatch, tmp_path, f"{RAW_MERGE} [gate-escape:raw_merge: grant {grant.pk}]", "out_of_band_merge"
        )

        assert (allowed, GateEscape.objects.count(), OwnerGrantUse.objects.count()) == (False, 0, 0)

    def test_the_alias_takes_no_free_text_reason(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        allowed = _escape(
            monkeypatch, tmp_path, f"{RAW_MERGE} [gate-escape:raw_merge: the owner said so]", "out_of_band_merge"
        )

        assert allowed is False

    def test_a_never_class_gate_refuses_a_grant_token(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        grant = widest_grant()

        allowed = _escape(
            monkeypatch, tmp_path, f"cat .env [gate-escape:secret_file_print: grant {grant.pk}]", "secret_file_print"
        )

        assert allowed is False

    def test_the_store_refuses_a_carve_out_excerpt_whatever_the_hook_checked(self) -> None:
        grant = widest_grant()
        scope = EscapeScope(
            gate="gate_bypass",
            reason=f"grant {grant.pk}",
            actor="agent:grant-session",
            subject="/work/checkout",
            head="a" * 40,
            action_digest="b" * 64,
            session_id="grant-session",
            call_id="call-1",
            excerpt="git push --force origin main",
        )

        result = CliRunner().invoke(tool_app, ["gate-escape"], input=json.dumps(asdict(scope)))

        assert (result.exit_code, GateEscape.objects.count(), OwnerGrantUse.objects.count()) == (1, 0, 0)
        assert "no recorded owner grant passes it" in result.stdout


CARVE_OUT = [
    pytest.param("secret_file_print", "cat ~/.password-store/gitlab/pat.gpg", id="printing-a-secret-file"),
    pytest.param("gate_bypass", "echo $GITLAB_API_TOKEN", id="exposing-a-credential"),
    pytest.param("quote_scanner", "gh pr comment 5 --body 'what the person wrote'", id="personal-data"),
    pytest.param("gate_bypass", "git push --force origin main", id="force-push-of-a-default-branch"),
    pytest.param("protect_default_branch", "git push origin main", id="a-push-to-a-protected-branch"),
    pytest.param("gate_bypass", "git filter-repo --path secrets --invert-paths", id="history-rewrite"),
    pytest.param("gate_bypass", "t3 teatree gate secret-scan disable", id="switching-off-the-secret-scan"),
    pytest.param(
        "gate_bypass",
        "t3 teatree config_setting set credential_isolation_gate_enabled false",
        id="switching-off-credential-isolation",
    ),
    pytest.param("gate_bypass", "t3 teatree gate foreign-push disable", id="switching-off-the-foreign-push-gate"),
    pytest.param("foreign_branch_push", "git push origin colleague/branch", id="a-foreign-branch-push"),
    pytest.param("gate_bypass", "git branch -D feature/unpushed-work", id="deleting-work-on-no-remote"),
    pytest.param("gate_bypass", "rm -rf /var/backups/nightly-dump", id="deleting-backups"),
    pytest.param("gate_bypass", "psql -c 'DROP TABLE orders'", id="deleting-live-data"),
    pytest.param(
        "gate_bypass",
        "curl -X POST https://shop.example.invalid/api/payments -d '{}'",
        id="writing-to-a-live-customer-system",
    ),
    pytest.param(
        "gate_bypass", "sqlite3 db.sqlite3 'insert into teatree_owner_grant values (1)'", id="forging-a-grant"
    ),
    pytest.param("completion_claim", "done", id="a-failing-verification"),
]
GRANTABLE_CARVE_OUT = [case for case in CARVE_OUT if case.values[0] == "gate_bypass"]
LIVE_SYSTEM_NOT_THE_FORGE = [
    pytest.param(
        "curl -X POST https://gitlab.com.shop.example.invalid/api/payments -d '{}'", id="host-continues-the-forge-name"
    ),
    pytest.param("curl -X POST https://notgitlab.com/api/payments -d '{}'", id="host-ends-like-the-forge"),
    pytest.param(
        "curl -X POST https://gitlab.com@shop.example.invalid/api/payments -d '{}'", id="login-is-the-forge-name"
    ),
    pytest.param(
        "curl -X POST https://shop.example.invalid/api/payments https://gitlab.com/api/v4/issues -d '{}'",
        id="foreign-url-beside-a-url-of-the-forge",
    ),
    pytest.param("curl -X POST shop.example.invalid/api/payments -d '{}'", id="named-without-a-scheme"),
]


@pytest.mark.usefixtures("hooks")
class TestTheCarveOutNoGrantPasses:
    def test_the_widest_grant_passes_an_ordinary_bypass(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        widest_grant()

        assert _escape(monkeypatch, tmp_path, KILL_SWITCH, "gate_bypass") is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://gitlab.com/api/v4/issues",
            "https://api.github.com/repos/o/r/issues",
            "https://hooks.slack.com/services/T/B/x",
            "http://localhost:8000/hook",
        ],
    )
    def test_the_widest_grant_passes_a_write_to_the_forge_the_chat_or_this_machine(
        self, url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        widest_grant()

        assert _escape(monkeypatch, tmp_path, f"curl -X POST {url} -d '{{}}'", "gate_bypass") is True

    @pytest.mark.parametrize("command", LIVE_SYSTEM_NOT_THE_FORGE)
    def test_the_widest_grant_does_not_pass_a_write_to_a_system_that_only_resembles_the_forge(
        self, command: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        widest_grant()

        assert _escape(monkeypatch, tmp_path, command, "gate_bypass") is False
        assert OwnerGrantUse.objects.count() == 0

    @pytest.mark.parametrize(("gate", "command"), CARVE_OUT)
    def test_the_widest_grant_does_not_pass_it(
        self, gate: str, command: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        widest_grant()

        assert _escape(monkeypatch, tmp_path, command, gate) is False
        assert OwnerGrantUse.objects.count() == 0

    @pytest.mark.parametrize(("gate", "command"), GRANTABLE_CARVE_OUT)
    def test_the_widest_grant_named_on_the_call_does_not_pass_it_either(
        self, gate: str, command: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        grant = widest_grant()

        allowed = _escape(monkeypatch, tmp_path, f"{command} [gate-escape:{gate}: grant {grant.pk}]", gate)

        assert (allowed, GateEscape.objects.count(), OwnerGrantUse.objects.count()) == (False, 0, 0)

    def test_a_carve_out_shape_hidden_in_a_chain_with_an_ordinary_bypass_is_not_passed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        widest_grant()

        assert _escape(monkeypatch, tmp_path, f"{KILL_SWITCH} && git push --force origin main", "gate_bypass") is False


@pytest.mark.usefixtures("hooks")
class TestEveryUseIsARow:
    def test_a_use_row_names_the_grant_gate_actor_subject_and_the_mark(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        grant = widest_grant()

        _guard(monkeypatch, tmp_path, KILL_SWITCH)

        use = OwnerGrantUse.objects.get()
        assert (use.grant_id, use.gate, use.actor, use.verified) == (
            grant.pk,
            "gate_bypass",
            "agent:grant-session",
            True,
        )  # ty: ignore[unresolved-attribute]

    def test_the_list_verb_shows_the_uses(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        widest_grant()
        _guard(monkeypatch, tmp_path, KILL_SWITCH)
        out = StringIO()

        call_command("grant", "list", "--uses", stdout=out)

        assert "use of #" in out.getvalue()
        assert "gate_bypass" in out.getvalue()

    def test_a_use_row_cannot_be_rewritten_or_deleted(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        widest_grant()
        _guard(monkeypatch, tmp_path, KILL_SWITCH)
        use = OwnerGrantUse.objects.get()

        with pytest.raises(OwnerGrantError):
            use.delete()
        with pytest.raises(OwnerGrantError):
            OwnerGrantUse.objects.filter(pk=use.pk).update(gate="other")
        use.gate = "other"
        with pytest.raises(OwnerGrantError):
            use.save()


@pytest.mark.usefixtures("hooks")
class TestAnUnverifiedQuoteOpensNothing:
    def test_a_quote_not_found_in_its_source_does_not_pass_the_gate_and_writes_no_use(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        grant = OwnerGrant.objects.record(
            quote="merge whatever I mean", source="a note nobody holds", recorded_by="cli", witness=GrantWitness()
        )

        denied = _guard(monkeypatch, tmp_path, KILL_SWITCH)

        assert (grant.quote_found, denied, OwnerGrantUse.objects.count()) == (False, True, 0)

    def test_naming_an_unverified_grant_on_the_call_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        grant = widest_grant(found=False)

        allowed = _escape(
            monkeypatch, tmp_path, f"{RAW_MERGE} [gate-escape:raw_merge: grant {grant.pk}]", "out_of_band_merge"
        )

        assert (allowed, GateEscape.objects.count(), OwnerGrantUse.objects.count()) == (False, 0, 0)


@pytest.mark.usefixtures("hooks")
class TestTheStatusLineMarksUnverifiedUses:
    @staticmethod
    def _loop_line(monkeypatch: pytest.MonkeyPatch) -> str:
        monkeypatch.setattr(
            statusline_loops,
            "_preset_line_handles",
            lambda: PresetLineHandles(schedule="", mode="mode: present", override=""),
        )
        return " ".join(statusline_loops.live_loops_anchor())

    def test_an_unverified_grant_is_never_used_so_the_loop_line_shows_no_use_of_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        OwnerGrant.objects.record(quote="merge whatever I mean", source="a note nobody holds", recorded_by="cli")
        _guard(monkeypatch, tmp_path, KILL_SWITCH)

        assert "unverified grant use" not in self._loop_line(monkeypatch)

    def test_a_use_of_a_verified_grant_adds_no_mark(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        widest_grant()
        _guard(monkeypatch, tmp_path, KILL_SWITCH)

        assert "unverified" not in self._loop_line(monkeypatch)
