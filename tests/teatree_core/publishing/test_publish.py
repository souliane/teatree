"""publish_text: scan, write, read back, rescan; a text that is not provably clean live exits non-zero."""

from contextlib import AbstractContextManager
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.modelkit import gate_registry
from teatree.core.models import SendAudit
from teatree.core.publishing.publish import PublishKind, PublishRefusedError, PublishRequest, publish_text
from tests._declared_repos import declaring, entry
from tests._send_gate import allow_github_repos
from tests.teatree_core.publishing._recording_host import SELF_LOGIN, FakeCodeHost, RecordingHost

_PR = "https://github.com/souliane/teatree/pull/5870"
_ISSUE = "https://github.com/souliane/teatree/issues/12"
_FOOTER = "\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)"
_EXTERNAL_LOGIN = "a-colleague"


@pytest.fixture(autouse=True)
def _private_allowlisted_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.gates.privacy_gate.target_is_public", lambda *_, **__: False)
    allow_github_repos("souliane/teatree")


def _request(text: str, kind: PublishKind = PublishKind.PR_BODY, *, closes: tuple[str, ...] = ()) -> PublishRequest:
    return PublishRequest(kind=kind, target=_PR if kind is PublishKind.PR_BODY else _ISSUE, text=text, closes=closes)


class TestProposedTextIsScannedBeforeAnyWrite(TestCase):
    def test_a_closing_keyword_is_refused_with_zero_writes(self) -> None:
        host = RecordingHost()
        with pytest.raises(PublishRefusedError, match="closing keyword"):
            publish_text(_request("Tidies it.\n\nCloses #12"), host)
        assert host.writes == []

    def test_the_same_body_without_the_keyword_is_written_once(self) -> None:
        host = RecordingHost()
        result = publish_text(_request("Tidies it.\n\nRelates to #12"), host)
        assert [(kind, target) for kind, target, _ in host.writes] == [(PublishKind.PR_BODY, _PR)]
        assert result.text == "Tidies it.\n\nRelates to #12"

    def test_closes_permits_only_the_named_ref(self) -> None:
        host = RecordingHost()
        publish_text(_request("Closes #12", closes=("souliane/teatree#12",)), host)
        assert len(host.writes) == 1
        with pytest.raises(PublishRefusedError, match="closing keyword"):
            publish_text(_request("Closes #13", closes=("souliane/teatree#12",)), host)
        assert len(host.writes) == 1

    def test_an_ai_signature_is_refused_with_zero_writes(self) -> None:
        host = RecordingHost()
        with pytest.raises(PublishRefusedError, match="AI-signature"):
            publish_text(_request(f"Tidies it.\n\n{_FOOTER}"), host)
        assert host.writes == []

    def test_an_empty_text_is_refused_with_zero_writes(self) -> None:
        host = RecordingHost()
        with pytest.raises(PublishRefusedError, match="empty"):
            publish_text(_request("  \n"), host)
        assert host.writes == []


class TestTheWordingCheckFollowsWhoReadsTheRepository(TestCase):
    BODY = "Tidies the parser so the factory reads every row."

    def _declared(self, *, product_workflow: bool, readable: bool = True) -> AbstractContextManager[None]:
        teatree = entry("teatree", "souliane/teatree", forge="github", product_workflow=product_workflow)
        return declaring([teatree], readable=readable)

    def test_a_body_naming_the_machinery_is_held_with_zero_writes_where_colleagues_read_it(self) -> None:
        for readable, refusal in ((True, "names the machinery"), (False, "closed to the factory's writes")):
            with self.subTest(list_readable=readable):
                host = RecordingHost()

                with (
                    self._declared(product_workflow=True, readable=readable),
                    pytest.raises(PublishRefusedError, match=refusal),
                ):
                    publish_text(_request(self.BODY), host)

                assert host.writes == []

    def test_the_same_body_on_the_owners_own_repository_is_published_and_read_back(self) -> None:
        host = RecordingHost()

        with self._declared(product_workflow=False):
            result = publish_text(_request(self.BODY), host)

        assert (host.writes, result.text) == ([(PublishKind.PR_BODY, _PR, self.BODY)], self.BODY)


