"""Per-phase tool least-privilege table — one source of truth for both lanes.

The canonical phase vocabulary (:mod:`teatree.core.modelkit.phases`) says WHICH
sub-agent runs a ``(role, phase)`` pair; this module says WHICH tools that phase
may call. It is the single source of truth consumed by BOTH runtime lanes: Lane
B (``pydantic_ai``) filters its assembled toolsets down to
:func:`tools_for_phase` — a phase only sees the tools it is allowed; Lane A
(``claude_sdk``) injects the COMPLEMENT
(:func:`disallowed_tools_for_phase`) as ``ClaudeAgentOptions.disallowed_tools``
so the same least-privilege holds on the SDK transport.

The names here are teatree's OWN provider-neutral capability names. Each lane maps
them to its model-visible vocabulary at its own boundary: Lane A via
:mod:`teatree.agents.sdk_tool_map` (``read_file`` -> ``Read``, …) injected as
``disallowed_tools``, and Lane B via :mod:`teatree.agents.lane_b.tool_names` (the
same skill vocabulary) named onto its ``FunctionToolset`` tools. ``normalize_phase``
collapses spellings so a table keyed on the canonical token resolves a task stored
with any accepted alias.
"""

from typing import Final

from teatree.core.modelkit.escalation_kinds import ESCALATE
from teatree.core.modelkit.phases import COORDINATING_PHASE, normalize_phase

#: Grants the teatree MCP server's write tools; a phase without it gets ``t3 mcp serve --read-only``.
MCP_WRITE: Final = "mcp_write"

#: Named non-read-only tools a phase without :data:`MCP_WRITE` still reaches.
_PEER_MAILBOX_TOOLS: Final[frozenset[str]] = frozenset(
    {"agent_mailbox_send", "agent_mailbox_inbox", "agent_mailbox_wait"}
)
#: Peer text changes delivery state, not repository state; it never runs a tool for the sender.
#: ``escalate`` writes one internal request row and one message; it rides with the inbox that carries the reply.
PEER_WRITES: Final[frozenset[str]] = _PEER_MAILBOX_TOOLS | {ESCALATE}
#: A coordinating run changes bot messages only under the requester ownership check.
OWN_MESSAGE_WRITES: Final[frozenset[str]] = frozenset({"slack_delete", "slack_edit", "slack_unreact"})

#: Every capability tool name Lane B can expose. A phase's allowance is a subset;
#: the complement (universe minus allowance) is the disallow list Lane A injects.
ALL_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "read_file",
        "write_file",
        "edit_file",
        "search_files",
        "shell",
        "web_fetch",
        "web_search",
        "dispatch_subtask",
        "recall_memory",
        "record_attempt",
        MCP_WRITE,
    }
)

# Reusable capability bundles, composed into per-phase allowances below.
#: The EMPTY toolset for phases with no tool access.
#: A phase mapped to ``_NONE`` may call NOTHING: Lane B filters its toolset to
#: empty, and Lane A injects the FULL complement (``ALL_TOOLS``) as
#: ``disallowed_tools`` — every SDK built-in (Read/Write/Edit/Grep/Glob/Bash/
#: WebFetch/WebSearch/Agent/Task) is denied.
_NONE: Final[frozenset[str]] = frozenset()
_READ_ONLY: Final[frozenset[str]] = frozenset({"read_file", "search_files", "recall_memory"})
_WEB: Final[frozenset[str]] = frozenset({"web_fetch", "web_search"})
_WRITE: Final[frozenset[str]] = frozenset({"write_file", "edit_file"})
_FULL: Final[frozenset[str]] = ALL_TOOLS
#: The read-mostly-WITH-shell shape every verdict-producing review phase carries:
#: read + search + web + shell, and NEVER write/edit (a review does not mutate
#: source). Shared by :data:`VERDICT_REVIEW_PHASES` below.
_REVIEW_WITH_SHELL: Final[frozenset[str]] = _READ_ONLY | _WEB | {"shell"}

#: The phases whose agent MUST RETURN a typed ``review_verdict`` envelope; the result
#: schema requires it. The recorder accepts these and ``e2e_reviewing``. Their HEADLESS BRIEF returns
#: the envelope the orchestrator records through ``review_target_for_task``, so the head must be
#: resolvable from the DB for the verdict to bind to anything.
ENVELOPE_VERDICT_PHASES: Final[frozenset[str]] = frozenset({"reviewing"})

#: Every review phase whose DELIVERABLE is a recorded verdict. Both share one
#: read-mostly-with-shell grant (:data:`_REVIEW_WITH_SHELL`), applied from this set
#: so the entries cannot drift apart; ``e2e_reviewing`` may record through the shell or envelope.
#: ``requesting_review`` is deliberately NOT a member: it records no verdict and stays shell-less.
VERDICT_REVIEW_PHASES: Final[frozenset[str]] = ENVELOPE_VERDICT_PHASES | {"e2e_reviewing"}

