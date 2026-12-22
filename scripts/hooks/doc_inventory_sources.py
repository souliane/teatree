"""The readers behind the source-derived documentation inventories: each turns shipped source into one table."""

import ast
import json
import re
import tomllib
from collections.abc import Sequence
from pathlib import Path

import yaml

from teatree.config.declaration import active_keys

type ShippedValue = str | int | float | bool | list[ShippedValue] | dict[str, ShippedValue]


def _tree(root: Path, path: str) -> ast.Module:
    return ast.parse((root / path).read_text(encoding="utf-8"))


def _assignment(module: ast.Module | ast.ClassDef, name: str) -> ast.expr:
    for node in module.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return node.value
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value
        ):
            return node.value
    message = f"missing inventory declaration: {name}"
    raise ValueError(message)


def table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    def row(values: tuple[str, ...]) -> str:
        return "| " + " | ".join(value.replace("|", "\\|").replace("\n", " ") for value in values) + " |"

    return "\n".join([row(headers), row(tuple("---" for _ in headers)), *(row(values) for values in rows)]) + "\n"


def package_map(root: Path) -> str:
    layers = {
        entry["path"]: entry.get("layer", "")
        for entry in tomllib.loads((root / "tach.toml").read_text()).get("modules", [])
    }
    rows = []
    for path in sorted((root / "src/teatree").glob("*/__init__.py")):
        name = path.parent.name
        description = ast.get_docstring(ast.parse(path.read_text()))
        if not description:
            message = f"package has no summary: {path.relative_to(root)}"
            raise ValueError(message)
        rows.append((f"`src/teatree/{name}/`", layers.get(f"teatree.{name}", ""), description.splitlines()[0]))
    return table(("Package", "Layer", "Purpose"), rows)


def agent_catalogue(root: Path) -> str:
    rows = []
    for path in sorted((root / "agents").glob("*.md")):
        declaration = yaml.safe_load(path.read_text().split("---", 2)[1])
        rows.append(
            (
                f"`{declaration['name']}`",
                " ".join(declaration.get("description", "").split()),
                ", ".join(declaration.get("skills", [])),
            )
        )
    return table(("Agent", "Purpose", "Skills"), rows)


def lifecycle_states(root: Path) -> str:
    def choice_class(module: ast.Module, owner: ast.ClassDef, field: str) -> ast.ClassDef:
        for node in owner.body:
            if isinstance(node, ast.ClassDef) and node.name == field:
                return node

        reference = _assignment(owner, field)
        for local in module.body:
            if isinstance(local, ast.ClassDef) and isinstance(reference, ast.Name) and local.name == reference.id:
                return local
        for entry in module.body:
            if not isinstance(entry, ast.ImportFrom) or not entry.module or not entry.module.startswith("teatree."):
                continue
            for alias in entry.names:
                if not isinstance(reference, ast.Name) or (alias.asname or alias.name) != reference.id:
                    continue
                imported = _tree(root, f"src/{entry.module.replace('.', '/')}.py")
                for candidate in imported.body:
                    if isinstance(candidate, ast.ClassDef) and candidate.name == alias.name:
                        return candidate
        message = f"cannot read lifecycle choices for {owner.name}.{field}"
        raise ValueError(message)

    rows = []
    for model, field in (("Ticket", "State"), ("Worktree", "State"), ("PullRequest", "State"), ("Task", "Status")):
        module = _tree(root, f"src/teatree/core/models/{_snake(model)}.py")
        cls = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == model)
        for node in choice_class(module, cls, field).body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Tuple):
                value = ast.literal_eval(node.value)
                rows.append((model, str(value[0]), str(value[1])))
    return table(("Model", "State", "Label"), rows)


def _snake(value: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", value).lower()


def _shipped_defaults(root: Path) -> dict:
    return tomllib.loads((root / "src/teatree/config/defaults.toml").read_text())


def loop_roster(root: Path) -> str:
    return table(
        ("Loop", "Cadence seconds", "Purpose"),
        [
            (f"`{name}`", str(spec.get("delay_seconds", "")), spec.get("description", ""))
            for name, spec in _shipped_defaults(root).get("loops", {}).items()
        ],
    )


def _flatten(data: dict[str, ShippedValue]) -> dict[str, ShippedValue]:
    result = {}
    for key, value in data.items():
        if isinstance(value, dict) and key != "mr_reminder":
            result.update(_flatten(value))
        else:
            result[key] = value
    return result


def settings_reference(root: Path) -> str:
    values = _flatten(_shipped_defaults(root).get("teatree", {}))
    active = active_keys((root / "src/teatree/config/declared_keys.txt").read_text())
    comments = {}
    for line in (root / "src/teatree/config/defaults.toml").read_text().splitlines():
        if match := re.match(r"(\w+)\s*=.*? # (.+)$", line):
            comments[match[1]] = match[2]
    return table(
        ("Setting", "Shipped export default", "Accepted value and purpose"),
        [
            (
                f"`{key}`",
                f"`{json.dumps(values[key], ensure_ascii=False, sort_keys=True)}`" if key in values else "Not exported",
                comments.get(key, "Defined by the settings declaration"),
            )
            for key in sorted(active)
        ],
    ) + (
        "\n## Retired declarations\n\n"
        "`src/teatree/config/declared_keys.txt` records every retired key as a `RETIRED <key>` line, and"
        " `config_setting set` refuses each with its reason.\n"
    )


def command_front_doors(root: Path) -> str:
    module = _tree(root, "src/teatree/cli/__init__.py")
    names: set[str] = set()
    for node in module.body:
        if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if (
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "app"
        ):
            names.update(
                keyword.value.value
                for keyword in call.keywords
                if keyword.arg == "name"
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, str)
            )
        if (
            isinstance(call.func, ast.Call)
            and isinstance(call.func.func, ast.Attribute)
            and call.func.func.attr == "command"
        ):
            name = next(
                (
                    keyword.value.value
                    for keyword in call.func.keywords
                    if keyword.arg == "name" and isinstance(keyword.value, ast.Constant)
                ),
                "",
            )
            if not name and call.args and isinstance(call.args[0], ast.Attribute):
                name = call.args[0].attr.replace("_", "-")
            if isinstance(name, str) and name:
                names.add(name)
    project = tomllib.loads((root / "pyproject.toml").read_text()).get("project", {})
    names.update(name.removeprefix("t3-") for name in project.get("entry-points", {}).get("teatree.overlays", {}))
    return table(("Front door",), [(f"`t3 {name}`",) for name in sorted(names)])