class TestPullRequestTextThatDefersWorkNeedsAnOpenObligation(TestCase):
    OPEN = 12

    def setUp(self) -> None:
        patched = patch.dict(gate_registry._REGISTRY)
        patched.start()
        self.addCleanup(patched.stop)
        gate_registry.register_resolver(gate_registry.OPEN_OBLIGATION, lambda pk: pk == self.OPEN)

    def test_a_deferring_pr_text_is_refused_with_zero_writes(self) -> None:
        for kind in (PublishKind.PR_BODY, PublishKind.PR_TITLE):
            with self.subTest(kind=kind):
                host = RecordingHost()
                request = PublishRequest(kind=kind, target=_PR, text="Adds the retry; the rest comes later")

                with pytest.raises(PublishRefusedError, match="defers work"):
                    publish_text(request, host, code_host=FakeCodeHost(author=SELF_LOGIN))

                assert host.writes == []

    def test_the_same_body_citing_an_open_obligation_is_written(self) -> None:
        host = RecordingHost()

        publish_text(_request(f"Adds the retry; the rest comes later: obligation:{self.OPEN}"), host)

        assert len(host.writes) == 1

    def test_a_comment_that_says_follow_up_is_not_pr_text(self) -> None:
        host = RecordingHost()

        publish_text(_request("A follow-up is welcome", PublishKind.COMMENT), host)

        assert len(host.writes) == 1


class TestLiveTextIsReadBackAndRescanned(TestCase):
    def test_a_forge_that_appends_a_banned_trailer_is_refused(self) -> None:
        host = RecordingHost(appended=f"\n\n{_FOOTER}")
        with pytest.raises(PublishRefusedError, match="AI-signature"):
            publish_text(_request("Tidies it."), host)
        assert len(host.writes) == 1

    def test_a_forge_that_returns_different_text_is_refused(self) -> None:
        host = RecordingHost(replaced_with="something else entirely")
        with pytest.raises(PublishRefusedError, match="differs"):
            publish_text(_request("Tidies it."), host)

    def test_an_unreadable_forge_is_refused(self) -> None:
        host = RecordingHost(unreadable=True)
        with pytest.raises(PublishRefusedError, match="could not be read back"):
            publish_text(_request("Tidies it."), host)

    def test_a_forge_that_appends_a_closing_keyword_is_refused(self) -> None:
        host = RecordingHost(appended="\n\nCloses #99")
        with pytest.raises(PublishRefusedError, match="closing keyword"):
            publish_text(_request("Tidies it."), host)

    def test_a_comment_and_an_issue_body_publish_through_their_own_kinds(self) -> None:
        host = RecordingHost()
        publish_text(_request("A note.", PublishKind.COMMENT), host)
        publish_text(_request("A body.", PublishKind.ISSUE_BODY), host, code_host=FakeCodeHost(author=SELF_LOGIN))
        assert [kind for kind, _, _ in host.writes] == [PublishKind.COMMENT, PublishKind.ISSUE_BODY]


class TestAnUnlistedDestinationIsRefused(TestCase):
    def test_a_repo_off_the_send_proxy_allowlist_gets_zero_writes(self) -> None:
        allow_github_repos("someone/else")
        host = RecordingHost()
        with pytest.raises(PublishRefusedError, match="allowlist"):
            publish_text(_request("Tidies it."), host)
        assert host.writes == []


class TestIssueBodyRespectsRule13(TestCase):
    """It must not become the unguarded back door ``ticket comment`` closes.

    ``publish issue-body`` must refuse a ticket we did not file, same as
    ``ticket comment`` already does.
    """

    def test_an_externally_authored_issue_is_refused_with_zero_writes(self) -> None:
        host = RecordingHost()
        code_host = FakeCodeHost(author=_EXTERNAL_LOGIN)
        with pytest.raises(PublishRefusedError, match="not authored by"):
            publish_text(_request("A body.", PublishKind.ISSUE_BODY), host, code_host=code_host)
        assert host.writes == []

    def test_our_own_issue_publishes_normally(self) -> None:
        host = RecordingHost()
        code_host = FakeCodeHost(author=SELF_LOGIN)
        result = publish_text(_request("A body.", PublishKind.ISSUE_BODY), host, code_host=code_host)
        assert result.text == "A body."
        assert len(host.writes) == 1

    def test_the_check_does_not_apply_to_a_pr_body_or_a_comment(self) -> None:
        """Rule 13 is "our tickets only" — a PR body/comment carries no such restriction."""
        host = RecordingHost()
        code_host = FakeCodeHost(author=_EXTERNAL_LOGIN)
        publish_text(_request("Tidies it.", PublishKind.PR_BODY), host, code_host=code_host)
        publish_text(_request("A note.", PublishKind.COMMENT), host, code_host=code_host)
        assert len(host.writes) == 2

    def test_no_code_host_given_refuses_an_issue_body_with_zero_writes(self) -> None:
        """Fail closed: with no ``CodeHostBackend`` to re-confirm authorship, an issue body is never written."""
        host = RecordingHost()
        with pytest.raises(PublishRefusedError, match="no code host"):
            publish_text(_request("A body.", PublishKind.ISSUE_BODY), host)
        assert host.writes == []

    def test_no_code_host_still_publishes_a_pr_body_and_a_comment(self) -> None:
        """Rule 13 is "our tickets only": a PR body or comment needs no code host to be written."""
        host = RecordingHost()
        publish_text(_request("Tidies it.", PublishKind.PR_BODY), host)
        publish_text(_request("A note.", PublishKind.COMMENT), host)
        assert len(host.writes) == 2


