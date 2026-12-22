"""Completeness contract for the process-global cache reset roster.

The autouse singleton-reset roster in ``tests/conftest.py`` was reactive
whack-a-mole: every reset landed *after* a specific flake, and nothing forced a
NEW process-global cache to be reset. A cache keyed on ``(ticket.pk, ...)`` is the
worst offender — a later test can create a row with the same pk (an explicit
one, or after a flush), so a stale entry collides with it (the 'green locally,
red under a shard' pollution class).

This gate makes the roster complete-by-construction. It derives the process-global
cache set STRUCTURALLY from ``src/teatree`` — every empty module-level mutable
container (``{}``/``[]``/``set()``/``dict()``…) and every ``@lru_cache``/``@cache``
module function — and asserts each one is either reset by the conftest roster or
explicitly exempt with a stated reason. A new, unclassified cache fails
``test_every_process_cache_is_classified`` until its author decides: reset it
(add it to the roster) or exempt it (say why it is safe to leak).

Structural scope: module-level empty containers and lru-cached module functions,
exactly the shapes a per-test process cache takes. Class-level mutable attributes
and ``None``-initialised singletons (e.g. ``scope_cache._CACHE``, reset separately)
are out of this gate's structural derivation.
"""

# test-path: cross-cutting
import ast
from pathlib import Path
from typing import Any

import pytest

from teatree.config.seed_defaults import _cache as _seed_defaults_cache
from teatree.config.seed_defaults import reset_seed_defaults_cache
from teatree.core.backend_factory import _code_host_cache, _messaging_cache, reset_backend_caches
from teatree.core.gates.pr_budget_forge import _forge_cache, reset_forge_pr_budget_cache
from teatree.core.models.operator_grant import _STORED_HERE, forget_stored_grants
from teatree.hooks import _ssh_alias
from teatree.loop.overlay_followup_jobs import _INFLIGHT_HOOKS, reset_inflight_hooks
from teatree.utils.throttled_log import _last_warned, reset_throttle
from tests._factory_owned import core_files

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"

#: Plain builtin containers that are EMPTY only when called with no args. A data
#: iterable — ``list(SEQ)``, ``dict(pairs)``, ``set(SEQ)`` — materialises a constant
#: at import, not a runtime-accumulating cache, so those forms are NOT discovered.
_PLAIN_EMPTY_CTORS = frozenset({"dict", "list", "set"})
#: Specialised cache-shaped containers that start EMPTY at import even carrying a
#: factory / maxlen / typecode argument — ``defaultdict(list)``, ``deque(maxlen=8)``,
#: ``Counter()``. Detected by ctor NAME regardless of args: a factory/maxlen is not
#: seed data. Erring toward discovery is deliberate — a false positive only forces an
#: explicit exempt-with-reason (safe), whereas a false negative is exactly the
#: pk-keyed-cache flake hole this gate exists to close.
_CACHE_SHAPED_CTORS = frozenset(
    {"defaultdict", "deque", "Counter", "OrderedDict", "WeakValueDictionary", "WeakKeyDictionary"},
)
#: Module-function decorators that install a process-lifetime memo.
_MEMO_DECORATORS = frozenset({"lru_cache", "cache"})


def _ctor_name(call: ast.Call) -> str | None:
    fn = call.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        return fn.attr
    return None


def _is_empty_container(node: ast.expr) -> bool:
    """True iff *node* constructs an EMPTY mutable container (a runtime-accumulating cache shape)."""
    if isinstance(node, ast.Dict):
        return not node.keys
    if isinstance(node, (ast.List, ast.Set)):
        return not node.elts
    if isinstance(node, ast.Call):
        name = _ctor_name(node)
        if name in _CACHE_SHAPED_CTORS:
            return True  # empty at import even with a factory/maxlen/typecode arg
        if name in _PLAIN_EMPTY_CTORS:
            return not node.args and not node.keywords  # dict(pairs)/list(SEQ) is a constant, not a cache
    return False


