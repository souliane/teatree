"""Who is an admin is decided in the operator model alone: no other module names the role or filters on it."""

import ast
from pathlib import Path

import pytest

import teatree
from tests.conformance._src_tree import python_files

_SOURCE = Path(teatree.__file__).parent
_HOME = _SOURCE / "ops" / "models" / "operator.py"
_ROLE_VALUES = {"admin", "owner"}


def _names_the_admin_role(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "OperatorRole":
        return node.attr != "COLLABORATOR"
    return isinstance(node, ast.Constant) and node.value in _ROLE_VALUES


def second_definitions(source: str) -> list[int]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and _names_the_admin_role(node):
            found.append(node.lineno)
        elif isinstance(node, ast.Call):
            found += [
                node.lineno
                for keyword in node.keywords
                if keyword.arg
                and (keyword.arg == "role" or keyword.arg.endswith("__role"))
                and _names_the_admin_role(keyword.value)
            ]
    return sorted(set(found))


def _modules() -> list[Path]:
    return [
        path
        for path in python_files(_SOURCE)
        if path != _HOME and "migrations" not in path.parts and "Operator" in path.read_text(encoding="utf-8")
    ]


def test_no_module_but_the_operator_model_decides_who_is_an_admin() -> None:
    offenders = {
        str(path.relative_to(_SOURCE)): lines
        for path in _modules()
        if (lines := second_definitions(path.read_text(encoding="utf-8")))
    }

    assert offenders == {}


def test_the_home_holds_the_answers_the_readers_ask_for() -> None:
    methods = {
        node.name
        for node in ast.walk(ast.parse(_HOME.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef)
    }

    assert {"admins", "admin_handles", "admin_slack_ids", "admin_with_slack_id", "named_admin", "set_role"} <= methods
    assert "owner_handle" not in methods


@pytest.mark.parametrize(
    "planted",
    [
        "Operator.objects.filter(active=True, role=OperatorRole.ADMIN).first()",
        'Operator.objects.filter(role="admin")',
        "messages.filter(asker__role=OperatorRole.ADMIN)",
        "top = OperatorRole.ADMIN",
    ],
)
def test_a_second_definition_is_seen(planted: str) -> None:
    assert second_definitions(planted) == [1]


@pytest.mark.parametrize(
    "allowed",
    ['Operator.objects.create(gitlab_handle="amy", role=OperatorRole.COLLABORATOR)', "Operator.objects.admins()"],
)
def test_a_plain_operator_and_a_question_to_the_home_are_not_one(allowed: str) -> None:
    assert second_definitions(allowed) == []


def role_writes(source: str) -> list[int]:
    found = []
    for node in ast.walk(ast.parse(source)):
        targets = node.targets if isinstance(node, ast.Assign) else []
        for target in targets:
            elements = target.elts if isinstance(target, ast.Tuple) else [target]
            found += [each.lineno for each in elements if isinstance(each, ast.Attribute) and each.attr == "role"]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "update":
            found += [node.lineno for keyword in node.keywords if keyword.arg == "role"]
    return sorted(set(found))


def test_no_module_but_the_operator_model_changes_a_role() -> None:
    offenders = {
        str(path.relative_to(_SOURCE)): lines
        for path in _modules()
        if (lines := role_writes(path.read_text(encoding="utf-8")))
    }

    assert offenders == {}


@pytest.mark.parametrize(
    "planted",
    ["obj.role = form.cleaned_data['role']", "row.role, row.team = 'x', 'y'", "rows.filter(pk=1).update(role=new)"],
)
def test_a_second_role_change_is_seen(planted: str) -> None:
    assert role_writes(planted) == [1]


_MERGE_POOL = "holds_merge_pool"
_ROW_WRITES = {"update", "create", "get_or_create", "update_or_create", "Operator"}


def _callee(call: ast.Call) -> str:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return call.func.id if isinstance(call.func, ast.Name) else ""


def merge_pool_writes(source: str) -> list[int]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr == _MERGE_POOL and isinstance(node.ctx, ast.Store):
            found.append(node.lineno)
        elif isinstance(node, ast.Call) and _callee(node) in _ROW_WRITES:
            found += [node.lineno for keyword in node.keywords if keyword.arg == _MERGE_POOL]
        elif isinstance(node, ast.Call) and _callee(node) == "setattr":
            found += [node.lineno for each in node.args if isinstance(each, ast.Constant) and each.value == _MERGE_POOL]
        elif isinstance(node, ast.Dict):
            found += [key.lineno for key in node.keys if isinstance(key, ast.Constant) and key.value == _MERGE_POOL]
    return sorted(set(found))


def test_no_module_but_the_operator_model_writes_who_holds_the_merge_pool() -> None:
    offenders = {
        str(path.relative_to(_SOURCE)): lines
        for path in python_files(_SOURCE)
        if path != _HOME
        and "migrations" not in path.parts
        and (lines := merge_pool_writes(path.read_text(encoding="utf-8")))
    }

    assert offenders == {}


@pytest.mark.parametrize(
    "planted",
    [
        "row.holds_merge_pool = True",
        "Operator.objects.filter(pk=1).update(holds_merge_pool=True)",
        'Operator.objects.create(gitlab_handle="amy", role="admin", holds_merge_pool=True)',
        'Operator.objects.update_or_create(gitlab_handle="amy", defaults={"holds_merge_pool": True})',
        'setattr(row, "holds_merge_pool", True)',
    ],
)
def test_a_second_merge_pool_writer_is_seen(planted: str) -> None:
    assert merge_pool_writes(planted) == [1]


@pytest.mark.parametrize(
    "allowed",
    [
        'Operator.objects.filter(holds_merge_pool=True).values_list("user__email", flat=True)',
        '_RECORD = ("holds_merge_pool", "role_changed_by")',
        "held = row.holds_merge_pool",
    ],
)
def test_a_read_of_the_merge_pool_holder_is_no_write(allowed: str) -> None:
    assert merge_pool_writes(allowed) == []


_STAFF_WRITERS_ALLOWED = {
    "dash/dashboard_snapshot.py": "renders a fixed dashboard snapshot as a throwaway staff user, never a person",
}


def staff_writes(source: str) -> list[int]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                elements = target.elts if isinstance(target, ast.Tuple) else [target]
                found += [
                    each.lineno for each in elements if isinstance(each, ast.Attribute) and each.attr == "is_staff"
                ]
        elif isinstance(node, ast.keyword) and node.arg == "is_staff":
            found.append(node.value.lineno)
        elif isinstance(node, ast.Dict):
            found += [key.lineno for key in node.keys if isinstance(key, ast.Constant) and key.value == "is_staff"]
    return sorted(set(found))


def test_no_module_but_the_operator_model_decides_who_may_use_the_admin_site() -> None:
    offenders = {
        relative: lines
        for path in python_files(_SOURCE)
        if path != _HOME
        and "migrations" not in path.parts
        and (relative := str(path.relative_to(_SOURCE))) not in _STAFF_WRITERS_ALLOWED
        and (lines := staff_writes(path.read_text(encoding="utf-8")))
    }

    assert offenders == {}


@pytest.mark.parametrize(
    "planted",
    ["user.is_staff = True", "users.filter(pk=1).update(is_staff=True)", 'get_or_create(defaults={"is_staff": True})'],
)
def test_a_second_staff_grant_is_seen(planted: str) -> None:
    assert staff_writes(planted) == [1]


_SUPERUSER_READERS_ALLOWED = {
    "core/operator_auth/dashboard_roles.py": "the one home of who holds which dashboard role",
    "ops/models/operator.py": "the registry gives and takes an operator's seat and site access",
    "operators/operator_link.py": "an invitation gives the invited operator a seat",
    "cli/admin.py": "`t3 admin` signs in with the one bootstrap account it creates",
    "dash/dashboard_snapshot.py": "renders a fixed dashboard snapshot as a throwaway staff user, never a person",
    "core/operator_auth/registered_slack_people.py": "every seat, whatever its role, may be messaged directly",
    "core/overlays/review.py": "the operators' own forge handles are every seat's, whatever its role",
}


def superuser_reads(source: str) -> list[int]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr == "is_superuser":
            found.append(node.lineno)
        elif isinstance(node, ast.keyword) and node.arg and node.arg.rsplit("__", 1)[-1] == "is_superuser":
            found.append(node.value.lineno)
        elif isinstance(node, ast.Constant) and node.value == "is_superuser":
            found.append(node.lineno)
    return sorted(set(found))


def test_who_is_an_admin_is_never_read_from_the_superuser_flag_outside_the_role_home() -> None:
    offenders = {
        relative: lines
        for path in python_files(_SOURCE)
        if "migrations" not in path.parts
        and (relative := str(path.relative_to(_SOURCE))) not in _SUPERUSER_READERS_ALLOWED
        and (lines := superuser_reads(path.read_text(encoding="utf-8")))
    }

    assert offenders == {}


@pytest.mark.parametrize(
    "planted",
    [
        "allowed = user.is_superuser",
        "rows.filter(user__is_superuser=True)",
        'getattr(user, "is_superuser", False)',
        'create_user("x", is_superuser=True)',
    ],
)
def test_a_read_of_the_superuser_flag_is_seen(planted: str) -> None:
    assert superuser_reads(planted) == [1]


@pytest.mark.parametrize(
    "allowed", ["OperatorIdentity.objects.may_authorize(key)", "dashboard_role_of(user) is DashRole.ADMIN"]
)
def test_a_question_to_the_role_home_is_no_read_of_the_flag(allowed: str) -> None:
    assert superuser_reads(allowed) == []
