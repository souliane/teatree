from functools import partial

from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.sha_bind import read_at_bound_head
from teatree.core.modelkit.forge_diff import ForgeDiff
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError
from teatree.core.models.e2e_checkout_inputs import PublishedE2eDiff
from teatree.utils.url_slug import pr_ref_from_url


def published_e2e_diff(url: str) -> PublishedE2eDiff | None:
    if (ref := pr_ref_from_url(url)) is None:
        msg = f"no forge request can be read from {url}"
        raise EvidenceUnavailableError(msg)
    query = CodeHostQuery.for_ref(ref, url=url)
    state = query.pr_merge_state().state
    if state in {"CLOSED", "MERGED"}:
        return None
    if state not in {"OPEN", "OPENED"}:
        msg = f"the state of {url} could not be read"
        raise EvidenceUnavailableError(msg)

    def snapshot(head: str) -> PublishedE2eDiff:
        facts = query.backend.fetch_pr_ownership_facts(slug=ref.slug, pr_id=ref.pr_id)
        branch = facts.get("source_branch")
        if not isinstance(branch, str) or not branch:
            msg = f"the source branch of {url} could not be read"
            raise EvidenceUnavailableError(msg)
        diff = ForgeDiff(partial(query.backend.get_pr_diff, repo=ref.slug, pr_iid=ref.pr_id))
        return PublishedE2eDiff(head, branch, tuple(diff.paths()), tuple(diff.deleted()))

    head = query.live_head_sha()
    return read_at_bound_head(head, query.live_head_sha, partial(snapshot, head))