def _decorator_name(dec: ast.expr) -> str | None:
    target = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def discover_caches_in_source(source: str, module: str) -> dict[str, str]:
    """Map ``"<module>:<symbol>" -> kind`` for every process-cache shape in *source*.

    ``kind`` is ``"container"`` (an empty module-level mutable container, e.g.
    ``_cache: dict = {}``) or ``"lru_cache"`` (a module function decorated with
    ``@lru_cache``/``@cache``). Dunder names (``__all__``) are not state and are
    skipped. Nested (function/class-body) assignments are ignored — only
    module-level, process-global bindings count.
    """
    tree = ast.parse(source, filename=module)
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(_decorator_name(dec) in _MEMO_DECORATORS for dec in node.decorator_list):
                found[f"{module}:{node.name}"] = "lru_cache"
            continue
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if not _is_empty_container(value):
            continue
        for target in targets:
            if isinstance(target, ast.Name) and not _is_dunder(target.id):
                found[f"{module}:{target.id}"] = "container"
    return found


def discover_process_caches() -> dict[str, str]:
    """Discover every process-global cache in ``src/teatree`` (see :func:`discover_caches_in_source`)."""
    found: dict[str, str] = {}
    for path in core_files(_SRC):
        module = ".".join(path.relative_to(_SRC.parent).with_suffix("").parts)
        found.update(discover_caches_in_source(path.read_text(encoding="utf-8"), module))
    return found


