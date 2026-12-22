"""The secrets page's save as a tool on the teatree MCP server: the asking person's own secret, written by name only."""

from asgiref.sync import sync_to_async
from django.views.decorators.debug import sensitive_variables
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from teatree.core.overlay import McpTool
from teatree.mcp.access import OWN_ACCOUNT_WRITE, current_caller
from teatree.mcp.call_audit import WriteOnlyText
from teatree.ops.models import UserSecret
from teatree.ops.models.user_secret import UserSecretError
from teatree.secret_store.factory_secrets import FactoryStoreError
from teatree.secret_store.secret_manager import mounted_container
from teatree.secret_store.user_secret_ids import USER_KINDS, UserSecretIdError
from teatree.secret_writer.client import SecretWriterError
from teatree.user_secrets.personal_access import operator_of

_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)
_SEAM = "UserSecret.objects.plug — the seam the dashboard secrets page and `t3 teatree factory_secrets plug` call"
_REFUSALS = (FactoryStoreError, UserSecretError, UserSecretIdError, SecretWriterError)

INSTRUCTIONS = (
    f"- secret_write(name, value, label): store YOUR OWN secret of kind `name` ({', '.join(USER_KINDS)}) in the "
    "factory's secret store, creating it or adding a new version, exactly as saving it on your dashboard secrets "
    "page does; `label` names one of several claude or anthropic accounts. It answers the secret's id, version and "
    "fingerprint, never the value. A factory secret's name is refused, naming the Secret Manager secret it is read "
    "from."
)


@sensitive_variables("value")
def _write(person: str, name: str, label: str, value: str) -> dict[str, str]:
    if name not in USER_KINDS:
        raise FactoryStoreError.write_refused(name, mounted_container(name))
    operator = operator_of(person)
    if operator is None:
        msg = f"{person or 'this caller'} is not an active registered person"
        raise UserSecretError(msg)
    row = UserSecret.objects.plug(operator, name, label, value, by=f"{person} over MCP")
    return {"secret": row.container_id, "version": row.version, "fingerprint": row.fingerprint, "state": row.state}


async def secret_write(name: str, value: WriteOnlyText, *, label: str = "") -> dict[str, str]:
    """Store *value* as your own secret of kind *name* in the factory's secret store; the value is never returned.

    The secret is the signed-in person's own, in the container the dashboard secrets page saves it to; a second call
    adds a new version. A factory secret's name is refused as `t3 teatree factory_secrets set` refuses it.
    """
    try:
        return await sync_to_async(_write, thread_sensitive=True)(current_caller().key, name, label, value)
    except _REFUSALS as exc:
        raise ToolError(str(exc)) from exc


TOOLS = (McpTool("secret_write", secret_write, _WRITE, seam=_SEAM, access=OWN_ACCOUNT_WRITE),)
