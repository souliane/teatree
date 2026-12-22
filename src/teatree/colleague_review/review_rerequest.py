import datetime as dt
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import ClassVar

from teatree.colleague_review.review_nag_mention import review_group_mention
from teatree.colleague_review.review_ping import (
    MentionlessPingError,
    SlackPeople,
    mentioned_ids,
    require_mention,
    slack_people,
)
from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
from teatree.core.colleague_actions import REVIEW_REQUEST_RESUME_POST
from teatree.core.forge_host_factory import host_serving
from teatree.core.models import ReviewRequestPost
from teatree.core.models.ticket_start_record import StartHold
from teatree.core.on_behalf_egress import OnBehalfPostBlockedError, OnBehalfSlackEgress
from teatree.core.review.mr_ci_state import ci_state
from teatree.core.review.mr_triage import CiState
from teatree.core.review.review_candidate import is_self_authored
from teatree.core.review.review_channel import (
    HELD_SIGNAL,
    Kind,
    ReviewChannelMessage,
    ReviewChannelRefusedError,
    ReviewExclusionUnreadableError,
    engaged_slack_ids,
    mentions_for,
    send,
)
from teatree.core.review.review_pause import PauseState, read_pause_state
from teatree.core.review.review_request_text import ANOTHER_LOOK, render_review_request, request_prefix
from teatree.core.review.review_route import mr_url_is_reviewed_by_factory
from teatree.forge_client.gitlab_merge_request import (
    GitLabMergeRequest,
    approved_by,
    reviewer_note_times,
    unanswered_threads,
)
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.review_ask_gate import AskAgain, ask_review_again
from teatree.loop.scanners.review_request_resume import RESUME_POST_ACTION
from teatree.on_behalf_gate import OnBehalfContext
from teatree.source_activity.actors import ForgeActors
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

REPLY = "Comments addressed in {short_sha}."
# The words a hand-written ask uses; our own re-request says ANOTHER_LOOK.
_ASKS_FOR_REVIEW = re.compile(r"\b(?:review|look|ptal|check(?:\s+\S+)?\s+again)\b", re.IGNORECASE)


