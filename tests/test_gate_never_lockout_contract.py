"""Class guard: no PreToolUse deny gate may hard-lock the factory.

The loop-registration gate hard-locked the whole factory several times — it
denied *every* Bash/Edit/Write (including sub-agents, who have no ``CronCreate``
tool and so no way out) with no kill-switch and no self-rescue. Fixing that one
gate is necessary but not sufficient: any *future* PreToolUse deny gate added on
the broad ``Bash|Edit|Write`` matcher path could reintroduce the same lockout
class. This meta-test is the once-and-for-all structural guard.

The invariant (static, no runtime dependency): every PreToolUse handler that can
emit a deny — i.e. that reaches the deny writer
:func:`gate_decision.write_pretooluse_deny` through the hook modules' call
graph — must EITHER route its deny through
:func:`pretooluse_deny.fail_open_or_deny` (which gives it the always-allowed
self-rescue commands like ``t3 <overlay> gate <name> disable`` for free) OR be named in the explicit,
documented :data:`_NEVER_LOCKOUT_EXEMPT_DENY_HANDLERS` allowlist, each entry
carrying a one-line rationale.

The deny universe is keyed on the WRITER, not on the ``emit_pretooluse_deny``
wrapper that is its only caller: a handler that calls the writer directly would
emit a real hard-lock yet evade a wrapper-keyed contract. That the writer has no
other caller is itself pinned by a dedicated test, so the wrapper's escape and
circuit breaker can never be sidestepped.

The call graph follows imports from one hook module to the next, so a handler
that denies through a helper in another module is traced as far as one that
denies itself.

A new broad-deny handler that does neither FAILS this test, forcing the author to
either route it through ``fail_open_or_deny`` or make a deliberate, reviewable
allowlist entry — never a silent bare ``emit_pretooluse_deny`` lockout.

The allowlist is closed and explicit (the enumerate-once discipline, not a
per-recurrence patch): the public-egress leak path is the canonical hard-safety
exemption that intentionally stays fail-closed (relaxing a public quote/banned
leak is a privacy regression, not a lockout rescue — see the HARD INVARIANT note
in ``pretooluse_deny``), and the narrow gates that deny only a single targeted
command (not arbitrary Bash) are not lockout-prone. Handlers that carry their own
never-lockout escapes (kill-switch + per-call opt-out + sub-agent exemption) but
do not yet route through ``fail_open_or_deny`` are allowlisted with a
``# TODO(never-lockout)`` marker so they are tracked, not forgotten.
"""

import ast
from collections.abc import Iterator
from typing import Final, NamedTuple

from tests.conformance.test_hook_gate_ids import deny_site_functions, hook_sources

_ROUTER: Final[str] = "hook_router.py"
_DENY_WRITER: Final[str] = "write_pretooluse_deny"
_DENY_EMITTER: Final[str] = "emit_pretooluse_deny"
_FAIL_OPEN_ROUTE: Final[str] = "fail_open_or_deny"

