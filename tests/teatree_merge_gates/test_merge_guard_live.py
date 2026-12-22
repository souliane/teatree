"""Tests for the live ``MergeDataProvider`` wiring (t3-teatree#103, A1).

TDD — these tests are written first and fail (``get_context`` raised
``NotImplementedError`` before A1). They exercise the GitLab + Slack
resolution path with an injected ``httpx.MockTransport`` so no live
network or live host is touched.

Resolution chain under test:

    (channel_ref, slack_thread_ts)
        → read the Slack thread (conversations.replies)
        → extract the GitLab MR URL posted in the review-request message
        → parse project path + MR iid
        → GitLab: MR detail + approvals
        → populate ``MergeContext``
"""

from collections.abc import Callable

import httpx
import pytest

from teatree.core.models import ConfigSetting
from teatree.core.models.owner_grant import GrantScope, GrantWitness, OwnerGrant
from teatree.forge_client import gitlab_client
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE
from teatree.merge_gates.merge_guard_data import MergeContext
from teatree.merge_gates.merge_guard_live import LiveMergeDataProvider, _is_mr_approved
from teatree.seam_default.overlay import DefaultOverlay
from teatree.slack_bot import slack_client
from tests._declared_repos import RULED_ACTIONS, declare, entry
from tests._followup_forge_kit import declare_setting

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_MR_URL = "https://gitlab.com/example-group/example-product/-/merge_requests/9999"
_PROJECT = "example-group/example-product"
_PROJECT_ENC = "example-group%2Fexample-product"


@pytest.fixture(autouse=True)
def _the_product_merges_into_master(monkeypatch: pytest.MonkeyPatch) -> None:
    """The product repository's default branch is ``master``, the branch every merge request here targets."""
    declare(monkeypatch, [entry("example-product", _PROJECT, default_branch="master", actions=list(RULED_ACTIONS))])


def _slack_replies_payload(text: str) -> dict:
    return {
        "ok": True,
        "messages": [
            {"ts": "ts123", "text": text, "user": "U1"},
            {"ts": "ts124", "text": "looks good, approving", "user": "U2"},
        ],
    }


def _mr_payload(**over) -> dict:
    base = {
        "iid": 9999,
        "title": "fix(core): Fix login redirect (t3-teatree#103)",
        "description": "fix(core): Fix login redirect (t3-teatree#103)\n\nRelates-to t3-teatree#103",
        "target_branch": "master",
        "web_url": _MR_URL,
        "has_conflicts": False,
        "blocking_discussions_resolved": True,
    }
    base.update(over)
    return base


def _discussions_payload() -> list[dict]:
    return [
        {
            "id": "abc123",
            "notes": [
                {
                    "id": 1,
                    "author": {"username": "ExampleCodeReviewBot"},
                    "resolvable": True,
                    "resolved": True,
                    "body": "nit",
                }
            ],
        }
    ]


def _bot_discussion(disc_id: str, *, resolved: bool) -> dict:
    return {
        "id": disc_id,
        "notes": [
            {
                "id": 1,
                "author": {"username": "ExampleCodeReviewBot"},
                "resolvable": True,
                "resolved": resolved,
                "body": "nit",
            }
        ],
    }


def _many_discussions(count: int) -> list[dict]:
    return [_bot_discussion(f"disc{i}", resolved=True) for i in range(count)]


def _approvals_payload(*, approved: bool = True) -> dict:
    """The REAL GitLab ``GET /merge_requests/:iid/approvals`` shape.

    There is **no** reliable top-level ``approved`` boolean — the endpoint
    returns ``approvals_required`` / ``approvals_left`` / ``approved_by``.
    A self-consistent fixture inventing ``{"approved": True}`` is exactly
    what let prior reviews pass while production read a key GitLab never
    sends; future reviews must see the real contract.
    """
    return {
        "approvals_required": 1,
        "approvals_left": 0 if approved else 1,
        "approved_by": [{"user": {"username": "casey"}}] if approved else [],
    }