VENUE_LIMIT_PHASES: Final[frozenset[str]] = ENVELOPE_VERDICT_PHASES | {"critic_reviewing", "planning"}

#: Canonical phase -> the exact set of capability tool names it may call.
#: A read-mostly phase (requesting_review, scanning_news, answering) has NO
#: write/edit/shell — the least-privilege both lanes enforce.
#: A write phase (coding, testing, e2e, debugging) gets the full set. ``bughunt``
#: executes to reproduce a candidate but never writes (shell + dispatch, no
#: write/edit). ``planning`` gets the shell (no write/edit) so the planner can do
#: honest git archaeology — fetch, log, base_sha capture. Every
#: :data:`VERDICT_REVIEW_PHASES` member gets the read-mostly-with-shell shape from
#: one shared entry: the reviewer skills require the shell to fetch the exact pushed
#: head (the ``git worktree add --detach`` cold-review checkout), run ``t3 tool
#: verify-gates`` / ``git`` / ``git log -S`` archaeology, and RETURN the verdict in the final
#: JSON, which the server records, posts and approves on — with NO write/edit (a review
#: never mutates source) and no write on a merge request, so they stay least-privilege while
#: being ABLE to produce a merge_safe/hold verdict. The teatree MCP server's read tools reach every
#: phase that mounts it; its write tools need :data:`MCP_WRITE`, which only the
#: authoring phases and ``shipping`` hold — ``requesting_review`` reaches the one
#: tool that posts its request instead. Every other phase with the shell
#: retains only the three peer-mailbox tools and ``escalate`` (derived below); other read-only Claude MCP phases retain
#: self and peers. A pydantic_ai task has native peers, send, inbox and wait tools,
#: and no self tool. An unknown phase falls back to read-only
#: (:func:`tools_for_phase`) — deny-by-default, so a new phase never silently inherits shell/write until it is
#: added here. TOTALITY: every dispatchable ``SUBAGENT_BY_PHASE`` phase MUST have an
#: explicit entry here (the ``test_registry_parity`` totality lane), so the
#: read-only fallback is defense-in-depth for a genuinely unregistered phase, never
#: the silent resolution for a dispatchable one.
_TOOLS_BY_PHASE: Final[dict[str, frozenset[str]]] = {
    "planning": _READ_ONLY | _WEB | {"dispatch_subtask", "shell"},
    "scoping": _READ_ONLY | _WEB,
    "coding": _FULL,
    "testing": _FULL,
    "e2e": _FULL,
    "debugging": _FULL,
    # One grant for every verdict-producing review phase, applied from the named set so they cannot drift apart.
    **dict.fromkeys(VERDICT_REVIEW_PHASES, _REVIEW_WITH_SHELL),
    "requesting_review": _READ_ONLY,
    "scanning_news": _READ_ONLY | _WEB,
    # The triage assessor reads local files/clone (Read/Grep) and WebFetches the
    # public issue page; it is shell-denied and never acts — so read-only + web,
    # NO shell/write. It hands recommendations back through the typed envelope.
    "triage_assessing": _READ_ONLY | _WEB,
    "critic_reviewing": _READ_ONLY | _WEB,
    # The directive interpreter: read-only + codebase search only — it
    # finds the real core seam and drafts a sketch, never edits or shells out.
    "directive_interpreting": _READ_ONLY | _WEB,
    "bughunt": _READ_ONLY | {"shell", "dispatch_subtask"},
    # Reads to restate an owner ask and runs ``asks restate``; no write, edit, fan-out or MCP write before the yes.
    "restating": _READ_ONLY | _WEB | {"shell"},
    "shipping": _READ_ONLY | {"shell", "record_attempt", MCP_WRITE},
    "answering": _READ_ONLY | _WEB,
    # Its MCP writes depend on who asked: teatree.agents.coordinator_capabilities decides them, never this table.
    "coordinating": _FULL - {MCP_WRITE},
    # raise_card's composer: reads one EscalationRequest's structured facts
    # and hands composed question/why text back through the envelope — same
    # shell-denied shape as "answering", no write/edit/shell.
    "escalation_composing": _READ_ONLY | _WEB,
    # The check before asking gets its facts in the brief, so no web; checkout_read_jail confines its reads.
    "ticket_assessing": _READ_ONLY,
    "retro": _READ_ONLY | _WRITE,
    # Scanner-dispatched phases: a loop scanner writes these directly to
    # ``Task.phase``, OUTSIDE ``SUBAGENT_BY_PHASE`` —
    # ``phases.SCANNER_DISPATCHED_PHASES`` makes the totality lane see them as
    # producers, so an EXPLICIT entry here is REQUIRED, never the deny-by-default
    # read-only fallback resolving a dispatchable phase silently.
    #
    # ``architectural_review`` (the periodic ``architectural-review`` pass) walks the
    # whole tree, then IMPLEMENTS what it finds and pushes one PR — so it needs the
    # read+search+web+shell a review takes AND write/edit to author the fix. It is not
    # a :data:`VERDICT_REVIEW_PHASES` member: those record a verdict on someone else's
    # diff, this one authors its own, and maker≠checker is held at the merge gate by
    # the independent cold review its PR still needs, not by denying the pen.
    # ``dispatch_subtask`` is deliberately withheld: the skill implements its batch
    # serially on one branch, and a cadence-fired phase that could fan out would
    # multiply unattended agents past the admission governor, which does not meter the
    # sub-agent path. The dispatch resolves its ``cwd`` to the overlay's main clone
    # (``_resolve_task_cwd``), which the write tools may NOT mutate —
    # ``core.gates.main_clone_guard`` denies an Edit/Write landing there, so the
    # authoring happens in the worktree the phase cuts off that clone.
    "architectural_review": _READ_ONLY | _WEB | _WRITE | {"shell", MCP_WRITE},
    # ``dogfood_smoke`` shells out to ``t3 dogfood overlay-provision-smoke`` to run
    # the provision smoke, so it needs the shell (read-only+shell, mirroring
    # ``bughunt``/``shipping``); it never mutates source through the write tools.
    "dogfood_smoke": _READ_ONLY | {"shell"},
    "docs_refresh": _READ_ONLY | _WRITE | {"shell"},
    "evals": frozenset(),
    # ``backlog_sweep`` triages the issue tracker — it reads the tracker over the
    # forge CLI (shell) and the web, and records close/fold PROPOSALS behind the
    # scanner's ask-gate. NO write/edit: a sweep produces proposals, never commits.
    "backlog_sweep": _READ_ONLY | _WEB | {"shell"},
    # ``short_describe`` turns a cached issue title into a <=40 char statusline
    # summary. It is a pure text transformation over data already on the ``Ticket``
    # row, so it needs NO tool at all — and MUST NOT get the shell: the scanner
    # enqueues one per undescribed ticket, so granting it write/shell would turn a
    # few hundred summarisation dispatches a day into autonomous ticket-implementing
    # agents. Executed deterministically (``deterministic_phase_runner``) rather than
    # as a generic agent spawn, so the empty allowance is never contradicted by a
    # ticket-work brief.
    "short_describe": _NONE,
}