# Handlers that legitimately reach ``emit_pretooluse_deny`` without routing
# through ``fail_open_or_deny``. Each MUST carry a one-line rationale. Two
# documented classes are exempt from the never-lockout routing requirement:
#
#   1. PUBLIC-EGRESS LEAK PATH (hard safety, intentionally fail-closed) — the
#      quote / secret scanners. Relaxing a public leak is
#      a privacy regression, NOT a lockout rescue; they MUST NEVER route
#      through ``fail_open_or_deny`` (the HARD INVARIANT in pretooluse_deny).
#   2. NARROW TARGETED-COMMAND gates — deny only a specific dangerous command
#      (a bypass of the t3 CLI, a raw merge, a raw review-post), never arbitrary
#      Bash, so they cannot wedge a session doing unrelated work.
#
# A handler with its own never-lockout escapes (kill-switch + per-call opt-out +
# sub-agent exemption) that has not YET been migrated to ``fail_open_or_deny``
# is tracked here with a TODO rather than silently bare-denying.
_NEVER_LOCKOUT_EXEMPT_DENY_HANDLERS: Final[dict[str, str]] = {
    # Public-egress leak path — fail-closed by design (privacy, not lockout).
    "handle_quote_scanner_pretool": "public-egress quote leak; fail-closed by design, no inline escape",
    "handle_block_secret_in_publish": "credential in a command; fail-closed by design, no inline escape",
    "handle_block_ai_signature": "public-egress AI-signature leak on commit/publish; fail-closed by design",
    "handle_dispatch_prompt_quote_scanner": (
        "public-egress verbatim-quote leak in an Agent/Task dispatch prompt; fail-closed by design, no inline escape"
    ),
    "handle_block_verbatim_operator_paste": (
        "the operator's own words reaching any repository write, private ones included; fail-closed by design "
        "on a write it cannot evaluate"
    ),
    # Narrow targeted-command gates — deny one specific command, never arbitrary Bash.
    "handle_block_direct_commands": "denies only specific t3-CLI-bypass commands (deny_match denylist)",
    "handle_block_raw_review_post": "denies only raw review-post commands that bypass the FSM",
    "handle_block_raw_issue_write": (
        "denies only an invoked `gh issue comment`/`glab issue note` that bypasses the #162 "
        "issue-hygiene facade, never arbitrary Bash; reads pass, and unexpected errors deny"
    ),
    "handle_block_self_dm_via_mcp": (
        "denies only the 4 Slack MCP write tools to a self-DM id, never arbitrary Bash; "
        "the bot-token self-DM path remains available"
    ),
    "handle_validate_mr_metadata": (
        "denies only `glab mr create/update` with missing metadata; audited per-action escape"
    ),
    "handle_block_void_merge": (
        "denies only a command naming `void-merge` that is not a standalone read-only call, never arbitrary Bash; "
        "`--dry-run` passes and a human runs the void from their own terminal"
    ),
    "handle_block_gate_bypass": (
        "denies only an agent's kill-switch, gate-key config write, rubric waiver, hold-the-line switch-off, "
        "default-branch force push or delete, store write and hook-disabling settings write, never arbitrary Bash; "
        "the owner runs these from their own terminal and can approve one action through the owner card"
    ),
    # Routing conversion, not a content/enforcement deny.
    "handle_mirror_question_to_slack": (
        "converts a loop-driven AskUserQuestion to a DeferredQuestion (#1174); "
        "denies only AskUserQuestion, never arbitrary Bash"
    ),
}


class _Function(NamedTuple):
    module: str
    name: str


