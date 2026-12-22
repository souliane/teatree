"""Tests for the egress-chokepoint wrapper ``scan_outbound_text``.

``scan_outbound_text`` derives public-ness from the bash gates' visibility axis
(``target_is_public`` → ``is_public_destination``) — NOT a per-overlay
``public_repos`` list — and delegates to the pure :func:`scan_for_publication`
with the overlay's redact/quote rules plus the always-on built-in quote anchors.

The MANDATORY anti-inertness test (``test_real_config_blocks_quote_anchor_leak_to_public_repo``)
mocks NONE of the gate's rules or public-ness resolution — only the network
visibility probe — and proves a leaking body to ``teatree`` is BLOCKED
against the real resolved config (the gap the prior version shipped: empty
``public_repos`` made the gate inert).
"""

from collections.abc import Callable, Sequence
from types import SimpleNamespace

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.core import backend_factory
from teatree.core.gates import privacy_gate
from teatree.core.gates.privacy_gate import format_refusal, scan_outbound_text
from teatree.hooks import _repo_visibility, publish_destination

REAL_PUBLIC = "souliane/teatree"
REDACT = "SECRETCORP"


@pytest.fixture
def inject_rules(monkeypatch: pytest.MonkeyPatch):
    def _set(*, public: bool, redact: Sequence[str] = (), block: Sequence[str] = ()) -> None:
        monkeypatch.setattr(privacy_gate, "target_is_public", lambda _repo, _forge: public)
        monkeypatch.setattr(privacy_gate, "overlay_privacy_rules", lambda _name="": (list(redact), list(block)))

    return _set


def test_real_config_blocks_quote_anchor_leak_to_public_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    # No mock of the overlay rules or public-ness — only the network probe — so
    # the block comes from the REAL resolved config: teatree is public
    # via the visibility axis and the built-in quote anchors always fire.
    monkeypatch.setattr(_repo_visibility, "probe_visibility", lambda _slug: "PUBLIC")
    result = scan_outbound_text(
        text="Posting what the user said verbatim to the public PR.",
        target_repo=REAL_PUBLIC,
        forge="github",
    )
    assert result.refused
    assert result.is_public


def test_real_config_public_repo_scanned_even_when_probe_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    # Probe returns None (tool absent) → the visibility axis fails CLOSED to
    # public, so the leak is still blocked — detection failure never disables it.
    monkeypatch.setattr(_repo_visibility, "probe_visibility", lambda _slug: None)
    monkeypatch.setattr(_repo_visibility, "_read_visibility_cache", lambda _slug: None)
    result = scan_outbound_text(
        text="The user said this verbatim and it must not leak.",
        target_repo=REAL_PUBLIC,
        forge="github",
    )
    assert result.refused


def test_blocks_overlay_redact_term_on_public_repo(inject_rules) -> None:
    inject_rules(public=True, redact=[REDACT])
    result = scan_outbound_text(text=f"This review note touches {REDACT} internals.", target_repo=REAL_PUBLIC)
    assert result.refused
    assert any(match.pattern_name == f"redact:{REDACT}" for match in result.matches)


def test_blocks_builtin_quote_anchor_with_no_overlay_terms(inject_rules) -> None:
    inject_rules(public=True)
    result = scan_outbound_text(text="The user said this verbatim in chat.", target_repo=REAL_PUBLIC)
    assert result.refused


def test_clean_body_passes(inject_rules) -> None:
    inject_rules(public=True, redact=[REDACT])
    result = scan_outbound_text(text="A perfectly ordinary review note.", target_repo=REAL_PUBLIC)
    assert not result.refused


def test_private_target_passes_same_leaking_content(inject_rules) -> None:
    inject_rules(public=False, redact=[REDACT])
    result = scan_outbound_text(text=f"This touches {REDACT} verbatim user said.", target_repo="acme/private")
    assert not result.refused
    assert result.is_public is False