#: Caches the conftest roster resets around every test, mapped to the reset
#: function conftest invokes (the name that must literally appear in conftest.py).
RESET_BY_CONFTEST: dict[str, str] = {
    "teatree.core.owner_dm.admin_post_contract:_posted": "reset_recent_posts",
    "teatree.backends.forge_pool:forge_connections": "close_forge_clients",
    "teatree.agents.skill_routing:_MEMORY": "clear_route_availability_cache",
    "teatree.agents.skill_routing:_PERSISTENT_CHECKED": "clear_route_availability_cache",
    "teatree.agents.live_mailbox:_shared_brokers": "reset_live_harness",
    "teatree.loop.slack_answer.card_discussion:_SENDERS": "reset_live_harness",
    "teatree.agents.live_federation:_published": "reset_live_harness",
    "teatree.agents.live_registry:_shared_registries": "reset_live_harness",
    "teatree.core.backend_factory:_code_host_cache": "reset_backend_caches",
    "teatree.backends.gitlab.approval_at_head:_answers": "forget_forge_heads",
    "teatree.core.publishing.forge_head:_head_readers": "fake_forge",
    "teatree.core.backend_factory:_messaging_cache": "reset_backend_caches",
    # Short-TTL negative caches (F4.5): a transient resolve failure caches a None
    # verdict for a bounded window instead of process-lifetime; reset_backend_caches clears them.
    "teatree.core.backend_factory:_code_host_none_until": "reset_backend_caches",
    "teatree.core.backend_factory:_messaging_none_until": "reset_backend_caches",
    "teatree.backends.loader:get_ci_service": "reset_backend_caches",  # cleared transitively by reset_backend_caches
    # Which overlay declares a non-owner author for a remote. Overlay-set- and secret-derived,
    # so a test that swaps either would otherwise read the previous test's answer.
    "teatree.core.authoring_credential:_declared_cache": "reset_backend_caches",
    "teatree.core.overlay_loader:_discover_overlays": "reset_overlay_cache",
    "teatree.core.gates.pr_budget_forge:_forge_cache": "reset_forge_pr_budget_cache",
    "teatree.utils.throttled_log:_last_warned": "reset_throttle",
    # Task pks this process is executing. Pk-keyed, so it is exactly the recycled-rowid
    # class above: a leaked entry makes a later test's fresh task read as still-executing and
    # the sweep withholds a reap that test asserts it takes.
    "teatree.core.claim_liveness:_driving": "reset_driving_registry",
    "teatree.hooks.quote_scanner:_BLOCKLIST_CACHE": "reset_blocklist_cache",
    "teatree.hooks._ssh_alias:_CACHE": "reset_ssh_alias_cache",
    "teatree.core.schema_readiness:_MEMO": "invalidate_schema_readiness",
    "teatree.core.process_freshness:_MEMO": "invalidate_process_freshness",
    "teatree.config.override_read_health:_warned": "reset_advisories",
    # Announced (model, key) pairs behind the undeclared-extra-key warning. Same shape as
    # the two memos above: a pair leaking out of its test silences the warning a later test asserts.
    "teatree.core.models.types:_WARNED_STRIPPED_KEYS": "reset_stripped_key_warnings",
    "teatree.config.review_cap:_warn_invalid": "reset_invalid_cap_warnings",
    "teatree.core.worktree.branch_classification:_branch_pr_is_merged": "reset_forge_probe_cache",
    "teatree.core.worktree.branch_classification:_merged_pr_head_sha": "reset_forge_probe_cache",
    "teatree.core.worktree.branch_classification:_pr_merge_commit_sha": "reset_forge_probe_cache",
    "teatree.loop.scanners.my_prs_ci:_LAST_READ": "reset_ci_memo",
    "teatree.loop.scanners.my_prs_ci:_PENDING_READ_AT": "reset_ci_memo",
    "teatree.loop.overlay_followup_jobs:_INFLIGHT_HOOKS": "reset_inflight_hooks",
    "teatree.core.review.gitlab_head_pipeline:_REPORTED_UNMATCHED": "reset_unmatched_head_reports",
    # The once-per-process unlink of the degraded-read marker. Exhausted by an earlier test,
    # a later one's healthy read leaves a marker it asserts was cleared.
    "teatree.config.override_read_health:note_healthy_read": "_reset_declaration_caches",
    # Opt-in env var + container marker, memoised per process; tests pin both venues in one interpreter.
    # One suite budget per run, shared by every runner and judge. Kept across tests, one
    # test's spend would exhaust the cap a later test reads from the same env value.
    "teatree.eval.cost_observation:suite_budget_from_env": "_reset_suite_budget",
    # Once per process and lane: kept across tests, a later test asserting the report finds it spent.
    "teatree.core.cleanup.process_table:report_blind_once": "_reset_blind_reports",
    # Path- and file-identity-keyed verdicts; a recycled tmp path and inode would answer for another test's file.
    "teatree.utils.django_db.backup:_published_archive_is_readable": "_reset_archive_verdicts",
    # The shipped seed tables are read by the `config_setting import` classifier, and tests
    # re-point `DEFAULTS_TOML` at a fixture — a parse outliving its test would classify a
    # later import against the wrong shipped table.
    "teatree.config.seed_defaults:_cache": "reset_seed_defaults_cache",
    # cwd -> work tree, the anchor every portable hook re-roots its staged names against.
    # One real hook run is one process with one cwd, but a
    # test process runs many and creates and destroys git repositories between them, so a
    # kept entry answers a later test about a tree that no longer has that shape.
    "teatree.utils.work_tree:_tree_for": "reset_cwd_cache",
    # Per-overlay Slack DM recorders, each holding the backend `messaging_from_overlay`
    # resolved and the bot identity probed through it. Derived from `_messaging_cache`,
    # which conftest already resets — so leaving this one alone defeats that reset and
    # answers a later test's overlay with the earlier test's backend.
    "teatree.loops.slack_inbound:_dm_recorders": "reset_dm_recorders",
    # The approval consent this process stored last, per (user, forge): a leaked entry serves a later test's grant.
    "teatree.core.models.operator_grant:_STORED_HERE": "forget_stored_grants",
    # The per-process resolved-data-dir memo. Tests monkeypatch XDG_DATA_HOME/the
    # worktree repo root to exercise isolated vs. canonical resolution in one process; a
    # leaked memo would answer a later test with the earlier test's resolved dir.
    "teatree.paths:_resolved_data_dir": "reset_cache",
}