def _handler(
    *,
    mr: dict | None = None,
    discussions: list[dict] | None = None,
    approvals: dict | None = None,
    thread_text: str | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    mr = mr if mr is not None else _mr_payload()
    discussions = discussions if discussions is not None else _discussions_payload()
    approvals = approvals if approvals is not None else _approvals_payload()
    thread_text = thread_text if thread_text is not None else f"Please review {_MR_URL}"

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "slack.com/api/conversations.replies" in url:
            return httpx.Response(200, json=_slack_replies_payload(thread_text))
        if request.url.path.endswith("/merge_requests/9999/discussions"):
            return _discussions_page(request, discussions)
        if request.url.path.endswith("/merge_requests/9999/approvals"):
            return httpx.Response(200, json=approvals)
        if request.url.path.endswith("/merge_requests/9999"):
            return httpx.Response(200, json=mr)
        return httpx.Response(404, json={"message": f"unexpected {url}"})

    return handle


def _discussions_page(request: httpx.Request, discussions: list[dict]) -> httpx.Response:
    """Serve *discussions* the way GitLab does — one page plus an ``X-Next-Page`` header.

    A single-page stub cannot tell a reader that walks the pages from one that
    silently truncates at page 1, which is why the truncation went unnoticed.
    """
    per_page = int(request.url.params.get("per_page", 20))
    page = int(request.url.params.get("page", 1))
    start = (page - 1) * per_page
    chunk = discussions[start : start + per_page]
    has_next = len(discussions) > start + per_page
    return httpx.Response(200, json=chunk, headers={"X-Next-Page": str(page + 1) if has_next else ""})


def _client_with(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True, timeout=5.0)


_UNSTUBBED_GITLAB_TOKEN = gitlab_client._gitlab_token
_UNSTUBBED_SLACK_TOKEN = slack_client._slack_token


@pytest.fixture(autouse=True)
def _stub_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make token lookups deterministic without touching ``pass``."""
    monkeypatch.setattr(gitlab_client, "_gitlab_token", lambda: "glpat-test")
    monkeypatch.setattr(slack_client, "_slack_token", lambda: "xoxp-test")


# ---------------------------------------------------------------------------
# gitlab_client — thin REST helpers
# ---------------------------------------------------------------------------


class TestGitLabClientParsing:
    def test_parse_mr_url_extracts_project_and_iid(self) -> None:
        project, iid = gitlab_client.parse_mr_url(_MR_URL)
        assert project == _PROJECT
        assert iid == "9999"

    def test_parse_mr_url_rejects_non_mr_url(self) -> None:
        with pytest.raises(ValueError, match="not a GitLab merge-request URL"):
            gitlab_client.parse_mr_url("https://gitlab.com/example-group/example-product/-/issues/3")

    def test_find_mr_url_in_text_picks_first_mr_link(self) -> None:
        text = f"FYI see {_MR_URL} and also an unrelated https://example.com link"
        assert gitlab_client.find_mr_url_in_text(text) == _MR_URL

    def test_find_mr_url_in_text_returns_none_when_absent(self) -> None:
        assert gitlab_client.find_mr_url_in_text("no links here") is None


class TestGitLabClientCalls:
    def test_get_merge_request_returns_json(self) -> None:
        with _client_with(_handler()) as client:
            mr = gitlab_client.get_merge_request(_PROJECT, "9999", client=client)
        assert mr["title"].startswith("fix(core)")
        assert mr["target_branch"] == "master"

    def test_get_mr_discussions_returns_list(self) -> None:
        with _client_with(_handler()) as client:
            discs = gitlab_client.get_mr_discussions(_PROJECT, "9999", client=client)
        assert discs[0]["notes"][0]["author"]["username"] == "ExampleCodeReviewBot"

    def test_get_mr_discussions_walks_every_page(self) -> None:
        with _client_with(_handler(discussions=_many_discussions(45))) as client:
            discs = gitlab_client.get_mr_discussions(_PROJECT, "9999", client=client)
        assert [d["id"] for d in discs] == [f"disc{i}" for i in range(45)]

    def test_get_mr_discussions_refuses_a_list_still_paging_at_the_cap(self) -> None:
        requests: list[httpx.Request] = []

        def never_ending(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json=[{"id": "x"}], headers={"X-Next-Page": "99"})

        with _client_with(never_ending) as client, pytest.raises(gitlab_client.PageCapExceededError):
            gitlab_client.get_mr_discussions(_PROJECT, "9999", client=client)
        assert len(requests) == gitlab_client._MAX_PAGES

    def test_get_mr_approvals_returns_json(self) -> None:
        with _client_with(_handler()) as client:
            appr = gitlab_client.get_mr_approvals(_PROJECT, "9999", client=client)
        # The real /approvals payload has no top-level "approved" — assert
        # on the keys GitLab actually returns.
        assert appr["approvals_left"] == 0
        assert appr["approved_by"]

    def test_read_slack_thread_returns_messages(self) -> None:
        with _client_with(_handler()) as client:
            msgs = slack_client.read_slack_thread("review-team", "ts123", client=client)
        assert any(_MR_URL in m["text"] for m in msgs)

    def test_get_request_raises_on_http_error(self) -> None:
        def boom(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"message": "server error"})

        with _client_with(boom) as client, pytest.raises(httpx.HTTPStatusError):
            gitlab_client.get_merge_request(_PROJECT, "9999", client=client)

    def test_read_slack_thread_raises_on_not_ok_payload(self) -> None:
        def not_ok(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": False, "error": "channel_not_found"})

        with (
            _client_with(not_ok) as client,
            pytest.raises(RuntimeError, match="channel_not_found"),
        ):
            slack_client.read_slack_thread("nope", "ts1", client=client)


class TestGitLabClientTokenSeams:
    """The token seams read the same ``pass`` leaves the overlay config uses.

    ``pass`` is the unstoppable external, so ``pass_store.pass_or_default``
    (the leaf the seams call with the ``overlay_settings`` pass keys) is the
    mocked boundary — the leaf reads secrets directly, never reaching up to
    ``DefaultOverlay``.
    """

    def test_gitlab_token_reads_through_pass_store(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gitlab_client, "_gitlab_token", _UNSTUBBED_GITLAB_TOKEN)
        monkeypatch.setattr(gitlab_client, "read_factory_secret", lambda credential: f"secret-for-{credential}")
        assert gitlab_client._gitlab_token() == "secret-for-gitlab_token"

    def test_slack_token_is_the_served_admins_own(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(slack_client, "_slack_token", _UNSTUBBED_SLACK_TOKEN)
        monkeypatch.setattr(slack_client, "owner_slack_id", lambda: "U0ADA")
        monkeypatch.setattr(slack_client, "owner_slack_user_token", lambda slack_id: f"token-of-{slack_id}")
        assert slack_client._slack_token() == "token-of-U0ADA"


# ---------------------------------------------------------------------------
# LiveMergeDataProvider.get_context
# ---------------------------------------------------------------------------


class TestLiveMergeDataProviderHappyPath:
    def test_returns_populated_merge_context(self) -> None:
        provider = LiveMergeDataProvider()
        with _client_with(_handler()) as client:
            ctx = provider.get_context("#review-team", "ts123", client=client)
        assert isinstance(ctx, MergeContext)
        assert ctx.mr_title == "fix(core): Fix login redirect (t3-teatree#103)"
        assert ctx.mr_description.startswith("fix(core)")
        assert ctx.target_branch == "master"
        assert ctx.repo_name == "example-product"
        assert ctx.mr_url == _MR_URL
        assert ctx.mr_iid == "9999"
        assert ctx.channel_name == "review-team"
        assert ctx.ticket_review_state == "approved"
        assert ctx.has_blockers is False

    def test_the_merge_rules_facts_come_from_the_payloads_already_read(self) -> None:
        handler = _handler(mr=_mr_payload(sha="b" * 40, labels=["ready", "backend"]))
        with _client_with(handler) as client:
            ctx = LiveMergeDataProvider().get_context("#review-team", "ts123", client=client)

        assert (ctx.head_sha, ctx.labels, ctx.approver_count) == ("b" * 40, ("ready", "backend"), 1)

    def test_channel_name_strips_leading_hash(self) -> None:
        provider = LiveMergeDataProvider()
        with _client_with(_handler()) as client:
            ctx = provider.get_context("review-team", "ts123", client=client)
        assert ctx.channel_name == "review-team"

    def test_null_web_url_and_iid_fall_back_not_string_none(self) -> None:
        """A forge returning ``web_url``/``iid`` as JSON ``null`` must use the fallback.

        ``dict.get(key, default)`` only returns ``default`` when the key is
        ABSENT — a present-but-``null`` value returns ``None``, so
        ``str(None)`` yields the literal ``"None"`` instead of the resolved
        URL / parsed iid.
        """
        provider = LiveMergeDataProvider()
        handler = _handler(mr=_mr_payload(web_url=None, iid=None))
        with _client_with(handler) as client:
            ctx = provider.get_context("#review-team", "ts123", client=client)
        assert ctx.mr_url == _MR_URL
        assert ctx.mr_url != "None"
        assert ctx.mr_iid == "9999"
        assert ctx.mr_iid != "None"


class TestLiveMergeDataProviderMapping:
    def test_unapproved_mr_maps_to_pending_review_state(self) -> None:
        provider = LiveMergeDataProvider()
        handler = _handler(approvals=_approvals_payload(approved=False))
        with _client_with(handler) as client:
            ctx = provider.get_context("#review-team", "ts123", client=client)
        assert ctx.ticket_review_state == "pending"

    def test_real_gitlab_approvals_shape_maps_approved(self) -> None:
        """The real GitLab ``/approvals`` payload has NO top-level ``approved``.

        ``GET /merge_requests/:iid/approvals`` returns ``approvals_required``
        (int), ``approvals_left`` (int) and ``approved_by`` (list) — there is
        no reliable top-level ``approved`` boolean. The mapping read
        ``approvals.get("approved", False)``, so against a real payload
        ``review_state`` is ALWAYS ``"pending"`` and guard #5 blocks every
        auto-merge in production. Approval must be derived from
        ``approvals_left == 0``.
        """
        real_approved = {
            "approvals_required": 1,
            "approvals_left": 0,
            "approved_by": [{"user": {"username": "casey"}}],
            # NOTE: no top-level "approved" key — this is the real shape.
        }
        provider = LiveMergeDataProvider()
        handler = _handler(approvals=real_approved)
        with _client_with(handler) as client:
            ctx = provider.get_context("#review-team", "ts123", client=client)
        assert ctx.ticket_review_state == "approved", (
            "an actually-approved MR (approvals_left == 0, non-empty "
            f"approved_by) must map to 'approved', got {ctx.ticket_review_state!r}"
        )

    def test_real_gitlab_approvals_shape_maps_pending_when_left(self) -> None:
        """A not-yet-approved real ``/approvals`` payload maps to ``pending``.

        Companion to ``test_real_gitlab_approvals_shape_maps_approved`` —
        proves the S2 fix still blocks an MR that has approvals outstanding.
        """
        real_pending = {
            "approvals_required": 1,
            "approvals_left": 1,
            "approved_by": [],
        }
        provider = LiveMergeDataProvider()
        handler = _handler(approvals=real_pending)
        with _client_with(handler) as client:
            ctx = provider.get_context("#review-team", "ts123", client=client)
        assert ctx.ticket_review_state == "pending"

    @pytest.mark.django_db
    def test_his_order_to_merge_it_stands_for_the_approval_nobody_gave_never_for_one_gitlab_still_requires(
        self,
    ) -> None:
        OwnerGrant.objects.record(
            quote="approve and merge it",
            source="slack:D1:1.000100",
            recorded_by="slack-listener:U0OWNER",
            scope=GrantScope(gates=(PRODUCT_APPROVAL_GATE,), subject=_MR_URL),
            witness=GrantWitness(quote_found=True),
        )
        states = []
        for left in (0, 1):
            payload = {"approvals_required": left, "approvals_left": left, "approved_by": []}
            with _client_with(_handler(approvals=payload)) as client:
                states.append(
                    LiveMergeDataProvider().get_context("#review-team", "ts123", client=client).ticket_review_state
                )

        assert states == ["approved", "pending"]

    @pytest.mark.django_db
    def test_his_order_never_stands_for_the_approval_of_a_renovate_merge_request(self) -> None:
        ConfigSetting.objects.set_value("renovate_author_logins", ["group_1_bot_abc"])
        OwnerGrant.objects.record(
            quote="approve and merge it",
            source="slack:D1:1.000100",
            recorded_by="slack-listener:U0OWNER",
            scope=GrantScope(gates=(PRODUCT_APPROVAL_GATE,), subject=_MR_URL),
            witness=GrantWitness(quote_found=True),
        )
        renovate = _mr_payload(
            source_branch="renovate/base-images",
            author={"username": "group_1_bot_abc", "type": "Bot"},
        )
        nobody_approved = {"approvals_required": 0, "approvals_left": 0, "approved_by": []}

        with _client_with(_handler(mr=renovate, approvals=nobody_approved)) as client:
            context = LiveMergeDataProvider().get_context("#review-team", "ts123", client=client)

        assert context.ticket_review_state == "pending"

    def test_unresolved_blocking_discussions_set_has_blockers(self) -> None:
        provider = LiveMergeDataProvider()
        handler = _handler(mr=_mr_payload(blocking_discussions_resolved=False))
        with _client_with(handler) as client:
            ctx = provider.get_context("#review-team", "ts123", client=client)
        assert ctx.has_blockers is True

    def test_merge_conflicts_set_has_blockers(self) -> None:
        provider = LiveMergeDataProvider()
        handler = _handler(mr=_mr_payload(has_conflicts=True))
        with _client_with(handler) as client:
            ctx = provider.get_context("#review-team", "ts123", client=client)
        assert ctx.has_blockers is True


class TestLiveMergeDataProviderErrors:
    def test_raises_when_thread_has_no_mr_url(self) -> None:
        provider = LiveMergeDataProvider()
        handler = _handler(thread_text="no merge request link in this thread")
        with _client_with(handler) as client, pytest.raises(ValueError, match="no GitLab MR URL"):
            provider.get_context("#review-team", "ts123", client=client)

    def test_default_client_is_constructed_when_not_injected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When no client is injected the provider builds its own httpx.Client.

        Each Slack helper builds and closes its own short-lived client in production
        — through ``_http.client_or_default`` — so the patched factory must
        return a fresh mock-backed client per call (never a shared, already-
        closed one). Patching ``httpx.Client`` reaches that construction site
        because ``gitlab_client.httpx`` is the global httpx module. The GitLab
        reads ride the process-wide pooled client, so its request function
        answers from the same handler.
        """
        handler = _handler()
        unpatched_client = httpx.Client

        def fresh_mock_client(*_a, **_k) -> httpx.Client:
            return unpatched_client(
                transport=httpx.MockTransport(handler),
                follow_redirects=True,
                timeout=5.0,
            )

        monkeypatch.setattr(gitlab_client.httpx, "Client", fresh_mock_client)
        monkeypatch.setattr(gitlab_client.pooled_http, "request", fresh_mock_client().request)
        provider = LiveMergeDataProvider()
        ctx = provider.get_context("#review-team", "ts123")
        assert ctx.mr_iid == "9999"


# ---------------------------------------------------------------------------
# Regression: live webhook persists a Slack channel ID, not a name
#
# slack_webhook.py persists ``channel_ref = event["channel"]`` (a Slack
# channel ID like ``C0123ABCD``); event_router passes it through verbatim
# as ``target_ref``. The partner-channel guard compares ``channel_name``
# against ``PARTNER_CHANNELS`` (a list of NAMES). Before the fix the
# provider stored the raw ID as ``channel_name`` (ID != name → guard never
# fires in production). The provider must resolve a channel ID to its name
# (Slack ``conversations.info``) so the partner guard fires on the live path.
# ---------------------------------------------------------------------------

_PARTNER_CHANNEL_ID = "C0PARTNER1"
_PARTNER_CHANNEL_NAME = "partner_api"


def _handler_with_channel_info(
    *,
    channel_id: str,
    channel_name: str,
) -> Callable[[httpx.Request], httpx.Response]:
    """Like ``_handler`` but also answers Slack ``conversations.info``."""
    base = _handler()

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "slack.com/api/conversations.info" in url:
            assert f"channel={channel_id}" in url
            return httpx.Response(
                200,
                json={"ok": True, "channel": {"id": channel_id, "name": channel_name}},
            )
        return base(request)

    return handle


class TestChannelIdResolution:
    """The provider must resolve a Slack channel ID to its name."""

    def test_partner_channel_id_resolves_to_partner_name(self) -> None:
        provider = LiveMergeDataProvider()
        handler = _handler_with_channel_info(
            channel_id=_PARTNER_CHANNEL_ID,
            channel_name=_PARTNER_CHANNEL_NAME,
        )
        with _client_with(handler) as client:
            ctx = provider.get_context(_PARTNER_CHANNEL_ID, "ts123", client=client)
        # The raw Slack ID must NOT survive as channel_name — it must be
        # resolved to the human channel name the partner guard compares.
        assert ctx.channel_name == _PARTNER_CHANNEL_NAME

    def test_partner_channel_id_blocks_auto_merge_via_full_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """End-to-end: a partner-channel ID must block auto-merge.

        Reproduces the live webhook path — the persisted value is a Slack
        channel ID, exactly what ``slack_webhook.py`` stores. The partner
        guard must still fire and escalate.
        """
        declare_setting(monkeypatch, "PARTNER_CHANNELS", [_PARTNER_CHANNEL_NAME])
        overlay = DefaultOverlay()
        handler = _handler_with_channel_info(
            channel_id=_PARTNER_CHANNEL_ID,
            channel_name=_PARTNER_CHANNEL_NAME,
        )

        class _IdResolvingProvider(LiveMergeDataProvider):
            def get_context(self, target_ref: str, thread_ref: str) -> MergeContext:
                with _client_with(handler) as client:
                    return super().get_context(target_ref, thread_ref, client=client)

        overlay._merge_data_provider = _IdResolvingProvider()
        guard = overlay.can_auto_merge(target_ref=_PARTNER_CHANNEL_ID, thread_ref="ts123")
        assert guard.allowed is False
        assert guard.escalate is True
        assert "partner" in guard.reason.lower()

    def test_plain_channel_name_is_not_treated_as_id(self) -> None:
        """A bare ``#name`` ref must not trigger a needless info lookup."""
        provider = LiveMergeDataProvider()
        with _client_with(_handler()) as client:
            ctx = provider.get_context("#review-team", "ts123", client=client)
        assert ctx.channel_name == "review-team"


def _handler_with_nameless_channel_info(
    *,
    channel_id: str,
) -> Callable[[httpx.Request], httpx.Response]:
    """Like ``_handler`` but answers ``conversations.info`` with NO ``name`` key.

    This is the fail-open trigger: an ``ok:true`` Slack payload missing the
    channel ``name`` (e.g. a partial/degraded response, or a channel the token
    cannot fully resolve). ``get_channel_name`` returns ``""`` here.
    """
    base = _handler()

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "slack.com/api/conversations.info" in url:
            assert f"channel={channel_id}" in url
            # ok:true but the ``channel`` object carries no ``name`` key.
            return httpx.Response(200, json={"ok": True, "channel": {"id": channel_id}})
        return base(request)

    return handle


class TestUnconfirmedChannelFailsClosed:
    """A channel whose name cannot be confirmed must NOT auto-merge (fail closed).

    Slack ``conversations.info`` can return ``ok:true`` with no ``name`` key,
    so ``get_channel_name`` resolves to ``""``. An empty channel name slips
    past the partner-channel guard (it is in no ``PARTNER_CHANNELS`` list), so
    an unconfirmed external channel would auto-merge — the opposite of fail
    safe. The guardrail must treat the unconfirmable channel as not-safe.
    """

    _UNKNOWN_CHANNEL_ID = "C0UNKNOWN9"

    def test_nameless_info_payload_resolves_to_empty_name(self) -> None:
        """``get_channel_name`` still returns ``""`` for a name-less payload.

        The accessor's contract is unchanged — the fix lives in the consumer,
        which must not treat this ``""`` as a confirmed safe channel.
        """
        handler = _handler_with_nameless_channel_info(channel_id=self._UNKNOWN_CHANNEL_ID)
        with _client_with(handler) as client:
            name = slack_client.get_channel_name(self._UNKNOWN_CHANNEL_ID, client=client)
        assert name == ""

    def test_unconfirmed_channel_blocks_auto_merge_via_full_path(self) -> None:
        """End-to-end: an unconfirmable channel ID must block + escalate.

        Exercises the real guardrail logic (``can_auto_merge`` →
        ``judge_merge``) on the live resolution path, mocking only the
        Slack/GitLab network. The Slack ``conversations.info`` reply is
        ``ok:true`` but name-less, so the channel cannot be confirmed safe.
        """
        overlay = DefaultOverlay()
        handler = _handler_with_nameless_channel_info(channel_id=self._UNKNOWN_CHANNEL_ID)

        class _IdResolvingProvider(LiveMergeDataProvider):
            def get_context(self, target_ref: str, thread_ref: str) -> MergeContext:
                with _client_with(handler) as client:
                    return super().get_context(target_ref, thread_ref, client=client)

        overlay._merge_data_provider = _IdResolvingProvider()
        guard = overlay.can_auto_merge(target_ref=self._UNKNOWN_CHANNEL_ID, thread_ref="ts123")
        assert guard.allowed is False, (
            f"an unconfirmable channel must not auto-merge — guard wrongly allowed: {guard!r}"
        )
        assert guard.escalate is True
        assert "channel" in guard.reason.lower()


# ---------------------------------------------------------------------------
# Regression: poll-path call shape — thread_ref is an MR URL, not a Slack ts
#
# The core GitLab approval poll scanner calls can_auto_merge with
# target_ref=<branch> and thread_ref=<MR web_url>, so the provider must
# resolve the MR directly from the URL without attempting a Slack-thread
# read (which would 404/raise on a branch name). The URL path leaves the
# channel unconfirmed, so the downstream channel guard fails closed.
# ---------------------------------------------------------------------------


def _handler_no_slack(
    *,
    mr: dict | None = None,
    discussions: list[dict] | None = None,
    approvals: dict | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Like ``_handler`` but any Slack ``conversations.replies`` hit fails.

    Proves the poll path never reads a Slack thread when ``thread_ref`` is an
    MR URL.
    """
    gitlab = _handler(mr=mr, discussions=discussions, approvals=approvals)

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "slack.com/api/conversations.replies" in url:
            return httpx.Response(404, json={"ok": False, "error": "slack_read_must_not_happen"})
        return gitlab(request)

    return handle


class TestPollPathMrUrlThreadRef:
    """``thread_ref`` is a GitLab MR URL (the poll scanner call shape)."""

    def test_mr_url_thread_ref_resolves_without_slack_read(self) -> None:
        provider = LiveMergeDataProvider()
        with _client_with(_handler_no_slack()) as client:
            ctx = provider.get_context("master", _MR_URL, client=client)
        assert isinstance(ctx, MergeContext)
        assert ctx.mr_iid == "9999"
        assert ctx.target_branch == "master"
        assert ctx.mr_url == _MR_URL

    def test_mr_url_thread_ref_leaves_channel_unconfirmed(self) -> None:
        provider = LiveMergeDataProvider()
        with _client_with(_handler_no_slack()) as client:
            ctx = provider.get_context("master", _MR_URL, client=client)
        assert ctx.channel_name == ""

    def test_mr_url_thread_ref_blocks_and_escalates_via_full_path(self) -> None:
        overlay = DefaultOverlay()
        handler = _handler_no_slack()

        class _PollPathProvider(LiveMergeDataProvider):
            def get_context(self, target_ref: str, thread_ref: str) -> MergeContext:
                with _client_with(handler) as client:
                    return super().get_context(target_ref, thread_ref, client=client)

        overlay._merge_data_provider = _PollPathProvider()
        guard = overlay.can_auto_merge(target_ref="master", thread_ref=_MR_URL)
        assert guard.allowed is False
        assert guard.escalate is True
        assert "channel" in guard.reason.lower()


# ---------------------------------------------------------------------------
# Regression: non-canonical MR description must block, not raise
#
# ``MRParser.parse`` raises ``ValueError`` when the MR description does not
# follow the ``type(scope): description (ticket)`` convention. Human-authored
# MRs with free-form or empty descriptions are common; ``can_auto_merge``
# must fail closed (blocking ``MergeGuard``) rather than propagating the
# exception to the caller.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Regression: malformed ``approvals_left`` must fail closed, not raise
#
# GitLab returns ``approvals_left`` as an int. If the payload is malformed
# (``None``, a string, or any non-int), ``int()`` raises ``TypeError`` /
# ``ValueError`` which escapes ``can_auto_merge`` as an uncaught exception.
# The guard must treat any non-int ``approvals_left`` as not-approved
# (fail-closed) — it can only make the guard stricter, never looser.
# ---------------------------------------------------------------------------


class TestApprovalsLeftIntGuard:
    """Malformed ``approvals_left`` payloads must fail closed, not raise."""

    def test_none_approvals_left_returns_false(self) -> None:
        """``approvals_left: null`` (None) must not raise — treat as not-approved.

        GitLab sends an int; a ``null`` is malformed. ``int(None)`` raises
        ``TypeError``; the guard must catch it and return ``False`` so the
        merge is blocked rather than crashing the evaluation.
        """
        approvals = {
            "approvals_left": None,
            "approved_by": [{"user": {"username": "reviewer"}}],
        }
        assert _is_mr_approved(approvals) is False

    def test_string_approvals_left_returns_false(self) -> None:
        """``approvals_left`` as a string is malformed — treat as not-approved.

        GitLab always sends an int. A string (even ``"0"``) indicates an
        unexpected payload shape; the guard returns ``False`` to stay
        fail-closed rather than silently casting a string to zero and
        unblocking a merge.
        """
        approvals = {
            "approvals_left": "0",
            "approved_by": [{"user": {"username": "reviewer"}}],
        }
        assert _is_mr_approved(approvals) is False

    def test_zero_int_approvals_left_with_approver_returns_true(self) -> None:
        """Sanity: the normal approved payload still returns ``True``."""
        approvals = {
            "approvals_left": 0,
            "approved_by": [{"user": {"username": "reviewer"}}],
        }
        assert _is_mr_approved(approvals) is True

    def test_nonzero_int_approvals_left_returns_false(self) -> None:
        """Sanity: approvals still outstanding returns ``False``."""
        approvals = {
            "approvals_left": 2,
            "approved_by": [],
        }
        assert _is_mr_approved(approvals) is False


# ---------------------------------------------------------------------------
# Regression: transient provider failures must block + escalate, not propagate
#
# A transient Slack/GitLab RuntimeError, a GitLab HTTP error, or the "no MR URL" ValueError propagated
# out; the core scanner then consumed the approval event with no merge and no
# user signal. These map to a blocking, escalating guard so the block surfaces.
# ---------------------------------------------------------------------------


class TestTransientProviderFailureFailsClosed:
    """Non-parse provider failures map to block + escalate, never propagate."""

    def test_slack_runtime_error_maps_to_block_and_escalate(self) -> None:
        overlay = DefaultOverlay()

        def slack_not_ok(request: httpx.Request) -> httpx.Response:
            if "slack.com/api/conversations.replies" in str(request.url):
                return httpx.Response(200, json={"ok": False, "error": "channel_not_found"})
            return httpx.Response(404, json={"message": "unexpected"})

        class _SlackFailingProvider(LiveMergeDataProvider):
            def get_context(self, target_ref: str, thread_ref: str) -> MergeContext:
                with _client_with(slack_not_ok) as client:
                    return super().get_context(target_ref, thread_ref, client=client)

        overlay._merge_data_provider = _SlackFailingProvider()
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts123")
        assert guard.allowed is False
        assert guard.escalate is True
        assert "could not resolve merge context" in guard.reason.lower()

    def test_gitlab_http_error_maps_to_block_and_escalate(self) -> None:
        overlay = DefaultOverlay()

        def gitlab_500(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "slack.com/api/conversations.replies" in url:
                return httpx.Response(200, json=_slack_replies_payload(f"Please review {_MR_URL}"))
            if url.endswith("/merge_requests/9999"):
                return httpx.Response(500, json={"message": "server error"})
            return httpx.Response(404, json={"message": "unexpected"})

        class _GitLabFailingProvider(LiveMergeDataProvider):
            def get_context(self, target_ref: str, thread_ref: str) -> MergeContext:
                with _client_with(gitlab_500) as client:
                    return super().get_context(target_ref, thread_ref, client=client)

        overlay._merge_data_provider = _GitLabFailingProvider()
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts123")
        assert guard.allowed is False
        assert guard.escalate is True
        assert "could not resolve merge context" in guard.reason.lower()

    def test_no_mr_url_value_error_maps_to_block_and_escalate(self) -> None:
        overlay = DefaultOverlay()
        handler = _handler(thread_text="no merge request link in this thread")

        class _NoUrlProvider(LiveMergeDataProvider):
            def get_context(self, target_ref: str, thread_ref: str) -> MergeContext:
                with _client_with(handler) as client:
                    return super().get_context(target_ref, thread_ref, client=client)

        overlay._merge_data_provider = _NoUrlProvider()
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts123")
        assert guard.allowed is False
        assert guard.escalate is True
        assert "could not resolve merge context" in guard.reason.lower()


# ---------------------------------------------------------------------------
# A canonical ``feat`` that carries ``[none]`` auto-merges like any other approved clean MR.
# ---------------------------------------------------------------------------


def _feat_mr(flag_token: str) -> dict:
    """An approved canonical ``feat`` MR payload carrying ``flag_token``.

    ``flag_token`` is the bracketed token as it appears on the first line,
    e.g. ``"[none]"`` or ``"[FEATURE_FLAG_FOO]"``.
    """
    first_line = f"feat(core): New thing {flag_token} (t3-teatree#190)"
    return _mr_payload(
        title=first_line,
        description=f"{first_line}\n\nRelates-to t3-teatree#190",
    )


class TestNoneFeatureFlagAcceptedAsValid:
    """A ``[none]`` feat is an ordinary approved MR and auto-merges."""

    def test_none_flag_feat_auto_merges_via_full_path(self) -> None:
        """An approved clean ``[none]`` feat auto-merges end to end."""
        overlay = DefaultOverlay()
        handler = _handler(mr=_feat_mr("[none]"))

        class _NoneFlagProvider(LiveMergeDataProvider):
            def get_context(self, target_ref: str, thread_ref: str) -> MergeContext:
                with _client_with(handler) as client:
                    return super().get_context(target_ref, thread_ref, client=client)

        overlay._merge_data_provider = _NoneFlagProvider()
        guard = overlay.can_auto_merge(target_ref="#review-team", thread_ref="ts123")
        assert guard.allowed is True, (
            f"a canonical [none] feat carries no real flag and must auto-merge — blocked: {guard!r}"
        )
