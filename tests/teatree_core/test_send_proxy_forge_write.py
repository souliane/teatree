"""The shared forge-write seam every issue/comment writer routes through.

``route_forge_write`` is the core seam hoisted out of the MCP layer's
``_scrub_forge_body`` so the public-repo leak gate + the send-proxy fire
IDENTICALLY on every forge write — the MCP tools AND the internal loop/CLI
writers (dream umbrella / memory-gap filers,
``t3`` ticket / test-plan CLIs), so core writers are held to the same scrub as the MCP tools.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.test import TestCase

from teatree.core.models import ConfigSetting, SendAudit
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.send_proxy import (
    REDACTION_PLACEHOLDER,
    OutboundBlockedError,
    OutboundLeakError,
    OwnerWordsRefusedError,
    SendBlockedError,
    SendChannel,
    channel_for_forge,
    forge_from_url,
    record_private_audit,
    route_forge_write,
)
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._owner_aliases import register_owner_aliases


class TestChannelForForge:
    def test_maps_known_forges(self) -> None:
        assert channel_for_forge("github") is SendChannel.GITHUB
        assert channel_for_forge("gitlab") is SendChannel.GITLAB

    def test_unknown_forge_falls_back_to_other(self) -> None:
        assert channel_for_forge("") is SendChannel.OTHER
        assert channel_for_forge("bitbucket") is SendChannel.OTHER


class TestPrivateForgeAudit(TestCase):
    def test_keeps_the_full_judgment_without_a_send_allowlist(self) -> None:
        text = "candidate rejected: " + "x" * 240
        record_private_audit(
            forge="gitlab",
            repo=" acme/unlisted ",
            action="gitlab_issue_create_judgment",
            target="https://gitlab.com/acme/unlisted/-/issues/5",
            text=text,
        )
        row = SendAudit.objects.get(action="gitlab_issue_create_judgment")
        assert row.payload_summary == text
        assert row.target == "https://gitlab.com/acme/unlisted/-/issues/5"
        assert row.destination == "private-judgment:gitlab:acme/unlisted"
        assert row.channel == SendChannel.OTHER.value
        assert row.allowlist_verdict == SendAudit.Verdict.WARNED
        assert row.redaction_applied is False
        assert row.redaction_matches == []

    def test_private_judgment_with_numeric_project_id_never_raises(self) -> None:
        record_private_audit(
            forge="gitlab",
            repo="12345",
            action="issue_create_judgment",
            target="https://gitlab.com/acme/widgets/-/issues/5",
            text="candidate rejected: unrelated",
        )
        row = SendAudit.objects.get(action="issue_create_judgment")
        assert row.payload_summary == "candidate rejected: unrelated"
        assert row.channel == SendChannel.OTHER.value
        assert row.destination == "private-judgment:gitlab:12345"
        assert row.allowlist_verdict == SendAudit.Verdict.WARNED

    def test_database_failure_does_not_raise(self) -> None:
        with patch("teatree.core.models.send_audit.SendAudit.objects.create", side_effect=DatabaseError("unavailable")):
            record_private_audit(
                forge="gitlab",
                repo="acme/unlisted",
                action="gitlab_issue_create_judgment",
                target="https://gitlab.com/acme/unlisted/-/issues/5",
                text="candidate rejected",
            )
        assert SendAudit.objects.count() == 0


class TestForgeFromUrl:
    def test_detects_github_and_gitlab(self) -> None:
        assert forge_from_url("https://github.com/souliane/teatree/issues/1") == "github"
        assert forge_from_url("https://gitlab.com/acme/widgets/-/issues/1") == "gitlab"

    def test_unknown_host_is_blank(self) -> None:
        assert forge_from_url("souliane/teatree") == ""


class TestRouteForgeWriteCleanPath(TestCase):
    def test_empty_body_is_a_noop_passthrough_with_no_audit(self) -> None:
        assert route_forge_write(forge="gitlab", repo="souliane/teatree", text="", action="a", target="t") == ""
        assert SendAudit.objects.count() == 0

    def test_clean_body_to_a_private_target_passes_through_and_audits(self) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["gitlab:souliane/teatree"])
        with patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False):
            out = route_forge_write(
                forge="gitlab", repo="souliane/teatree", text="a clean note", action="issue_create", target="t"
            )
        assert out == "a clean note"
        row = SendAudit.objects.get()
        assert row.channel == SendChannel.GITLAB.value
        assert row.destination == "gitlab:souliane/teatree"
        assert row.action == "issue_create"

    def test_outbound_payload_summary_keeps_its_existing_preview_cap(self) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["gitlab:souliane/teatree"])
        body = "x" * 240
        with patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False):
            assert (
                route_forge_write(forge="gitlab", repo="souliane/teatree", text=body, action="issue_create", target="t")
                == body
            )
        assert SendAudit.objects.get().payload_summary == body[:200]

    def test_documentation_ip_to_a_public_target_passes_through(self) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["gitlab:souliane/teatree"])
        with patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True):
            out = route_forge_write(
                forge="gitlab", repo="souliane/teatree", text="See 192.0.2.4", action="issue_create", target="t"
            )
        assert out == "See 192.0.2.4"
        assert SendAudit.objects.count() == 1


class TestRouteForgeWriteLeakGate(TestCase):
    def test_api_key_refusal_names_generic_category_without_displaying_token(self) -> None:
        token = "glpat-" + "XXXXXXXXXXXXXXXXXXXX"
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            pytest.raises(OutboundLeakError) as blocked,
        ):
            route_forge_write(
                forge="gitlab", repo="souliane/teatree", text=f"Token {token}", action="issue_create", target="t"
            )
        assert "generic:api_key" in str(blocked.value)
        assert token not in str(blocked.value)
        assert SendAudit.objects.count() == 0

    def test_customer_codename_to_a_public_repo_raises_before_any_audit(self) -> None:
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=(["Contoso"], [])),
            pytest.raises(OutboundLeakError, match="privacy gate refused"),
        ):
            route_forge_write(
                forge="github", repo="souliane/teatree", text="roll out for Contoso", action="a", target="t"
            )
        # The leak gate refuses BEFORE the send-proxy, so nothing is audited.
        assert SendAudit.objects.count() == 0

    def test_leak_error_is_an_outbound_blocked_error(self) -> None:
        assert issubclass(OutboundLeakError, OutboundBlockedError)
        assert issubclass(SendBlockedError, OutboundBlockedError)


class TestRouteForgeWriteOwnerWords(TestCase):
    """The owner's recorded words stay off every repository, private ones included."""

    _QUOTE = "a reply to a colleague goes out in the author's own words and never as the requester's message pasted"

    def setUp(self) -> None:
        OwnerGrant.objects.create(quote=self._QUOTE, source="slack:C1:1.1", recorded_by="listener", quote_found=True)
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["gitlab:acme/private-notes"])

    def _write(self, text: str) -> str:
        with patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False):
            return route_forge_write(forge="gitlab", repo="acme/private-notes", text=text, action="note", target="t")

    def test_a_body_that_reproduces_a_recorded_quote_is_refused_on_a_private_repo_before_any_audit(self) -> None:
        with pytest.raises(OwnerWordsRefusedError, match="own words") as refused:
            self._write(f"Context.\n\n> {self._QUOTE}\n")
        assert "pasted" not in str(refused.value)
        assert SendAudit.objects.count() == 0

    def test_a_paraphrase_passes(self) -> None:
        assert self._write("Replies are written in the author voice.") == "Replies are written in the author voice."

    def test_the_refusal_is_an_outbound_blocked_error(self) -> None:
        assert issubclass(OwnerWordsRefusedError, OutboundBlockedError)

    def test_each_body_bound_for_his_own_repository_reaches_the_decision_model_beside_his_words(self) -> None:
        register_owner_aliases("acme")
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["gitlab:acme/private-notes", "gitlab:company/app"])
        declared = {"acme": SimpleNamespace(config=SimpleNamespace(owned_repos={"gitlab.com": ["acme", "company"]}))}
        with (
            patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
            patch("teatree.core.merge.host_kind.get_all_overlays", return_value=declared),
            DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model,
        ):
            with pytest.raises(OwnerWordsRefusedError):
                self._write(f"Context.\n\n> {self._QUOTE}\n")
            self._write("Replies are written in the author voice.")
            with patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False):
                route_forge_write(
                    forge="gitlab", repo="company/app", text="A colleague's thread.", action="note", target="t"
                )

        assert [body["state"].rsplit("The text:\n", 1)[1] for body in model.bodies] == [
            f"Context.\n\n> {self._QUOTE}\n",
            "Replies are written in the author voice.",
        ]
        assert all(self._QUOTE in body["state"].split("The text:\n", 1)[0] for body in model.bodies)
        assert [(row["kind"], row["llm_choice"]) for row in recorded_rows()] == [("owner_words", 1), ("owner_words", 2)]


class TestRouteForgeWriteSendProxy(TestCase):
    def test_non_allowlisted_destination_raises_and_audits_denied(self) -> None:
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False),
            pytest.raises(SendBlockedError, match="allowlist"),
        ):
            route_forge_write(forge="github", repo="acme/blocked", text="body", action="a", target="t")
        assert SendAudit.objects.get().allowlist_verdict == SendAudit.Verdict.DENIED.value

    def test_redacts_an_allowlisted_send(self) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", ["acme/widgets"])
        with (
            patch("teatree.core.send_proxy._redact_terms", lambda _overlay: ["SECRETCORP"]),
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False),
        ):
            out = route_forge_write(
                forge="gitlab", repo="acme/widgets", text="share SECRETCORP here", action="a", target="t"
            )
        assert REDACTION_PLACEHOLDER in out
        assert "SECRETCORP" not in out
        assert SendAudit.objects.get().redaction_applied is True