class TestAProvenPrivateTargetRunsNoPersonalOrHostDetector:
    """Email, home-path, IP and host-name shapes are checked for a public or unproven target only."""

    BODY = "mail person@firm.tld from /Users/person/x on 10.0.0.5 at db.internal.corp"  # privacy-scan:allow synthetic

    def test_a_private_target_passes_every_shape(self, inject_rules: Callable[..., None]) -> None:
        inject_rules(public=False)
        assert not scan_outbound_text(text=self.BODY, target_repo="acme/private").refused
        assert (
            privacy_gate.refusal_for_pr_generic_findings(
                title="fix", description=self.BODY, target_repo="acme/private", forge="gitlab"
            )
            is None
        )

    def test_a_public_target_refuses_each_shape_with_no_exemption(self, inject_rules: Callable[..., None]) -> None:
        inject_rules(public=True)
        found = {match.pattern_name for match in scan_outbound_text(text=self.BODY, target_repo=REAL_PUBLIC).matches}
        assert {"generic:email", "generic:home_path", "generic:private_ip", "generic:internal_hostname"} <= found

    def test_a_credential_is_refused_on_a_public_target(self, inject_rules: Callable[..., None]) -> None:
        inject_rules(public=True)
        token = "glpat-" + "X" * 20
        assert scan_outbound_text(text=f"Token {token}", target_repo=REAL_PUBLIC).refused


class TestFullForgeUrlTarget:
    """A URL-shaped ``target_repo`` classifies as the SLUG it names, both directions.

    The programmatic publish paths (``t3 ... ticket comment``/``create-sub`` via
    ``route_forge_write``, the on-behalf ``reply_transport``) name their destination
    by full issue/work-item URL, not by bare slug. Nothing here mocks
    ``target_is_public``: the classifier under test is the real
    ``is_public_destination``, driven off a seeded config, so an internal URL is a
    clean pass AND a genuinely-public URL still refuses the same body.
    """

    LEAKING = f"This note names {REDACT} internals."

    @pytest.fixture
    def internal_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            _repo_visibility,
            "probe_visibility",
            lambda slug: "PRIVATE" if slug.startswith("gitlab.example/internalcorp/") else None,
        )
        monkeypatch.setattr(privacy_gate, "overlay_privacy_rules", lambda _name="": ([REDACT], []))

    def test_internal_work_item_url_passes_flagged_body(self, internal_config) -> None:
        result = scan_outbound_text(
            text=self.LEAKING,
            target_repo="https://gitlab.example/internalcorp/group/app/-/work_items/14",
            forge="gitlab",
        )
        assert result.is_public is False
        assert not result.refused

    def test_public_issue_url_still_refuses_the_same_body(
        self, internal_config, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_repo_visibility, "probe_visibility", lambda _slug: "PUBLIC")
        result = scan_outbound_text(
            text=self.LEAKING,
            target_repo=f"https://github.com/{REAL_PUBLIC}/issues/5",
            forge="github",
        )
        assert result.is_public
        assert result.refused

    def test_self_hosted_private_remote_exempts_generated_pr_body(
        self, internal_config, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            _repo_visibility,
            "probe_visibility",
            lambda slug: "PRIVATE" if slug.startswith("gitlab.corp.example/group/repo") else None,
        )

        assert (
            privacy_gate.refusal_for_pr_generic_findings(
                title="fix",
                description="Contact person@firm.tld",  # privacy-scan:allow synthetic detector fixture
                target_repo="git@gitlab.corp.example:group/repo.git",
                forge="",
            )
            is None
        )  # privacy-scan:allow synthetic fixture


def test_classification_error_fails_closed_to_scanning(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: object, **_kwargs: object) -> bool:
        raise RuntimeError

    # ``target_is_public`` re-imports ``is_public_destination`` per call, so
    # patching it here makes the classification raise → the gate must fail
    # CLOSED (treat as public, scan), so the built-in anchor still blocks.
    monkeypatch.setattr(publish_destination, "is_public_destination", _boom)
    monkeypatch.setattr(privacy_gate, "overlay_privacy_rules", lambda _name="": ([], []))
    result = scan_outbound_text(text="User mandate (verbatim leak here.", target_repo=REAL_PUBLIC, forge="github")
    assert result.refused


def test_overlay_redact_rules_empty_when_no_overlay_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    # An EMPTY registry is the only case with genuinely no overlay rules to lose:
    # the built-in quote anchors stay the floor. An AMBIGUOUS registry is NOT this
    # case — see tests/teatree_core/gates/test_privacy_gate_multi_overlay.py.
    def _raise(*_args: object, **_kwargs: object) -> object:
        raise ImproperlyConfigured

    monkeypatch.setattr(privacy_gate, "get_overlay", _raise)
    assert privacy_gate.overlay_privacy_rules() == ([], [])


