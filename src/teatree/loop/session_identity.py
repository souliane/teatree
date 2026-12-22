"""Loop-side entry point for the session-scoped identity primitive.

The precedence lives in exactly ONE place — :mod:`teatree.core.session_identity`
— because the module-boundary graph forbids the core-only
``teatree.outbound_claim`` re-exporter from importing ``teatree.loop``. The loop
callers (``loops_tick``, ``statusline``, ``tick``) reach it through here so the
loop package keeps a self-describing entry point for its own ownership identity.
Nothing below decides anything: each function forwards, so there is one resolver
and one precedence order, never two.

These are call-time DELEGATIONS, deliberately NOT ``from ... import`` re-exports. A
re-export binds the core function OBJECT at import time, so a module first imported
while a test patches ``teatree.core.session_identity.current_session_id`` captures that
mock **permanently**: ``mock.patch`` restores only the attribute it replaced, never the
copies other modules already took. Resolving the attribute on every call makes that
capture impossible and keeps patching either module equivalent.
"""

from teatree.core import session_identity


def current_session_id() -> str:
    return session_identity.current_session_id()


def current_session_pid() -> int | None:
    return session_identity.current_session_pid()


def loop_principal() -> tuple[str, int | None]:
    return session_identity.loop_principal()


def runner_identity_env(pid: int) -> dict[str, str]:
    return session_identity.runner_identity_env(pid)


def is_loop_runner_session(session_id: str) -> bool:
    """Whether *session_id* is the ``t3 worker``'s own durable principal."""
    return session_identity.is_loop_runner_session(session_id)


__all__ = [
    "current_session_id",
    "current_session_pid",
    "is_loop_runner_session",
    "loop_principal",
    "runner_identity_env",
]
