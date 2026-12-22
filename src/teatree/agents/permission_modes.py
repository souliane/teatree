"""Claude Code ``PermissionMode`` values teatree pins, and who pins which.

Every lane reads the operator's ``permissions.defaultMode`` from
``~/.claude/settings.json`` unless it pins a mode of its own, so the constants
live here rather than beside any one consumer — a lane that forgets to pin
silently inherits whatever the operator set, which is the drift these names
exist to prevent.

:data:`UNATTENDED` is pinned by the headless agent dispatch options and by
``t3 agent`` on its ``-p`` branch. The deprecated ``t3 loop`` session alias retains
its historical unattended default. Bare ``t3 agent`` execs an interactive
``claude`` and inherits the operator's mode unless a session mode is configured.

:data:`READER_DEFAULT_DENY` is pinned by the eval judge: ``dontAsk`` denies
whatever no allow rule permits. The judge also sets
an empty tool list explicitly, so it can run under a root CI user without
requesting ``bypassPermissions``.

``auto`` is deliberately absent. It is the posture ``t3 doctor check`` advises
for a session the operator is sitting in front of, and teatree never pins it —
that session is the one lane whose mode is the operator's to choose.
"""

UNATTENDED = "bypassPermissions"
READER_DEFAULT_DENY = "dontAsk"