#: Caches deliberately NOT reset, each with the reason it is safe to leave alone.
#: Registries are populated once at import/app-ready and are stable for the whole
#: process — resetting them mid-session would break resolution, not isolate a test.
EXEMPT: dict[str, str] = {
    "teatree.utils.git_read_login:_registered": (
        "the one login source an installed instance names while Django starts; a test that names another restores it"
    ),
    "teatree.core.review.gitlab_head_pipeline:_MERGED_SOURCE": (
        "maps a merge commit's sha to its second parent, a fact of the commit itself that no test can make wrong"
    ),
    "teatree.agents.live_binding:_bound": (
        "bound_task_mailbox adds the task's entry and removes it in its own finally, so no entry outlives its dispatch"
    ),
    "teatree.core.live_runs:_served_here": (
        "standing_in adds its run's entry and removes it in its own finally, so no entry outlives its session"
    ),
    "teatree.mcp.shared_server_seams:_seams": (
        "keyed by seam name and filled by the layer that provides the seam, so providing it again replaces one entry"
    ),
    "teatree.loop.review_done_reactions:_missing_message_logged": (
        "only lowers a repeated log line from INFO to DEBUG; a leftover entry changes no decision or result"
    ),
    "teatree.loop.scanners.repository_scope:warn_skipped": (
        "only keeps a repeated warning line from being logged again; a leftover entry changes no decision, and the "
        "tests that read the line clear it first"
    ),
    "teatree.auto_tickets:_refusal_logged_at": (
        "only spaces out a repeated INFO line; a leftover entry changes no decision, and the test that reads "
        "the line replaces the dict"
    ),
    "teatree.core.modelkit.event_handler_declarations:_DECLARED": (
        "app-ready-populated registry of declared event handlers, keyed by dotted path; process-stable"
    ),
    "teatree.core.work_disposition.evidence:_tree_entries": (
        "keyed by repo and commit sha and bounded by maxsize; a commit's tree never changes, so no entry goes stale"
    ),
    "teatree.mount_identity:parsed_mount_table": (
        "bounded by two exact mountinfo texts; parsing uses no filesystem state and a changed table changes the key"
    ),
    "teatree.config.feature_flags:FEATURE_FLAGS": (
        "import-time feature flag registry; entries are not accumulated from runtime inputs"
    ),
    "teatree.core.telemetry.admission:_provider": (
        "the OTel TracerProvider and its processors are process-lifetime resources; tests replace the provider "
        "binding when exercising exporter variants and do not change OTLP endpoint configuration between calls"
    ),
    "teatree.agents.context_windows:_warned": (
        "names the tuning keys already warned about, at most one per key that falls back to a default (one today); "
        "it only keeps a log line to one per process and never changes what is read"
    ),
    "teatree.agents.harness_registry:_REGISTRY": "import-populated harness registry; process-stable",
    "teatree.agents.harness_registry:_UNLOADABLE": (
        "the backends the one entry-point scan could not load; filled and cleared with that scan, like _REGISTRY"
    ),
    "teatree.core.factory.chokepoint_registry:_REGISTRY": "import-populated chokepoint registry; process-stable",
    "teatree.core.modelkit.gate_registry:_REGISTRY": "import-populated modelkit gate registry; process-stable",
    "teatree.core.intake.attachment_fetch_registry:_fetchers": "app-ready-populated fetcher registry; process-stable",
    "teatree.core.models.row_plan_store:ROW_PLAN_STORES": (
        "import-populated row-plan registry; process-stable — the tests that vary it wrap it in patch.dict, "
        "which restores it"
    ),
    "teatree.core.deterministic_phases:_RUNNERS": (
        "app-ready-populated deterministic-phase runner registry (#3570); process-stable — the one test "
        "that varies it patches the binding rather than mutating it"
    ),
    "teatree.loops.worker_beats:_BEATS": (
        "app-ready-populated registry of an overlay's worker beats; process-stable, and the tests that vary it "
        "restore it with mock.patch.dict"
    ),
    "teatree.skill_support.pin_shadow:_running_code_manifest": (
        "@cache of the apm.yml beside the running code; derived from __file__, so process-stable"
    ),
    "teatree.skill_support.pin_shadow:_parsed": (
        "manifest-path-keyed memo re-validated against the file's mtime_ns on every read, so an "
        "edited or per-test manifest is always re-parsed"
    ),
    "teatree.config.setting_taxonomy:taxonomy": (
        "a view over import-populated registries (feature flags, gate evidence, cold + "
        "registry key sets); nothing mutates them at runtime, so the memo cannot hold another test's state"
    ),
    "teatree.cli.overlay:OVERLAY_PROXY_COMMANDS": "import-populated command map; not mutated at runtime",
    "teatree.config.schema:shipped_defaults": (
        "@lru_cache singleton of the pydantic model built from the setting declarations; process-stable "
        "(declarations are import-time constants), so resetting it would only rebuild the identical model"
    ),
    "teatree.config.setting_help:all_setting_help": (
        "@lru_cache dict derived from the setting declarations; import-time constants no test rebinds, so "
        "resetting it would only rebuild the identical dict"
    ),
    "teatree.loops.deadlined_tick:_LIVE_TICK_PGIDS": (
        "live tick subprocess PGIDs; process-lifecycle, not a per-test memo"
    ),
    "teatree.quality.hand_written_loc:_window_loc": (
        "@lru_cache keyed by (repo path, HEAD sha, window bounds) — the sha IS the thing that changes "
        "when a tree does, and each test builds its own tmp repo, so an entry can never answer for "
        "another test's state; resetting it would only re-run an identical boundary diff"
    ),
    "teatree.quality.skill_symbol_refs:build_repo_index": (
        "@lru_cache keyed by repo_root; every caller (scan_source/scan_tree, all test-only) passes "
        "the same live _REPO_ROOT and no test mutates src/teatree or hooks/ during a run, so "
        "resetting it would only re-walk an identical tree — it isolates no test state"
    ),
    "teatree.quality.ref_baseline:_reported_cached": (
        "@lru_cache keyed by (ratchet, repo_root) over the same live tree as build_repo_index above, "
        "and no test mutates the scanned packages during a run. It memoises the SCAN only — the pinned "
        "baseline is re-read from disk on every load_baseline call — so a test pointing at its own "
        "baseline file still gets a fresh answer and resetting this would only re-walk an identical tree"
    ),
}


