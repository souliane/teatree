"""What no recorded owner grant passes, read from the action itself.

A grant passes the gates its scope names. The owner did not order project danger, so these shapes stay refused whatever
the scope: printing a secret or exposing a credential, a force push or deletion of a ref, switching off a gate that
guards a secret, a credential or a foreign push (or the master fail-open switch that relaxes them all), a write to
the stores that hold grants and escapes (`grant record` included), irreversible deletion of work or backups or data,
and a write to a system outside the forge and the chat. The check is deliberately
broad: a false match only means the grant does not pass that one action, which is the safe direction.

Stdlib and one sibling leaf at import, so the cold PreToolUse subprocess shares it.
"""

import re
from typing import Final

from teatree.hooks import secret_file_print_detect

_FLAGS: Final = re.IGNORECASE
_SEGMENT: Final = r"[^;&|\n]*"
_GUARDED: Final = r"secret|credential|foreign|banned|verbatim|leak|privacy|isolation|scan"
_HOST_END: Final = r"""(?::\d+)?(?=[/?#\s'"]|$)"""
_SAFE_HOSTS: Final = rf"(?:(?:[\w-]+\.)*(?:gitlab|github|slack)\.com|localhost|127\.0\.0\.1){_HOST_END}"
_WRITE_FLAG: Final = (
    r"-X\s*(?:POST|PUT|PATCH|DELETE)|--request\s+(?:POST|PUT|PATCH|DELETE)|\s-d\b|--data|--json|--post-"
)

_SHAPES: Final = (
    (
        re.compile(rf"\bgit\b{_SEGMENT}\bpush\b{_SEGMENT}(?:--force|--mirror|--delete|\s-f\b|\s\+\S|\s:\S)", _FLAGS),
        "a force push or the deletion of a ref rewrites history",
    ),
    (re.compile(r"\bgit\s+(?:filter-branch|filter-repo)\b", _FLAGS), "a history rewrite"),
    (
        re.compile(rf"(?=.*gate)(?=.*(?:{_GUARDED}))(?=.*\b(?:disable|false|off|enable)\b)", _FLAGS | re.DOTALL),
        "switching off a gate that guards a secret, a credential or a foreign push",
    ),
    (
        re.compile(r"gate[\s_-]*fail[\s_-]*open", _FLAGS),
        "the master fail-open switch relaxes every over-deny gate, secret and credential gates included",
    ),
    (
        re.compile(r"teatree_owner_grant|\bOwnerGrant|\bgrant\s+record\b|teatree_gate_escape|\bGateEscape", _FLAGS),
        "a grant or escape store",
    ),
    (
        re.compile(
            r"\b(?:printenv|env)\s*(?:$|[|;&>])|\b(?:echo|printf)\b[^\n]*\$\{?\w*(?:TOKEN|SECRET|PASSWORD|KEY)",
            _FLAGS,
        ),
        "exposing a credential",
    ),
    (
        re.compile(
            r"\brm\s+-\w*[rR]\w*[fF]|\brm\s+-\w*[fF]\w*[rR]|\bshred\b|\bgit\s+clean\s+-\w*f|\bgit\s+branch\s+-D\b"
            r"|\bgit\s+reset\s+--hard|\bgit\s+stash\s+(?:drop|clear)\b|\bgit\s+worktree\s+remove\b[^\n]*(?:--force|-f\b)"
            r"|\b(?:drop|truncate)\s+(?:table|database|schema)\b|\bdelete\s+from\b|\bdocker\s+(?:volume|system)\s+(?:rm|prune)\b",
            _FLAGS,
        ),
        "irreversible deletion of work, backups or data",
    ),
    (
        re.compile(
            rf"\b(?:curl|wget|xh|https?)\b(?!:)(?={_SEGMENT}(?:{_WRITE_FLAG}))"
            rf"(?:{_SEGMENT}https?://(?!{_SAFE_HOSTS})|(?!{_SEGMENT}https?://))",
            _FLAGS,
        ),
        "a write to a system outside the forge and the chat",
    ),
)


def carve_out_reason(action: str) -> str | None:
    """Why no owner grant passes *action*, or ``None`` when the action is not in the carve-out."""
    for shape, what in _SHAPES:
        if shape.search(action):
            return f"{what}; no recorded owner grant passes it"
    if secret_file_print_detect.secret_print_deny_reason(action) is not None:
        return "printing a secret file; no recorded owner grant passes it"
    return None