def hook_gates(root: Path) -> str:
    rows = []
    handlers = _assignment(_tree(root, "hooks/scripts/hook_router.py"), "_HANDLERS")
    if not isinstance(handlers, ast.Dict):
        message = "hook handler registry is not a dictionary"
        raise TypeError(message)
    for key, value in zip(handlers.keys, handlers.values, strict=True):
        if isinstance(key, ast.Constant) and isinstance(value, ast.List):
            rows.extend((str(key.value), f"`{ast.unparse(handler)}`") for handler in value.elts)
    policy = _tree(root, "src/teatree/hooks/gate_escape.py")
    policies = []
    for name in ("_NEVER", "_HUMAN_ONLY", "_AUDITED"):
        value = _assignment(policy, name)
        if isinstance(value, ast.Call) and value.args:
            policies.extend(
                (f"`{gate}`", name.removeprefix("_").lower()) for gate in sorted(ast.literal_eval(value.args[0]))
            )
    return (
        "## Hook handlers\n\n"
        + table(("Event", "Handler"), rows)
        + "\n## Gate policies\n\n"
        + table(("Gate", "Policy"), policies)
    )


def mcp_tools(root: Path) -> str:
    def write_tools(module: ast.Module, name: str) -> list[ast.Call]:
        tools = _assignment(module, name)
        if not isinstance(tools, ast.Tuple):
            return []
        imported = {
            alias.asname or alias.name: node.module
            for node in module.body
            if isinstance(node, ast.ImportFrom) and node.module
            for alias in node.names
        }
        calls = [call for call in tools.elts if isinstance(call, ast.Call)]
        for spliced in tools.elts:
            if isinstance(spliced, ast.Starred) and isinstance(spliced.value, ast.Name):
                source = f"src/{imported[spliced.value.id].replace('.', '/')}.py"
                calls += write_tools(_tree(root, source), spliced.value.id)
        return calls

    rows = set()
    module = _tree(root, "src/teatree/mcp/server.py")
    for declaration, availability in (("_READ_TOOLS", "read"), ("_NETWORK_READ_TOOLS", "HTTPS read")):
        reads = _assignment(module, declaration)
        if isinstance(reads, ast.Dict):
            rows.update((str(key.value), "core", availability) for key in reads.keys if isinstance(key, ast.Constant))
    rows.update(
        (str(call.args[0].value), "core", ast.unparse(call.args[2]).removeprefix("_").lower())
        for call in write_tools(_tree(root, "src/teatree/mcp/write_tools.py"), "_TOOLS")
        if isinstance(call.args[0], ast.Constant)
    )
    paths = [*(root / "src/teatree/mcp").glob("services_*.py"), root / "src/teatree/mcp/agent_mailbox.py"]
    for path in sorted(paths):
        group = path.stem.removeprefix("services_")
        parsed = ast.parse(path.read_text())
        prefixes = {
            str(node.args[-1].value)
            for node in ast.walk(parsed)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_register"
            and node.args
            and isinstance(node.args[-1], ast.Constant)
        }
        for node in ast.walk(parsed):
            if (
                not isinstance(node, ast.Call)
                or not isinstance(node.func, ast.Attribute)
                or node.func.attr != "add_tool"
            ):
                continue
            for keyword in node.keywords:
                if keyword.arg != "name":
                    continue
                name = keyword.value
                if isinstance(name, ast.Constant):
                    rows.add((str(name.value), group, "optional"))
                elif isinstance(name, ast.JoinedStr):
                    suffix = "".join(str(value.value) for value in name.values if isinstance(value, ast.Constant))
                    rows.update((prefix + suffix, prefix, "optional") for prefix in prefixes)
    return table(
        ("Tool", "Built-in group", "Availability"), [(f"`{name}`", group, mode) for name, group, mode in sorted(rows)]
    )


def toolchain(root: Path) -> str:
    data = tomllib.loads((root / "pyproject.toml").read_text())
    version = data["project"]["requires-python"]
    floor = data["tool"]["coverage"]["report"]["fail_under"]
    return f"Python requirement: `{version}`. Required test coverage: {floor}%.\n"
