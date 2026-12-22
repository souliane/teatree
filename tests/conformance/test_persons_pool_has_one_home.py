"""Each decision about a person's own pool has one home, so no limit path can judge the instance's pool instead."""

import ast
from collections.abc import Callable
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"

ANOTHER_LOGIN_HOME = "teatree/agents/credential_owner.py:another_pool_login_serves"
ANOTHER_LOGIN_CALLERS = [
    "teatree/agents/runner_route_recording.py:RouteFailureRecord.another_login_serves",
    "teatree/agents/usage_window.py:_off_the_signing_login",
]
KEY_SPENDERS = frozenset({"spend_metered_key", "spend_paid_order_key"})
KEY_SPEND_HOME = "teatree/agents/credential_policy.py:SignerRefusal.spend"
PICK_SCOPE_HOME = "teatree/credential_config.py:PassPathSelector.pick_scope"
#: The owner home, and the dispatch that needs the person's user object itself to read their credential.
USER_READERS = [
    "teatree/agents/credential_owner.py:user_credential_refusal",
    "teatree/agents/runner_preparation.py:_resolve_child_env_or_failure",
]
LIMIT_HANDLER_CALLER = "teatree/agents/runner_outcomes.py:outcome_failure"
PERSONS_KEY_READER = "teatree/agents/usage_window.py:park_or_rotate_on_limit"
#: The one home that tells a run whether an instance window binds it, then the instance-wide signals no task reads.
LANE_WINDOW_READERS = [
    "teatree/agents/credential_owner.py:instance_window_over",
    "teatree/core/admission/metered_park.py:read_metered_signal",
    "teatree/core/models/usage_window_state.py:UsageWindowState.record_limit",
    "teatree/paid_gate.py:open_plan_window",
]
#: The instance readings, the entry names sealing must know, and a short-cut whose verdict reads only the instance pool.
WHOLE_TABLE_READERS = [
    "teatree/core/sealed/references.py:referenced_entry_names",
    "teatree/paid_gate.py:_anything_out_or_unread",
]
_WHOLE_TABLE = frozenset({"all", "exclude", "values", "values_list", "iterator", "count", "aggregate", "order_by"})
GUARDED = frozenset(
    {
        "oauth_lane_available",
        "another_pool_login_serves",
        "credential_owner",
        "instance_window_over",
        "instance_readings",
        "park_or_rotate_on_limit",
        *KEY_SPENDERS,
    }
)


def _named(node: ast.AST) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def _where(root: Path, matches: Callable[[ast.AST], bool]) -> list[str]:
    """``module:Class.function`` for every node *matches* accepts, ``<module>`` for top-level code."""
    found: list[str] = []

    def visit(node: ast.AST, module: str, scope: tuple[str, ...]) -> None:
        if matches(node):
            found.append(f"{module}:{'.'.join(scope) or '<module>'}")
        for child in ast.iter_child_nodes(node):
            named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            visit(child, module, (*scope, child.name) if named else scope)

    for path in python_files(root):
        visit(ast.parse(path.read_text(encoding="utf-8")), str(path.relative_to(root)), ())
    return sorted(found)


def _calls(names: frozenset[str], *, keyword: str = "") -> Callable[[ast.AST], bool]:
    def matches(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and _named(node.func) in names
            and (not keyword or any(passed.arg == keyword for passed in node.keywords))
        )

    return matches