class TestAPrTitleIsPublishedLikeABody(TestCase):
    def test_a_title_is_written_once_read_back_and_returned(self) -> None:
        host = RecordingHost()

        result = publish_text(
            PublishRequest(kind=PublishKind.PR_TITLE, target=_PR, text="feat(x): a title"), host, code_host=host.backend
        )

        assert [(kind, text) for kind, _target, text in host.writes] == [(PublishKind.PR_TITLE, "feat(x): a title")]
        assert result.text == "feat(x): a title"

    def test_a_multi_line_title_is_refused_with_zero_writes(self) -> None:
        host = RecordingHost()

        with pytest.raises(PublishRefusedError, match="one line"):
            publish_text(
                PublishRequest(kind=PublishKind.PR_TITLE, target=_PR, text="a\nb"), host, code_host=host.backend
            )

        assert host.writes == []

    def test_an_ai_signature_in_a_title_is_refused_with_zero_writes(self) -> None:
        host = RecordingHost()

        with pytest.raises(PublishRefusedError, match="AI-signature"):
            publish_text(
                PublishRequest(kind=PublishKind.PR_TITLE, target=_PR, text=_FOOTER), host, code_host=host.backend
            )

        assert host.writes == []

    def test_a_forge_that_keeps_a_different_title_is_refused(self) -> None:
        host = RecordingHost(replaced_with="another title")

        with pytest.raises(PublishRefusedError, match="differs"):
            publish_text(
                PublishRequest(kind=PublishKind.PR_TITLE, target=_PR, text="feat(x): a title"),
                host,
                code_host=host.backend,
            )


class TestATitleIsHeldToTheSameRulesAsABody(TestCase):
    def test_a_redact_term_is_refused_for_a_title_exactly_like_a_body(self) -> None:
        text = "fix quartzbridge-shop handling"
        for kind in (PublishKind.PR_BODY, PublishKind.PR_TITLE):
            with self.subTest(kind=kind.value):
                host = RecordingHost()
                with (
                    patch(
                        "teatree.core.gates.privacy_gate.overlay_privacy_rules",
                        return_value=(["quartzbridge-shop"], []),
                    ),
                    patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
                    pytest.raises(PublishRefusedError, match="privacy gate refused"),
                ):
                    publish_text(PublishRequest(kind=kind, target=_PR, text=text), host, code_host=host.backend)

                assert host.writes == []

    def test_a_title_write_is_audited_like_a_body_write(self) -> None:
        for kind in (PublishKind.PR_BODY, PublishKind.PR_TITLE):
            with self.subTest(kind=kind.value):
                host = RecordingHost()

                publish_text(PublishRequest(kind=kind, target=_PR, text="a plain text"), host, code_host=host.backend)

                assert SendAudit.objects.filter(action=f"publish-{kind.value}", target=_PR).exists()

    def test_a_pr_that_a_colleague_wrote_cannot_be_retitled(self) -> None:
        host = RecordingHost()
        colleague = FakeCodeHost(author=_EXTERNAL_LOGIN)

        with pytest.raises(PublishRefusedError, match="not authored by the owner"):
            publish_text(
                PublishRequest(kind=PublishKind.PR_TITLE, target=_PR, text="feat(x): a title"),
                host,
                code_host=colleague,
            )

        assert host.writes == []

    def test_a_pr_whose_author_cannot_be_read_cannot_be_retitled(self) -> None:
        host = RecordingHost()

        with pytest.raises(PublishRefusedError, match="could not read"):
            publish_text(
                PublishRequest(kind=PublishKind.PR_TITLE, target=_PR, text="feat(x): a title"),
                host,
                code_host=_UnreadablePr(author=SELF_LOGIN),
            )

        assert host.writes == []

    def test_no_code_host_refuses_a_title_with_zero_writes(self) -> None:
        host = RecordingHost()

        with pytest.raises(PublishRefusedError, match="no code host"):
            publish_text(PublishRequest(kind=PublishKind.PR_TITLE, target=_PR, text="feat(x): a title"), host)

        assert host.writes == []


class _UnreadablePr(FakeCodeHost):
    def get_pr_author(self, *, pr_url: str) -> str:
        msg = "the forge is down"
        raise OSError(msg)
