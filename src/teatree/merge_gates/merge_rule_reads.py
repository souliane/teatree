"""The forge reads only some merge rules need, made when such a rule is declared and never otherwise."""

from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.modelkit.forge_diff import ForgeDiff
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, notes, unanswered_threads
from teatree.merge_gates.merge_e2e import e2e_at_merge
from teatree.merge_gates.merge_guard_data import MergeContext
from teatree.source_activity.actors import username
from teatree.types import RawAPIDict
from teatree.utils.url_slug import pr_ref_from_url


class ForgeMergeRuleReads:
    @staticmethod
    def unanswered_openers(mr_url: str, bots: frozenset[str]) -> frozenset[str]:
        """The *bots* that opened an open discussion whose last word is still theirs."""
        discussions = GitLabMergeRequest.for_url(mr_url).discussions()
        opened = {bot: [thread for thread in discussions if _writers(thread)[:1] == [bot]] for bot in bots}
        return frozenset(
            bot
            for bot, threads in opened.items()
            if unanswered_threads(threads, ours={writer for thread in threads for writer in _writers(thread)} - {bot})
        )

    @staticmethod
    def changed_paths(mr_url: str) -> list[str]:
        return ForgeDiff(GitLabMergeRequest.for_url(mr_url).changes).paths()

    @staticmethod
    def e2e_refusal(ctx: MergeContext) -> str:
        ref = pr_ref_from_url(ctx.mr_url)
        if ref is None:
            msg = f"{ctx.mr_url} names no merge request"
            raise ValueError(msg)
        ticket = resolve_gated_ticket(slug=ref.slug, pr_id=ref.pr_id)
        return e2e_at_merge(GitLabMergeRequest.for_url(ctx.mr_url), ctx.head_sha, ticket).refusal


def _writers(thread: RawAPIDict) -> list[str]:
    return [username(note.get("author")).casefold() for note in notes([thread]) if not note.get("system")]