def test_overlay_redact_rules_read_from_resolved_overlay_config(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SimpleNamespace(privacy_redact_terms=[REDACT], privacy_block_patterns=["custom-pattern"])
    monkeypatch.setattr(privacy_gate, "get_overlay", lambda *_a, **_k: SimpleNamespace(config=config))
    assert privacy_gate.overlay_privacy_rules() == ([REDACT], ["custom-pattern"])


# --- F2.2: overlay-rule RESOLUTION FAILURE fails the public publish CLOSED + loud ---

_RESOLUTION_FAILURE_MSG = "overlay registry wedged"


def test_overlay_rules_none_on_genuine_resolution_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    # An overlay IS present but reading it raises an UNEXPECTED error (not the
    # ImproperlyConfigured that means "no single overlay"). The overlay's own
    # redact/block rules would silently vanish, so the resolver returns None.
    def _boom(*_a: object, **_k: object) -> object:
        raise RuntimeError(_RESOLUTION_FAILURE_MSG)

    monkeypatch.setattr(privacy_gate, "get_overlay", _boom)
    assert privacy_gate.overlay_privacy_rules() is None


def test_overlay_rules_none_when_config_fields_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    # get_overlay() resolves, but reading the privacy fields off the config raises
    # → a present-but-unreadable overlay is a resolution failure → None (fail closed).
    class _AngryConfig:
        @property
        def privacy_redact_terms(self) -> list[str]:
            raise RuntimeError(_RESOLUTION_FAILURE_MSG)

        @property
        def privacy_block_patterns(self) -> list[str]:
            return []

    monkeypatch.setattr(privacy_gate, "get_overlay", lambda *_a, **_k: SimpleNamespace(config=_AngryConfig()))
    assert privacy_gate.overlay_privacy_rules() is None


def test_public_publish_refused_when_overlay_rules_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    # The confidentiality boundary: a PUBLIC target whose overlay rules cannot be
    # resolved is REFUSED (fail closed + loud), NOT scanned with only the built-ins.
    monkeypatch.setattr(privacy_gate, "target_is_public", lambda _repo, _forge: True)
    monkeypatch.setattr(privacy_gate, "overlay_privacy_rules", lambda _name="": None)
    result = scan_outbound_text(text="A perfectly ordinary note.", target_repo=REAL_PUBLIC, forge="github")
    assert result.refused
    assert result.is_public
    assert any(match.pattern_name == "overlay-rules-unresolvable" for match in result.matches)


def test_private_target_not_refused_even_when_rules_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    # A provably-PRIVATE target is a clean pass regardless of rule resolution —
    # the fail-closed refusal is scoped to public targets only.
    monkeypatch.setattr(privacy_gate, "target_is_public", lambda _repo, _forge: False)
    monkeypatch.setattr(privacy_gate, "overlay_privacy_rules", lambda _name="": None)
    result = scan_outbound_text(text="A note.", target_repo="acme/private", forge="github")
    assert not result.refused
    assert result.is_public is False


@pytest.mark.parametrize(
    ("category", "body"),
    [
        ("email", "Contact person@firm.tld"),  # privacy-scan:allow synthetic fixture
        ("home_path", "Read /home/employee/report"),  # privacy-scan:allow synthetic fixture
        ("private_ip", "Connect to 10.24.8.9"),  # privacy-scan:allow synthetic fixture
        ("api_key", "Token glpat-" + "XXXXXXXXXXXXXXXX"),
        ("internal_hostname", "Host build.internal.corp"),  # privacy-scan:allow synthetic fixture
    ],
)
def test_generic_detector_blocks_public_forge_write(
    inject_rules: Callable[..., None], category: str, body: str
) -> None:
    inject_rules(public=True)

    result = scan_outbound_text(text=body, target_repo=REAL_PUBLIC)

    assert result.refused
    assert f"generic:{category}" in [match.pattern_name for match in result.matches]


def test_generic_refusal_redacts_token_and_remote_credentials() -> None:
    synthetic_api_key = "glpat-" + "XXXXXXXXXXXXXXXX"
    result = privacy_gate.PrivacyGateResult(
        target_repo="https://u:private-token@github.com/souliane/teatree.git",  # privacy-scan:allow synthetic fixture
        is_public=True,
        matches=(privacy_gate.PrivacyMatch("generic:api_key", synthetic_api_key, 0),),
    )  # privacy-scan:allow synthetic fixture

    refusal = format_refusal(result)
    assert "glpat-" + "XXXXXXXXXXXXXXXX" not in refusal
    assert "private-token" not in refusal
    assert "github.com/souliane/teatree" in refusal
    assert "[redacted]" in refusal


def test_generic_detector_exempts_public_ci_path_only_on_forge_write(inject_rules: Callable[..., None]) -> None:
    # Pins _generic_matches' forge_write=True call into generic_findings.
    inject_rules(public=True)
    body = "/home/runner/work/project"  # privacy-scan:allow synthetic fixture

    assert not scan_outbound_text(text=body, target_repo=REAL_PUBLIC).refused
    assert any(hit.category == "home_path" for hit in privacy_gate.generic_findings(body))


def test_pr_generic_refusal_is_independent_of_unreadable_term_rules(
    inject_rules: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    inject_rules(public=True)
    monkeypatch.setattr(privacy_gate, "overlay_privacy_rules", lambda _name="": None)

    refusal = privacy_gate.refusal_for_pr_generic_findings(
        title="fix",
        description="Contact person@firm.tld",  # privacy-scan:allow synthetic fixture
        target_repo=REAL_PUBLIC,
        forge="github",
    )

    assert refusal is not None
    assert "generic:email" in refusal


def test_generic_detector_ignores_push_scanner_marker_on_forge_write(inject_rules: Callable[..., None]) -> None:
    inject_rules(public=True)

    result = scan_outbound_text(
        text="Contact person@firm.tld # privacy-scan:allow", target_repo=REAL_PUBLIC
    )  # privacy-scan:allow synthetic fixture

    assert result.refused


def test_generic_detector_skips_private_forge_target(inject_rules: Callable[..., None]) -> None:
    inject_rules(public=False)

    result = scan_outbound_text(
        text="Contact person@firm.tld",  # privacy-scan:allow synthetic fixture
        target_repo="acme/private",
    )  # privacy-scan:allow synthetic fixture

    assert not result.refused


class _Workspace:
    def __init__(self, *, unshared: bool | None) -> None:
        self.unshared = unshared

    def is_internal_channel(self, channel: str) -> bool:
        if self.unshared is None:
            raise OSError(channel)
        return self.unshared


class TestTheTeamChannel:
    CHANNEL = "C0TEAM0001"
    BANNED = f"The {REDACT} onboarding moved to its new route."
    BLOCK = r"\bno-go-pattern\b"

    def _scan(
        self,
        monkeypatch: pytest.MonkeyPatch,
        text: str,
        *,
        unshared: bool | None = True,
        named: tuple[str, ...] = (CHANNEL,),
        rules: tuple[list[str], list[str]] | None = ([REDACT], [BLOCK]),
    ) -> privacy_gate.PrivacyGateResult:
        config = SimpleNamespace(
            privacy_trusted_slack_channels=list(named), privacy_redact_terms=[REDACT], privacy_block_patterns=[]
        )
        monkeypatch.setattr(privacy_gate, "get_all_overlays", lambda: {"team": SimpleNamespace(config=config)})
        monkeypatch.setattr(privacy_gate, "overlay_privacy_rules", lambda _name="": rules)
        monkeypatch.setattr(privacy_gate, "target_is_public", lambda _repo, _forge: True)

        def messaging(name: str | None = None) -> _Workspace | None:
            return _Workspace(unshared=unshared) if name == "team" else None

        monkeypatch.setattr(backend_factory, "messaging_from_overlay", messaging)
        return scan_outbound_text(text=text, target_repo=f"slack:{self.CHANNEL}")

    def test_a_named_unshared_channel_takes_the_private_terms(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert not self._scan(monkeypatch, self.BANNED).refused

    def test_it_still_refuses_a_credential(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result = self._scan(monkeypatch, "Token glpat-" + "XXXXXXXXXXXXXXXX")

        assert "generic:api_key" in [match.pattern_name for match in result.matches]
        assert result.refused

    def test_it_still_refuses_a_blocked_pattern(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._scan(monkeypatch, "it carries no-go-pattern here").refused

    def test_unreadable_overlay_rules_still_refuse(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._scan(monkeypatch, "a clean line", rules=None).refused

    @pytest.mark.parametrize("sharing", ["shared, pending, direct or unknown", "unreadable"])
    def test_a_channel_the_read_does_not_confirm_is_scanned_in_full(
        self, monkeypatch: pytest.MonkeyPatch, sharing: str
    ) -> None:
        unshared = {"shared, pending, direct or unknown": False, "unreadable": None}[sharing]

        assert self._scan(monkeypatch, self.BANNED, unshared=unshared).refused

    def test_an_unshared_channel_no_overlay_names_is_scanned_in_full(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._scan(monkeypatch, self.BANNED, named=("C0OTHER001",)).refused
