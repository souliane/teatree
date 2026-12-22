"""A person's own Notion read: their own token reads the tables shared with their integration, no one else's."""

from typing import Any

from teatree.backends.notion.client import NotionClient
from teatree.backends.notion.errors import NotionError
from teatree.backends.notion.rows import RowQuery
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRoleError
from teatree.secret_store.secret_registry import NOTION_USER_TOKENS
from teatree.user_secrets.personal_access import operator_of, own_token, setup_link


class PersonalNotionRefusalError(Exception):
    """A read that could not be done, said whole: what was tried, with whose token, and what Notion answered."""


def _refusal(source: str, *, whose: str, credential: str, error: str, fix: str) -> PersonalNotionRefusalError:
    return PersonalNotionRefusalError(
        f"Could not read {source}. Tried: {whose}'s own Notion integration token ({credential}). "
        f"Notion answered: {error}. Fix: {fix}"
    )


def own_notion_token() -> str:
    """The Notion token the admin the instance acts for plugged for themselves; empty when there is none."""
    try:
        operator = Operator.objects.named_admin()
    except OperatorRoleError:
        return ""
    return own_token(operator, "notion", NOTION_USER_TOKENS)


def read_rows(
    person: str, source: str, *, data_source: bool = False, row_filter: dict[str, Any] | None = None, limit: int = 0
) -> dict[str, Any]:
    """The rows of *source* read with *person*'s own Notion token; a refusal names every step it took."""
    operator = operator_of(person)
    if operator is None:
        raise _refusal(
            source,
            whose=person or "nobody",
            credential="no personal token: the caller is not an active registered person",
            error="no_personal_credential",
            fix=f"ask an admin to register you, then plug your Notion token at {setup_link()}",
        )
    if not (token := own_token(operator, "notion", NOTION_USER_TOKENS)):
        raise _refusal(
            source,
            whose=operator.gitlab_handle,
            credential="none plugged",
            error="no_personal_credential",
            fix=f"plug your Notion integration token at {setup_link()}, share the table with it, then ask again",
        )
    try:
        return RowQuery(NotionClient(token=token)).run(
            source, data_source=data_source, db_filter=row_filter, limit=limit, plain=True
        )
    except NotionError as exc:
        raise _refusal(
            source,
            whose=operator.gitlab_handle,
            credential="plugged",
            error=str(exc),
            fix=f"share the table with your integration in Notion, then ask again ({source})",
        ) from exc