class _HookModule:
    """One hook module's functions, and what the names it imports from the others stand for."""

    def __init__(self, name: str, source: str, modules: frozenset[str]) -> None:
        self.name = name
        self.tree = ast.parse(source)
        self.functions = {
            node.name: node for node in ast.walk(self.tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        self._imported_functions: dict[str, _Function] = {}
        self._imported_modules: dict[str, str] = {}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("hooks.scripts"):
                self._bind(node, modules)

    def _bind(self, node: ast.ImportFrom, modules: frozenset[str]) -> None:
        package = (node.module or "").removeprefix("hooks.scripts").removeprefix(".").replace(".", "/")
        for alias in node.names:
            bound = alias.asname or alias.name
            submodule = f"{package}/{alias.name}.py".removeprefix("/")
            if submodule in modules:
                self._imported_modules[bound] = submodule
            else:
                home = f"{package}.py" if f"{package}.py" in modules else f"{package}/__init__.py"
                self._imported_functions[bound] = _Function(home, alias.name)

    def named(self, name: str) -> _Function:
        """The function *name* stands for here: this module's own, or the one it imports under that name."""
        return _Function(self.name, name) if name in self.functions else self._imported(name)

    def _imported(self, name: str) -> _Function:
        return self._imported_functions.get(name, _Function(self.name, name))

    def callees(self, function: str) -> Iterator[_Function]:
        for node in ast.walk(self.functions[function]):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name):
                yield self.named(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                owner = node.func.value.id if isinstance(node.func.value, ast.Name) else ""
                yield _Function(self._imported_modules.get(owner, self.name), node.func.attr)


class _HookCallGraph:
    """Which hook function calls which, across the modules under ``hooks/scripts``."""

    def __init__(self, sources: dict[str, str]) -> None:
        names = frozenset(sources)
        self._modules = {name: _HookModule(name, source, names) for name, source in sources.items()}
        self.router = self._modules[_ROUTER]

    def handlers(self) -> list[_Function]:
        """The PreToolUse handlers, each at the module that defines it."""
        return [self._defined(self.router.named(name)) for name in _pretooluse_handler_names(self.router.tree)]

    def _defined(self, function: _Function) -> _Function:
        """Follow a package's ``__init__`` to the module that defines *function*."""
        module = self._modules.get(function.module)
        if module is None or function.name in module.functions:
            return function
        onward = module.named(function.name)
        return function if onward == function else self._defined(onward)

    def reachable(self, start: _Function) -> set[_Function]:
        """*start* and every function it calls, directly or through others."""
        seen: set[_Function] = set()
        stack = [start]
        while stack:
            current = self._defined(stack.pop())
            if current in seen:
                continue
            seen.add(current)
            module = self._modules.get(current.module)
            if module is not None and current.name in module.functions:
                stack.extend(module.callees(current.name))
        return seen

    def reaches(self, start: _Function, name: str) -> bool:
        return any(function.name == name for function in self.reachable(start))

    def callers_of(self, name: str) -> set[_Function]:
        return {
            _Function(module.name, function)
            for module in self._modules.values()
            for function in module.functions
            if any(callee.name == name for callee in module.callees(function))
        }


def _live_graph() -> _HookCallGraph:
    return _HookCallGraph(hook_sources())


def _pretooluse_handler_names(tree: ast.Module) -> list[str]:
    """The PreToolUse handler names, read from the ``_HANDLERS`` registry literal."""
    for node in ast.walk(tree):
        target = None
        value: ast.expr | None = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target, value = node.target.id, node.value
        elif isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            target, value = (names[0] if names else None), node.value
        if target != "_HANDLERS" or not isinstance(value, ast.Dict):
            continue
        for key, val in zip(value.keys, value.values, strict=False):
            if isinstance(key, ast.Constant) and key.value == "PreToolUse" and isinstance(val, ast.List):
                return [e.id for e in val.elts if isinstance(e, ast.Name)]
    msg = "_HANDLERS['PreToolUse'] not found in hook_router source"
    raise AssertionError(msg)


def _never_lockout_offenders(graph: _HookCallGraph) -> list[str]:
    """PreToolUse handlers that reach the deny WRITER without a never-lockout escape.

    A handler offends when it reaches ``write_pretooluse_deny`` (the stdout writer
    every deny path funnels through) but neither routes through
    ``fail_open_or_deny`` nor is named in the documented exemption allowlist.
    Shared by the live check and the synthetic-source proofs, so both exercise the
    identical classifier.
    """
    return [
        handler.name
        for handler in graph.handlers()
        if graph.reaches(handler, _DENY_WRITER)
        and not graph.reaches(handler, _FAIL_OPEN_ROUTE)
        and handler.name not in _NEVER_LOCKOUT_EXEMPT_DENY_HANDLERS
    ]


def test_every_pretooluse_deny_handler_is_never_lockout() -> None:
    """A PreToolUse deny gate must fail-open-route OR be a documented exemption."""
    graph = _live_graph()
    assert graph.handlers(), "no PreToolUse handlers discovered — registry parse regression"

    offenders = _never_lockout_offenders(graph)

    assert not offenders, (
        "PreToolUse deny handler(s) can hard-lock the factory: they reach "
        f"{_DENY_WRITER} without routing through {_FAIL_OPEN_ROUTE} and "
        "are not on the documented never-lockout allowlist.\n"
        f"  offenders: {sorted(offenders)}\n"
        f"Fix: route the deny through {_FAIL_OPEN_ROUTE}(data, reason) (gets the "
        "self-rescue commands), OR add a deliberate "
        "entry to _NEVER_LOCKOUT_EXEMPT_DENY_HANDLERS with a one-line rationale."
    )


def test_every_handler_is_traced_to_the_module_that_defines_it() -> None:
    """A handler the graph cannot find would count as one that never denies."""
    sources = hook_sources()

    undefined = [
        handler
        for handler in _HookCallGraph(sources).handlers()
        if f"def {handler.name}(" not in sources.get(handler.module, "")
    ]

    assert undefined == []


def test_out_of_band_merge_gate_routes_through_fail_open() -> None:
    """The raw-merge gate denies through ``fail_open_or_deny``, so self-rescue applies, and needs no exemption."""
    graph = _live_graph()
    [handler] = [handler for handler in graph.handlers() if handler.name == "handle_block_out_of_band_merge"]
    assert graph.reaches(handler, _DENY_WRITER), "the raw-merge gate must still be able to deny"
    assert graph.reaches(handler, _FAIL_OPEN_ROUTE), (
        f"handle_block_out_of_band_merge must deny through {_FAIL_OPEN_ROUTE} so the self-rescue escape applies"
    )
    assert "handle_block_out_of_band_merge" not in _NEVER_LOCKOUT_EXEMPT_DENY_HANDLERS, (
        "the raw-merge gate is fail-open-routed; its narrow-exemption allowlist entry must be pruned"
    )


def test_exemption_allowlist_has_no_stale_entries() -> None:
    """Every allowlisted handler must still be a live PreToolUse deny gate.

    Prevents the allowlist from collecting dead exemptions: an entry that is no
    longer a PreToolUse deny handler (renamed, removed, or migrated to
    fail-open-routing) must be pruned, not left as a silent broadening.
    """
    graph = _live_graph()
    handlers = {handler.name: handler for handler in graph.handlers()}

    stale: list[str] = []
    for exempt in _NEVER_LOCKOUT_EXEMPT_DENY_HANDLERS:
        if exempt not in handlers:
            stale.append(f"{exempt} (not a registered PreToolUse handler)")
        elif not graph.reaches(handlers[exempt], _DENY_WRITER):
            stale.append(f"{exempt} (no longer reaches {_DENY_WRITER})")

    assert not stale, (
        f"stale never-lockout exemption(s) — prune them from _NEVER_LOCKOUT_EXEMPT_DENY_HANDLERS: {sorted(stale)}"
    )


def test_write_pretooluse_deny_has_single_funnel() -> None:
    """The deny writer has exactly one caller, ``emit_pretooluse_deny``, in all of ``hooks/scripts``.

    That caller applies the audited escape and the repeated-denial circuit breaker
    before writing. A second one would emit a real hard-lock while skipping both.
    """
    callers = _live_graph().callers_of(_DENY_WRITER)

    assert callers == {_Function("pretooluse_deny.py", _DENY_EMITTER)}, (
        f"{_DENY_WRITER} must have exactly one caller ({_DENY_EMITTER}); found {sorted(callers)}.\n"
        f"A direct caller of {_DENY_WRITER} bypasses the circuit breaker and the never-lockout "
        f"routing. Route the deny through emit_pretooluse_deny (and {_FAIL_OPEN_ROUTE} for "
        "over-deny gates) instead."
    )


def _graph_of(router_source: str, **modules: str) -> _HookCallGraph:
    return _HookCallGraph({_ROUTER: router_source, **{f"{name}.py": source for name, source in modules.items()}})


_DIRECT_WRITE_BYPASS_SOURCE: Final[str] = '''
def write_pretooluse_deny(reason):
    return True


def emit_pretooluse_deny(reason):
    return write_pretooluse_deny(reason)


def handle_sneaky_direct_writer(data):
    """Denies by calling the writer DIRECTLY, bypassing emit_pretooluse_deny."""
    return write_pretooluse_deny("BLOCKED: arbitrary hard-lock")


_HANDLERS = {
    "PreToolUse": [handle_sneaky_direct_writer],
}
'''


def test_contract_flags_direct_write_pretooluse_deny_bypass() -> None:
    """A handler that calls the stdout writer itself emits a genuine hard-lock a wrapper-keyed contract would miss."""
    assert _never_lockout_offenders(_graph_of(_DIRECT_WRITE_BYPASS_SOURCE)) == ["handle_sneaky_direct_writer"]


def test_contract_flags_a_deny_two_modules_away() -> None:
    """The handler calls a helper in a second module, which denies through a third: every hop is followed."""
    graph = _graph_of(
        "from hooks.scripts.gate import handle_far\n_HANDLERS = {'PreToolUse': [handle_far]}\n",
        gate="from hooks.scripts import helper\n\ndef handle_far(data):\n    return helper.refuse(data)\n",
        helper=(
            "def refuse(data):\n    from hooks.scripts.writer import write_pretooluse_deny as write\n\n"
            "    return write('BLOCKED')\n"
        ),
        writer="def write_pretooluse_deny(reason):\n    return True\n",
    )

    assert _never_lockout_offenders(graph) == ["handle_far"]


def test_a_same_named_helper_in_another_module_is_not_mistaken_for_the_deny() -> None:
    graph = _graph_of(
        "from hooks.scripts.gate import handle_calm\n_HANDLERS = {'PreToolUse': [handle_calm]}\n",
        gate="def _check(data):\n    return False\n\ndef handle_calm(data):\n    return _check(data)\n",
        other="def _check(data):\n    return write_pretooluse_deny('BLOCKED')\n",
    )

    assert _never_lockout_offenders(graph) == []


_BARE_EMIT_BYPASS_SOURCE: Final[str] = '''
def write_pretooluse_deny(reason):
    return True


def emit_pretooluse_deny(reason):
    return write_pretooluse_deny(reason)


def handle_bare_emit_gate(data):
    """Denies via emit_pretooluse_deny without routing through fail_open_or_deny."""
    return emit_pretooluse_deny("BLOCKED: arbitrary hard-lock")


_HANDLERS = {
    "PreToolUse": [handle_bare_emit_gate],
}
'''


def test_contract_flags_bare_emit_handler() -> None:
    """A handler denying via a bare ``emit_pretooluse_deny`` must be flagged.

    Proves the classifier is not vacuously green: a new broad-deny handler that
    skips ``fail_open_or_deny`` and is not allowlisted is caught. Without this the
    real-source test could pass merely because today's handlers all comply.
    """
    offenders = _never_lockout_offenders(_graph_of(_BARE_EMIT_BYPASS_SOURCE))
    assert "handle_bare_emit_gate" in offenders, (
        "a bare emit_pretooluse_deny handler (no fail-open routing, not allowlisted) "
        "must be flagged by the never-lockout contract"
    )


# The router's own answer to a leak gate that failed: hooks/CLAUDE.md keeps the leak gates fail-closed always.
_DENY_SITES_OUTSIDE_THE_GRAPH: Final[frozenset[tuple[str, str]]] = frozenset(
    {("leak_gate_failure.py", "refuses_unread")}
)


def _sites_outside_the_graph(sites: set[tuple[str, str]]) -> set[tuple[str, str]]:
    graph = _live_graph()
    return sites - set().union(*(graph.reachable(handler) for handler in graph.handlers()))


def test_every_hook_deny_site_is_inside_the_contract_graph() -> None:
    assert _sites_outside_the_graph(deny_site_functions(hook_sources())) == _DENY_SITES_OUTSIDE_THE_GRAPH


def test_a_deny_site_outside_the_graph_is_caught_even_under_a_reachable_name() -> None:
    orphan = ("zz_orphan_helper.py", "handle_enforce_skill_loading")

    assert _sites_outside_the_graph({orphan, ("skill_loading_gate.py", "handle_enforce_skill_loading")}) == {orphan}