#: A judge with no shell still reaches the mailbox and ``escalate``.
_MAILBOX_WITHOUT_SHELL: Final[frozenset[str]] = frozenset({"critic_reviewing"})

#: Derived from the table above, so a phase gaining the shell gains ``escalate`` with it and none is listed by hand.
_MCP_WRITE_TOOLS_BY_PHASE: Final[dict[str, frozenset[str]]] = {
    "requesting_review": frozenset({"review_request_post"}),
    **{
        phase: PEER_WRITES
        for phase, tools in _TOOLS_BY_PHASE.items()
        if ("shell" in tools or phase in _MAILBOX_WITHOUT_SHELL)
        and MCP_WRITE not in tools
        and phase != COORDINATING_PHASE
    },
}


def phase_writes_checkout(phase: str) -> bool:
    return bool(tools_for_phase(phase) & (_WRITE | {MCP_WRITE}))


def tools_for_phase(phase: str) -> frozenset[str]:
    """Return the capability tool names *phase* may call.

    ``phase`` is normalized so a short-verb spelling resolves the same as the
    canonical gerund. An unknown phase falls back to the review bundle with a
    shell, never the full set, so a phase added to the FSM without a table entry
    can run commands and cannot write or edit a file.
    """
    return _TOOLS_BY_PHASE.get(normalize_phase(phase), _REVIEW_WITH_SHELL)


def disallowed_tools_for_phase(phase: str) -> frozenset[str]:
    """Return the complement — the tools *phase* may NOT call (Lane A injects this)."""
    return ALL_TOOLS - tools_for_phase(phase)


def mcp_write_tools_for_phase(phase: str) -> frozenset[str]:
    """Named non-read-only MCP tools a phase without :data:`MCP_WRITE` still reaches."""
    return _MCP_WRITE_TOOLS_BY_PHASE.get(normalize_phase(phase), frozenset())


def mcp_write_tool_granted(phase: str, tool: str) -> bool:
    """Whether a dispatch in *phase* reaches the write tool *tool*: the full grant, or the tool named for it."""
    if tool in OWN_MESSAGE_WRITES:
        return normalize_phase(phase) == COORDINATING_PHASE
    return MCP_WRITE in tools_for_phase(phase) or tool in mcp_write_tools_for_phase(phase)