@dataclass(slots=True)
class ReviewReRequestScanner:
    messaging: MessagingBackend
    hosts: tuple[CodeHostBackend, ...]
    identities: tuple[str, ...]
    overlay_name: str
    colleague_action: ClassVar[str] = REVIEW_REQUEST_RESUME_POST
    name: str = field(default="factory_review_rerequest", init=False)

    def scan(self) -> list[ScanSignal]:
        posts = ReviewRequestPost.objects.filter(done_at__isnull=True, overlay=self.overlay_name).exclude(
            slack_thread_ts=""
        )
        signals: list[ScanSignal] = []
        for post in posts.order_by("created_at"):
            if mr_url_is_reviewed_by_factory(post.mr_url, overlay_name=self.overlay_name) or StartHold.covers(
                post.mr_url
            ):
                continue
            try:
                signal = self._consider(post)
            except Exception:
                logger.exception("review re-request: cannot judge %s, so nothing is posted for it", post.mr_url)
                continue
            if signal is not None:
                signals.append(signal)
        return signals

    def _consider(self, post: ReviewRequestPost) -> ScanSignal | None:
        host = host_serving(post.mr_url, self.hosts)
        if host is None or is_self_authored(post.mr_url, host, self.identities) is not True:
            return None
        merge_request = GitLabMergeRequest.for_url(post.mr_url)
        ours = ForgeActors.for_url(post.mr_url, owners=self.identities).selves
        addressed = self._addressed_head(post, merge_request, ours)
        if addressed is None or (asked := self._asked_again(post, addressed[0])) is None:
            return None
        head, heads_since_review = addressed
        short_sha = head[:8]
        our_thread = self._our_thread(post)
        if our_thread is None:
            return None
        thread, people = our_thread
        try:
            engaged = engaged_slack_ids(
                messaging=self.messaging,
                host=host,
                post=post,
            )
        except ReviewExclusionUnreadableError:
            engaged = frozenset()
        group = review_group_mention(self.overlay_name, self.messaging, post.slack_channel_id)
        mention = mentions_for(engaged, group)
        mentions = {*mention.split(), *request_prefix(self.overlay_name).split(), group}
        if _already_said(thread, short_sha, mentions, people):
            return None
        asked_ts = _asked_since(thread, heads_since_review, mentions, people)
        if asked_ts:
            logger.info(
                "review re-request: %s was already asked again at %s, so nothing is posted", post.mr_url, asked_ts
            )
            return ScanSignal(
                kind="factory_followup.rerequest_already_asked",
                summary=f"{post.mr_url}: someone already asked for another look after {short_sha} (reply {asked_ts})",
                payload={"mr_url": post.mr_url, "post_id": post.pk, "head": short_sha, "reply_ts": asked_ts},
            )
        return self._reply(post, short_sha, mention, engaged, asked)

    def _asked_again(self, post: ReviewRequestPost, head: str) -> AskAgain | None:
        """The gate's answer at the head the merge request shows, ``None`` when it waits or judged another head."""
        asked = ask_review_again(post.mr_url, overlay_name=self.overlay_name)
        if asked.refusal is not None:
            logger.info("review re-request: %s waits for the factory's own review: %s", post.mr_url, asked.refusal[1])
            return None
        if asked.head != head:
            logger.info("review re-request: %s moved between its reads, so the next pass judges it again", post.mr_url)
            return None
        return asked

    def _our_thread(self, post: ReviewRequestPost) -> tuple[list[RawAPIDict], SlackPeople] | None:
        thread = self.messaging.fetch_thread_replies(channel=post.slack_channel_id, thread_ts=post.slack_thread_ts)
        people = slack_people(self.messaging)
        if people is None:
            logger.info("review re-request: the owner's Slack id is unknown, so nothing is posted for %s", post.mr_url)
            return None
        if not thread or not people.is_ours(thread[0]):
            logger.info("review re-request: %s sits in a thread we did not start, so nothing is posted", post.mr_url)
            return None
        return thread, people

    def _addressed_head(
        self, post: ReviewRequestPost, merge_request: GitLabMergeRequest, ours: frozenset[str]
    ) -> tuple[str, set[str]] | None:
        detail = merge_request.detail()
        if not (head := GitLabMergeRequest.open_head(detail)):
            return None
        if ci_state(detail) is not CiState.GREEN or approved_by(merge_request.approvals()):
            return None
        if read_pause_state(post, self.messaging) is not PauseState.NOT_PAUSED:
            return None
        discussions = merge_request.discussions()
        noted = reviewer_note_times(discussions, ours=ours)
        if unanswered_threads(discussions, ours=ours) or not noted:
            return None
        last_note = max(noted)
        if merge_request.head_pushed_at(head) <= last_note:
            return None
        return head, _short_heads_pushed_after(merge_request, last_note)

    def _reply(
        self, post: ReviewRequestPost, short_sha: str, mention: str, engaged: frozenset[str], asked: AskAgain
    ) -> ScanSignal:
        payload = {"mr_url": post.mr_url, "post_id": post.pk, "head": short_sha}
        text = render_review_request(
            mention, ANOTHER_LOOK, REPLY.format(short_sha=short_sha), overlay=self.overlay_name
        )
        try:
            require_mention(text)
        except MentionlessPingError as unmentioned:
            return ScanSignal(kind="factory_followup.rerequest_failed", summary=str(unmentioned), payload=payload)
        if moved := asked.still_at_head(post.mr_url, overlay_name=self.overlay_name):
            return ScanSignal(kind="factory_followup.rerequest_gated", summary=moved, payload=payload)
        try:
            response = send(
                ReviewChannelMessage(
                    kind=Kind.FOLLOW_UP,
                    channel=post.slack_channel_id,
                    text=text,
                    mr_urls=(post.mr_url,),
                    thread_ts=post.slack_thread_ts,
                    engaged=engaged,
                    overlay=self.overlay_name,
                ),
                messaging=self.messaging,
                publish=lambda: OnBehalfSlackEgress(self.messaging).post(
                    channel=post.slack_channel_id,
                    text=text,
                    target=post.mr_url,
                    action=RESUME_POST_ACTION,
                    thread_ts=post.slack_thread_ts,
                    destination=f"review-request thread for {post.mr_url}",
                    summary="comments addressed, ready for another look",
                    context=OnBehalfContext(overlay=self.overlay_name or None, own_mr=True, target=post.mr_url),
                ),
            )
        except OnBehalfPostBlockedError as blocked:
            held = isinstance(blocked, ReviewChannelRefusedError)
            return ScanSignal(
                kind=HELD_SIGNAL if held else "factory_followup.rerequest_gated", summary=str(blocked), payload=payload
            )
        if response.get("ok") is not True:
            error = str(response.get("error") or "empty response")
            return ScanSignal(kind="factory_followup.rerequest_failed", summary=error, payload=payload)
        return ScanSignal(
            kind="factory_followup.rerequested",
            summary=f"Asked for another look at {post.mr_url} after {short_sha}",
            payload=payload,
        )


def _already_said(thread: list[RawAPIDict], short_sha: str, mentions: set[str], people: SlackPeople) -> bool:
    return any(True for _ in _our_review_asks(thread, {short_sha}, mentions, people))


def _short_heads_pushed_after(merge_request: GitLabMergeRequest, moment: dt.datetime) -> set[str]:
    # Every head pushed since the last review note shares one re-ask, so a later main merge does not reopen it.
    return {
        str(version["head_commit_sha"])[:8]
        for version in merge_request.versions()
        if version.get("head_commit_sha")
        and version.get("created_at")
        and dt.datetime.fromisoformat(str(version["created_at"])) > moment
    }


def _asked_since(thread: list[RawAPIDict], short_heads: set[str], mentions: set[str], people: SlackPeople) -> str:
    """The ts of our own review request naming one of *short_heads* to one of *mentions*; else ``""``."""
    return next((str(reply.get("ts") or "") for reply in _our_review_asks(thread, short_heads, mentions, people)), "")


def _our_review_asks(
    thread: list[RawAPIDict], short_heads: set[str], mentions: set[str], people: SlackPeople
) -> Iterator[RawAPIDict]:
    wanted = mentioned_ids(" ".join(mentions))
    for reply in thread:
        text = str(reply.get("text") or "")
        if (
            people.is_ours(reply)
            and mentioned_ids(text) & wanted
            and _ASKS_FOR_REVIEW.search(text)
            and any(short_head in text for short_head in short_heads)
        ):
            yield reply
