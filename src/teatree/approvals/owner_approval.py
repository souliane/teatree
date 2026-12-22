from typing import TYPE_CHECKING

from teatree.core.self_forge_identities import MergeRequestAuthor
from teatree.forge_client.gitlab_merge_request import username
from teatree.forge_writes.bot_authored_repos import Authorship, factory_repo_authorship, is_bot_authored
from teatree.source_activity.actors import ForgeActors
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest


def mr_authorship(merge_request: "GitLabMergeRequest") -> Authorship | None:
    author = username(merge_request.detail().get("author"))
    return factory_repo_authorship(merge_request.slug, author, ForgeActors.for_url(merge_request.url).factory)


def factory_policy_applies(merge_request: "GitLabMergeRequest") -> bool:
    return mr_authorship(merge_request) is Authorship.FACTORY_AUTHORED


def a_persons_factory_mr(url: str, author: str, *, authorship: MergeRequestAuthor | None = None) -> bool:
    """A colleague's merge request in a factory repository; the owner's own is ours to look after, like the bot's."""
    ref = pr_ref_from_url(url)
    if ref is None or not is_bot_authored(ref.slug, forge=ref.host_kind):
        return False
    return not (authorship if authorship is not None else MergeRequestAuthor.who_wrote(url, author)).ours