def _reads_the_owners_user(node: ast.AST) -> bool:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
        return False
    owners: set[str] = set()
    members: list[ast.Attribute] = []
    pending = list(node.body)
    while pending:
        child = pending.pop()
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(child, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and _resolves_owner(child.value):
            targets = child.targets if isinstance(child, ast.Assign) else [child.target]
            owners.update(target.id for target in targets if isinstance(target, ast.Name))
        if isinstance(child, ast.Attribute) and child.attr == "user":
            members.append(child)
        pending.extend(ast.iter_child_nodes(child))
    return any(
        _resolves_owner(member.value) or (isinstance(member.value, ast.Name) and member.value.id in owners)
        for member in members
    )


def _resolves_owner(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Call) and _named(node.func) == "credential_owner"


def _spells_a_persons_pick_scope(node: ast.AST) -> bool:
    """``f"owner:{owner}"`` or ``"owner:" + owner``: the prefix right before a value named ``owner``."""
    if isinstance(node, ast.JoinedStr) and len(node.values) > 1:
        head, value = node.values[0], node.values[1]
        return _is_the_prefix(head) and isinstance(value, ast.FormattedValue) and _named(value.value) == "owner"
    return isinstance(node, ast.BinOp) and _is_the_prefix(node.left) and _named(node.right) == "owner"


def _is_the_prefix(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == "owner:"


def _reads_every_reading(node: ast.AST) -> bool:
    """``AnthropicTokenUsage.objects.all()`` and the like: a read no pool narrows."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _WHOLE_TABLE
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "objects"
        and _named(node.func.value.value) == "AnthropicTokenUsage"
    )


def _reads_attribute(name: str) -> Callable[[ast.AST], bool]:
    return lambda node: isinstance(node, ast.Attribute) and node.attr == name


def _renamed(node: ast.AST) -> bool:
    return isinstance(node, ast.alias) and node.name in GUARDED and node.asname is not None


def test_one_home_decides_whether_another_login_of_the_runs_own_pool_serves() -> None:
    assert _where(SRC, _calls(frozenset({"oauth_lane_available"}), keyword="skipping")) == [ANOTHER_LOGIN_HOME]
    assert _where(SRC, _calls(frozenset({"another_pool_login_serves"}))) == ANOTHER_LOGIN_CALLERS


def test_only_the_signer_refusal_sets_a_refused_key_aside() -> None:
    assert set(_where(SRC, _calls(KEY_SPENDERS))) == {KEY_SPEND_HOME}


def test_whose_run_it_is_is_read_from_the_owners_key() -> None:
    assert _where(SRC, _reads_the_owners_user) == USER_READERS


def test_a_persons_sticky_pick_scope_is_spelled_once() -> None:
    assert _where(SRC, _spells_a_persons_pick_scope) == [PICK_SCOPE_HOME]


def test_a_limit_on_any_run_is_decided_by_the_one_limit_handler() -> None:
    assert _where(SRC, _calls(frozenset({"park_or_rotate_on_limit"}))) == [LIMIT_HANDLER_CALLER]
    assert _where(SRC, _reads_attribute("on_a_persons_key")) == [PERSONS_KEY_READER]


def test_whether_an_instance_window_binds_a_run_is_decided_once() -> None:
    assert _where(SRC, _calls(frozenset({"active_for_lane"}))) == LANE_WINDOW_READERS


def test_the_readings_table_is_read_whole_only_where_no_person_moves_an_instance_signal() -> None:
    assert _where(SRC, _reads_every_reading) == WHOLE_TABLE_READERS


#: The one question admission asks, from the mask and from the booking and claiming verdict.
CREDENTIAL_ADMISSION_READERS = [
    "teatree/core/admission/dispatch_mask.py:task_admission_block_reason",
    "teatree/core/agent_admission.py:AgentAdmission.pool_verdict",
]
TASK_VERDICT_READERS = [
    "teatree/core/admission_in_flight.py:_refusal",
    "teatree/core/agent_admission.py:pending_lane_denial",
    "teatree/core/task_dispatch.py:admit_waiting_tasks",
]


def test_booking_and_execution_share_one_task_aware_credential_admission() -> None:
    assert _where(SRC, _calls(frozenset({"instance_credentials_hold"}))) == CREDENTIAL_ADMISSION_READERS
    assert _where(SRC, _calls(frozenset({"pool_verdict"}))) == TASK_VERDICT_READERS


def test_no_module_renames_a_guarded_name() -> None:
    assert _where(SRC, _renamed) == []


_BYPASSES = {
    "instance_pool.py": "def serves(task):\n    return oauth_lane_available(scope='', skipping=frozenset())\n",
    "second_caller.py": "def moved(task, login):\n    return another_pool_login_serves(task, refused=login)\n",
    "spends.py": "class Handler:\n    def on_credit(self):\n        spend_metered_key(signer='', moment=0)\n",
    "user_check.py": "def persons(task):\n    return credential_owner(task).user is not None\n",
    "user_alias.py": "def persons(task):\n    owner = credential_owner(task)\n    return owner.user is not None\n",
    "pick.py": "def scope(owner):\n    return f'owner:{owner}'\n",
    "joined.py": "def scope(owner):\n    return 'owner:' + owner\n",
    "transcript.py": "def line(owner):\n    return f'owner: {owner}'\n",
    "renamed.py": "from teatree.agents.credential_policy import spend_metered_key as spend\n",
    "unrelated.py": "def digest(state):\n    return f'owner:{state.digest}'\n",
    "limit.py": "def settle(task, match):\n    return park_or_rotate_on_limit(task, match, lane='')\n",
    "key_check.py": "def fails(refusal):\n    return refusal.on_a_persons_key\n",
    "window.py": "def park(task):\n    return UsageWindowState.objects.active_for_lane('subscription')\n",
    "readings.py": "def brake():\n    return list(AnthropicTokenUsage.objects.all())\n",
    "narrowed.py": "def pool(paths):\n    return AnthropicTokenUsage.objects.filter(pass_path__in=paths)\n",
}


def test_the_scans_see_each_second_home(tmp_path: Path) -> None:
    for name, source in _BYPASSES.items():
        (tmp_path / name).write_text(source, encoding="utf-8")

    assert _where(tmp_path, _calls(frozenset({"oauth_lane_available"}), keyword="skipping")) == [
        "instance_pool.py:serves"
    ]
    assert _where(tmp_path, _calls(frozenset({"another_pool_login_serves"}))) == ["second_caller.py:moved"]
    assert _where(tmp_path, _calls(KEY_SPENDERS)) == ["spends.py:Handler.on_credit"]
    assert _where(tmp_path, _reads_the_owners_user) == ["user_alias.py:persons", "user_check.py:persons"]
    assert _where(tmp_path, _spells_a_persons_pick_scope) == ["joined.py:scope", "pick.py:scope"]
    assert _where(tmp_path, _renamed) == ["renamed.py:<module>"]
    assert _where(tmp_path, _calls(frozenset({"park_or_rotate_on_limit"}))) == ["limit.py:settle"]
    assert _where(tmp_path, _reads_attribute("on_a_persons_key")) == ["key_check.py:fails"]
    assert _where(tmp_path, _calls(frozenset({"active_for_lane"}))) == ["window.py:park"]
    assert _where(tmp_path, _reads_every_reading) == ["readings.py:brake"]


def test_route_retry_uses_the_runner_callbacks_supplied_at_dispatch() -> None:
    retry = ast.parse((SRC / "teatree/agents/runner_route_retry.py").read_text())
    assert not any(
        isinstance(node, ast.ImportFrom) and node.module == "teatree.agents.runner" for node in ast.walk(retry)
    )


def test_compatible_eligibility_and_signing_share_the_backend_resolver() -> None:
    assert _where(SRC, _calls(frozenset({"resolve_openai_compatible_backend"}))) == [
        "teatree/agents/provider_lane.py:lane_available",
        "teatree/agents/pydantic_ai_config.py:build_openai_compatible_provider",
    ]
    assert _where(SRC, _calls(frozenset({"instance_credential_entry"}))) == [
        "teatree/llm/openai_compatible.py:_InstanceEntrySource.lookup",
    ]


def test_the_capacity_band_and_pace_brake_share_the_subscription_readings_query() -> None:
    assert _where(SRC, _calls(frozenset({"instance_subscription_readings"}))) == [
        "teatree/core/admission_hooks.py:read_quota_signal",
        "teatree/dash/health_bands.py:_capacity_band",
    ]
