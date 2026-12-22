from pkgutil import resolve_name
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from teatree.backends.gitlab.api import GitLabAPI
    from teatree.cli.review.authorize import LiveAuthorization


def authorize_live_comment(api: "GitLabAPI", repo: str, mr: int) -> tuple["LiveAuthorization", bool]:
    authorization = resolve_name("teatree.cli.review.authorize.LiveAuthorization")
    resolve_live_authorization = resolve_name("teatree.cli.review.authorize.resolve_live_authorization")
    owner_authored_mr = resolve_name("teatree.cli.review.own_mr.owner_authored_mr")

    if owner_authored_mr(api, repo, mr):
        return authorization(refusal="", token_required=False), True
    return resolve_live_authorization(scope=f"{repo}!{mr}", action="post_comment"), False