def _is_autouse_fixture(decorator: ast.expr) -> bool:
    return (
        isinstance(decorator, ast.Call)
        and _decorator_name(decorator) == "fixture"
        and any(
            keyword.arg == "autouse" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
            for keyword in decorator.keywords
        )
    )


def _called_name(call: ast.Call) -> str | None:
    """``reset()`` / ``mod.reset()`` name the callee; ``memo.cache_clear()`` names the memo it clears."""
    fn = call.func
    if isinstance(fn, ast.Attribute) and fn.attr == "cache_clear" and isinstance(fn.value, ast.Name):
        return fn.value.id
    return _ctor_name(call)


def autouse_fixture_calls(source: str) -> dict[str, frozenset[str]]:
    """Each autouse fixture in *source* mapped to what its body actually CALLS — a mention is not a call."""
    calls: dict[str, frozenset[str]] = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and any(_is_autouse_fixture(dec) for dec in node.decorator_list):
            body = (sub for statement in node.body for sub in ast.walk(statement))
            called = (_called_name(sub) for sub in body if isinstance(sub, ast.Call))
            calls[node.name] = frozenset(name for name in called if name)
    return calls


class TestProcessCacheResetRoster:
    def test_every_process_cache_is_classified(self) -> None:
        discovered = set(discover_process_caches())
        classified = set(RESET_BY_CONFTEST) | set(EXEMPT)
        unclassified = discovered - classified
        stale = classified - discovered
        assert not unclassified, (
            "new process-global cache(s) with no reset roster entry and no exemption — "
            "add each to RESET_BY_CONFTEST (and wire a conftest autouse reset) or to EXEMPT "
            f"with a reason: {sorted(unclassified)}"
        )
        assert not stale, (
            f"classification names a cache that no longer exists in src/teatree — remove it: {sorted(stale)}"
        )

    def test_reset_and_exempt_sets_are_disjoint(self) -> None:
        overlap = set(RESET_BY_CONFTEST) & set(EXEMPT)
        assert not overlap, f"a cache is both reset and exempt: {sorted(overlap)}"

    def test_detector_has_teeth(self) -> None:
        # A synthetic module with one unreset cache and one dunder export: the
        # cache is discovered, the dunder is not. Proves discovery is non-vacuous —
        # add a real `_new_cache = {}` to any src module and the completeness test
        # above goes RED.
        source = "__all__ = []\n_synthetic_cache: dict = {}\nCONST = {'k': 1}\n"
        discovered = discover_caches_in_source(source, "teatree.synthetic")
        assert discovered == {"teatree.synthetic:_synthetic_cache": "container"}

    def test_detector_flags_an_lru_cached_module_function(self) -> None:
        source = "from functools import lru_cache\n\n@lru_cache\ndef memoised():\n    return 1\n"
        discovered = discover_caches_in_source(source, "teatree.synthetic")
        assert discovered == {"teatree.synthetic:memoised": "lru_cache"}

    def test_detector_flags_arg_carrying_cache_ctors(self) -> None:
        # defaultdict(list) / deque(maxlen=8) / Counter() are empty-at-import caches
        # even though they carry a factory/maxlen arg. The old "zero args" rule missed
        # them, so a pk-keyed `_cache = defaultdict(list)` would have stayed GREEN. A
        # data-iterable ctor (`list(SEQ)`) is a materialised constant, not discovered.
        source = (
            "from collections import Counter, defaultdict, deque\n"
            "_by_key = defaultdict(list)\n"
            "_recent = deque(maxlen=8)\n"
            "_counts = Counter()\n"
            "MATERIALISED = list(SOME_SEQUENCE)\n"
        )
        discovered = discover_caches_in_source(source, "teatree.synthetic")
        assert discovered == {
            "teatree.synthetic:_by_key": "container",
            "teatree.synthetic:_recent": "container",
            "teatree.synthetic:_counts": "container",
        }

    def test_reset_functions_are_wired_into_conftest(self) -> None:
        conftest_source = _CONFTEST.read_text(encoding="utf-8")
        for cache_id, reset_fn in RESET_BY_CONFTEST.items():
            assert reset_fn in conftest_source, (
                f"{cache_id} is classified reset-by-conftest via {reset_fn}(), but that reset function "
                "is not referenced in tests/conftest.py — wire an autouse fixture that calls it"
            )

    def test_every_reset_runs_in_an_autouse_fixture_this_test_ran_under(self, request: pytest.FixtureRequest) -> None:
        # The name appearing in conftest proves nothing — a comment or an unused import has it too.
        # The reset has to be CALLED by an autouse fixture, and pytest has to have run that fixture here.
        fixtures = autouse_fixture_calls(_CONFTEST.read_text(encoding="utf-8"))
        for cache_id, reset in RESET_BY_CONFTEST.items():
            runners = {name for name, called in fixtures.items() if name == reset or reset in called}
            assert runners & set(request.fixturenames), (
                f"{cache_id}: no autouse fixture active for this test calls {reset}() — "
                f"candidates {sorted(runners) or 'none'}"
            )

    def test_control_a_mentioned_but_uncalled_reset_is_not_wired(self) -> None:
        source = (
            "import pytest\n"
            "from teatree.hooks._ssh_alias import reset_ssh_alias_cache  # reset_ssh_alias_cache()\n"
            "@pytest.fixture(autouse=True)\n"
            "def _noop():\n"
            "    yield\n"
            "@pytest.fixture\n"
            "def _not_autouse():\n"
            "    reset_ssh_alias_cache()\n"
        )
        assert autouse_fixture_calls(source) == {"_noop": frozenset()}

    def test_reset_dispositions_actually_clear_their_container_cache(self) -> None:
        # Efficacy: for each plain-dict RESET cache, populate it and prove the
        # roster's reset callable empties it. (The two lru caches are covered by
        # the conftest-wiring check above plus their own module tests.)
        cases: list[tuple[dict[Any, Any], Any, Any]] = [
            (_forge_cache, ("sentinel", "repo"), reset_forge_pr_budget_cache),
            (_last_warned, "sentinel-key", reset_throttle),
            (_code_host_cache, "sentinel-overlay", reset_backend_caches),
            (_messaging_cache, "sentinel-overlay", reset_backend_caches),
            (_seed_defaults_cache, (Path("sentinel.toml"), 1), reset_seed_defaults_cache),
            (_ssh_alias._CACHE, ("sentinel-alias", "/sentinel-home"), _ssh_alias.reset_ssh_alias_cache),
            (_STORED_HERE, (0, "sentinel-forge"), forget_stored_grants),
            (_INFLIGHT_HOOKS, "sentinel-overlay", reset_inflight_hooks),
        ]
        for container, key, reset_fn in cases:
            container[key] = object()
            reset_fn()
            assert key not in container, f"{reset_fn.__name__}() did not clear the cache keyed {key!r}"
