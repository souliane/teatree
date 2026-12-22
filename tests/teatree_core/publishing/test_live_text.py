"""The one scan every published text crosses: the publish command and the merge gate share it."""

import re
from pathlib import Path

import pytest

from teatree.core.publishing import owner_words
from teatree.core.publishing.live_text import FindingKind, scan_live_text

_REPO = "souliane/teatree"
_FOOTER = "\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)"
_OWN_ISSUE = "souliane/teatree#12"
_SRC = Path(__file__).resolve().parents[3] / "src" / "teatree"


#: Recorded owner words, synthetic. Long enough that a quoted reproduction crosses the eight-word window.
_OWNER_WORDS = "every summary written about a request must use the author's own words and never copy the message"


@pytest.fixture(autouse=True)
def _no_recorded_owner_words(monkeypatch: pytest.MonkeyPatch) -> None:
    """These scans run without a database; the recorded-words reader has its own tests in test_owner_words."""
    monkeypatch.setattr(owner_words, "recorded_owner_words", list)


def _kinds(text: str, allowed: frozenset[str] = frozenset()) -> set[FindingKind]:
    return {finding.kind for finding in scan_live_text(text, _REPO, "github", allowed).findings}


class TestClosingKeywords:
    @pytest.mark.parametrize(
        "text",
        [
            "Closes #12",
            "fixes: #12",
            "Resolved souliane/teatree#12",
            "closes https://github.com/souliane/teatree/issues/12",
        ],
    )
    def test_a_closing_keyword_is_a_finding(self, text: str) -> None:
        assert FindingKind.CLOSING_KEYWORD in _kinds(text)

    @pytest.mark.parametrize(
        "text",
        ["Closes #12", "Fixes souliane/teatree#12", "Resolves https://github.com/souliane/teatree/issues/12"],
    )
    def test_the_allowed_ref_passes_in_every_spelling(self, text: str) -> None:
        assert _kinds(text, frozenset({_OWN_ISSUE})) == set()

    def test_another_ref_is_still_a_finding_when_one_is_allowed(self) -> None:
        assert _kinds("Closes #13", frozenset({_OWN_ISSUE})) == {FindingKind.CLOSING_KEYWORD}

    def test_a_ref_in_another_repo_is_not_the_allowed_one(self) -> None:
        assert _kinds("Closes other/repo#12", frozenset({_OWN_ISSUE})) == {FindingKind.CLOSING_KEYWORD}

    def test_a_relates_to_line_is_clean(self) -> None:
        assert _kinds("Relates to #12") == set()


class TestPlaceholderLink:
    def test_the_internal_placeholder_link_is_a_finding(self) -> None:
        title = "feat(brief): rules reach every brief (https://t3.invalid/factory/loop/issues/1#directive-impl=4)"
        assert _kinds(title) == {FindingKind.PLACEHOLDER_LINK}

    def test_a_real_work_item_link_is_clean(self) -> None:
        assert _kinds("feat(brief): rules (https://gitlab.com/acme/app/-/work_items/4)") == set()


class TestAiSignature:
    def test_a_robot_footer_is_a_finding(self) -> None:
        assert FindingKind.AI_SIGNATURE in _kinds(f"Tidies it.\n\n{_FOOTER}")

    def test_a_footer_described_in_prose_is_clean(self) -> None:
        assert _kinds(f"Refuses a body ending in `{_FOOTER}`.") == set()


@pytest.mark.real_merge_privacy_scan
class TestPublicTargetScans:
    def test_a_private_ip_to_a_public_repo_is_a_leak(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_, **__: True)
        verdict = scan_live_text("Connect to 10.24.8.9", _REPO, "github")  # privacy-scan:allow synthetic fixture
        assert FindingKind.LEAK in {finding.kind for finding in verdict.findings}
        assert "generic:private_ip" in verdict.render()

    def test_a_structured_user_quote_to_a_public_repo_is_a_quote_finding(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_, **__: True)
        verdict = scan_live_text('> "Never merge on a Friday," the owner wrote.', _REPO, "github")
        assert {finding.kind for finding in verdict.findings} == {FindingKind.USER_QUOTE}

    def test_the_same_text_to_a_private_repo_is_clean(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_, **__: False)
        assert scan_live_text("Connect to 10.24.8.9", _REPO, "github").clean  # privacy-scan:allow synthetic fixture


class TestOwnerWords:
    """The owner's words stay off every repository, so this finding does not depend on visibility."""

    @pytest.fixture(autouse=True)
    def _private_target(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_, **__: False)

    def test_a_text_that_reproduces_the_owner_is_a_finding_on_a_private_target(self) -> None:
        verdict = scan_live_text(f"Context.\n\n> {_OWNER_WORDS}\n", _REPO, "github", owner_words=[_OWNER_WORDS])
        assert {finding.kind for finding in verdict.findings} == {FindingKind.OWNER_WORDS}

    def test_the_finding_tells_the_writer_to_paraphrase_without_repeating_the_words(self) -> None:
        verdict = scan_live_text(f"> {_OWNER_WORDS}", _REPO, "github", owner_words=[_OWNER_WORDS])
        assert "own words" in verdict.render()
        assert "never copy the message" not in verdict.render()

    def test_a_paraphrase_is_clean(self) -> None:
        text = "Summaries are written in the author voice."
        assert scan_live_text(text, _REPO, "github", owner_words=[_OWNER_WORDS]).clean

    def test_the_recorded_words_are_read_when_none_are_given(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(owner_words, "recorded_owner_words", lambda: [_OWNER_WORDS])
        assert not scan_live_text(f"> {_OWNER_WORDS}", _REPO, "github").clean


def test_the_closing_reference_pattern_is_defined_in_exactly_one_module() -> None:
    definitions = [
        path.relative_to(_SRC).as_posix()
        for path in _SRC.rglob("*.py")
        if re.search(r"^CLOSING_REFERENCE_RE\s*=", path.read_text(encoding="utf-8"), re.MULTILINE)
    ]
    assert definitions == ["utils/close_keywords.py"]
