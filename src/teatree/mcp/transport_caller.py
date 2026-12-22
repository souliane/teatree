"""The caller an HTTPS request was verified as, read off the request without loading the sign-in verifier."""

from teatree.mcp.access import Caller

CALLER_STATE = "teatree_mcp_caller"


def transport_caller(request: object) -> Caller | None:
    caller = getattr(getattr(request, "state", None), CALLER_STATE, None)
    return caller if isinstance(caller, Caller) else None
