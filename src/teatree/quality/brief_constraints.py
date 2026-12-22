"""Turn common plain-word plan limits into diff checks with explicit failures."""

import ast
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from teatree.quality.changed_set import ChangedSet, ChangeEntry, is_migration

ConstraintKind = Literal["no_migration", "no_setting", "no_public_name", "unchanged_file"]


@dataclass(frozen=True, slots=True)
class BriefConstraint:
    kind: ConstraintKind
    target: str
    source: str
    allowed_settings: frozenset[str] = frozenset()
    allow_frozen_seed: bool = False


@dataclass(frozen=True, slots=True)
class ConstraintViolation:
    kind: ConstraintKind
    target: str
    detail: str


_NEGATIVE = re.compile(r"\b(?:no|do\s+not|don't|must\s+not|without)\b([^.;:\n]{0,120})", re.IGNORECASE)
_POSITIVE_QUOTA = re.compile(r"^(?:(?:exactly|at\s+least|at\s+most)\s+)?(?:one|[1-9]\d*)\b", re.IGNORECASE)
_MEMBER_ROW = re.compile(r"^[ \t]*(?:[-*][ \t]+)?M\d+[ \t]+#(?P<number>\d+)\b[^\n]*$", re.MULTILINE)
_EXAMPLE_GROUP = re.compile(r"\b(?:closed\s+grammar|for\s+example|e\.g\.|such\s+as)\s*\([^()\n]*\)", re.IGNORECASE)
_BLOCK_QUOTE = re.compile(r"^[ \t]*>[^\n]*$", re.MULTILINE)
_EXAMPLE_HEADING = re.compile(
    r"^[ \t]{0,3}(?:for\s+)?(?:examples?|illustrations?)(?:\s+[^:\n]+)?:[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|(?<!\w)\'[^\'\n]*\'|\u2018[^\u2019\n]*\u2019')
_ATTRIBUTED = re.compile(
    r"\b(?:another|other|external)\s+(?:issue|pull\s+request|pr|mr)\b[^.;\n]{0,100}?"
    r"\b(?:says?|said|states?|asks?|quotes?)\b[^.;\n]*",
    re.IGNORECASE,
)
_NUMBERED_ATTRIBUTED = re.compile(
    r"\b(?P<kind>issue|pull\s+request|pr|mr)\s*#(?P<number>\d+)\b[^.;\n]{0,100}?"
    r"\b(?:says?|said|states?|asks?|quotes?)\b[^.;\n]*",
    re.IGNORECASE,
)
_ANOTHER_REQUIRES = re.compile(
    r"\b(?:another|other|external)\s+(?:issue|pull\s+request|pr|mr)\b[^.;\n]{0,100}?"
    r"\brequires?\b[^.;\n]*",
    re.IGNORECASE,
)
_PATH = r"([\w./-]+\.(?:py|md|toml|yaml|yml|json|cfg|ini))"
_KEEP = re.compile(rf"\b(?:keep|leave)\s+{_PATH}\s+unchanged\b", re.IGNORECASE)
_STAYS = re.compile(rf"\b{_PATH}\s+(?:stays?|must\s+remain)\s+unchanged\b", re.IGNORECASE)
_DO_NOT_TOUCH = re.compile(rf"\b(?:do\s+not|don't)\s+(?:change|touch|edit)\s+{_PATH}\b", re.IGNORECASE)
_ALLOWED_SETTINGS = re.compile(
    r"^Allowed setting additions: ([A-Za-z_]\w*\.[A-Za-z_]\w*(?:,[ \t]*[A-Za-z_]\w*\.[A-Za-z_]\w*)*)[ \t]*$",
    re.MULTILINE,
)


_CLAUSE_SEPARATOR = re.compile(r",\s*|\s+(?:and|or)\s+")
_BANNED_TOPICS: tuple[tuple[ConstraintKind, str], ...] = (
    ("no_migration", r"\bmigrations?\b"),
    ("no_setting", r"\bsettings?\b"),
    ("no_public_name", r"\bpublic\s+(?:names?|api|symbols?)\b"),
)
_FROZEN_SEED = re.compile(
    r"(?:[-*]\s+)?(?:"
    r"(?:add|update|extend)\s+(?:the\s+)?frozen\s+initial\s+seed"
    r"(?:\s+for\s+(?:a|the)\s+[a-z][\w-]*\s+loop)?"
    r"|add\s+(?:the\s+)?[a-z][\w-]*\s+loop\s+last\s+in\s+shipped\s+defaults"
    r"\s+and\s+(?:the\s+)?frozen\s+initial\s+seed"
    r")"
    r"(?:,\s+following\s+the\s+existing\s+[\w-]+\s+precedent)?"
    r"(?:,\s+with\s+a\s+[1-9]\d*-second\s+row\s+and\s+off-preset\s+false\s+entry)?",
    re.IGNORECASE,
)
_SEED_NAME = re.compile(r"\bfrozen\s+initial\s+seed\b", re.IGNORECASE)
_SEED_RESTRICTION = re.compile(
    r"\?|\b(?:if|when|unless|until|after|before|pending|provided|approval|permission|"
    r"forbidden|prohibited|disallowed|authorization|consent|requires?|unchanged|conditional|"
    r"not|never|cannot|can't|should|could|might)\b",
    re.IGNORECASE,
)
_FIRST_MIGRATION = re.compile(r"(?:^|/)migrations/0001_[^/]+\.py$")
_SEED_TABLES = frozenset({"_LOOP_ROWS", "_MODE_ROWS"})


def _banned_kinds(scope: str) -> set[ConstraintKind]:
    if scope.lstrip().startswith("forget to "):
        return set()
    scope = re.sub(r"(?<![\w-])--settings(?=\s|=|$)", "", scope)
    before_unless, separator, after_unless = scope.partition(" unless ")
    clauses = _CLAUSE_SEPARATOR.split(before_unless)
    conditional = clauses[-1] if separator else ""
    banned_clauses = [
        clause for index, clause in enumerate(clauses) if index == 0 or not _POSITIVE_QUOTA.match(clause.strip())
    ]
    banned = {
        kind
        for kind, pattern in _BANNED_TOPICS
        if any(re.search(pattern, clause) for clause in banned_clauses) and not re.search(pattern, conditional)
    }
    for later in _NEGATIVE.finditer(after_unless):
        banned |= _banned_kinds(later.group(1))
    return banned


def _allows_frozen_seed(text: str) -> bool:
    if any(
        _SEED_NAME.search(match.group())
        for clause in re.split(r"[,.;\n]", text)
        for match in _NEGATIVE.finditer(clause)
    ):
        return False
    clauses = re.split(r"[.;\n]", text)
    if any(_SEED_NAME.search(clause) and _SEED_RESTRICTION.search(clause) for clause in clauses):
        return False
    return any(_FROZEN_SEED.fullmatch(clause.strip()) is not None for clause in clauses)


@dataclass(frozen=True, slots=True)
class _BriefSource:
    text: str
    own_issue_number: str

    def _literal_text(self) -> str:
        from teatree.quality.brief_source import LiteralSource

        return LiteralSource(self.text).mask()

    def _foreign_paragraphs(self, text: str, pattern: re.Pattern[str]) -> str:
        result: list[str] = []
        cursor = 0
        for match in pattern.finditer(text):
            if match.start() < cursor:
                continue
            if (
                pattern is _NUMBERED_ATTRIBUTED
                and self.own_issue_number
                and match.group("kind").lower() == "issue"
                and match.group("number") == self.own_issue_number
            ):
                continue
            start = match.end()
            if pattern is _EXAMPLE_HEADING or match.group().rstrip().endswith(":"):
                start += len(text[start:]) - len(text[start:].lstrip())
            boundary = re.search(r"\n[ \t]*\n", text[start:])
            end = start + boundary.start() if boundary is not None else len(text)
            result.extend((text[cursor : match.start()], "[non-authority]"))
            cursor = end
        result.append(text[cursor:])
        return "".join(result)

    def owned(self, *, mask: bool) -> str:
        marker = "[non-authority]" if mask else ""
        text = self._literal_text() if mask else self.text
        text = _MEMBER_ROW.sub(
            lambda match: (
                match.group() if not self.own_issue_number or match.group("number") == self.own_issue_number else ""
            ),
            text,
        )
        if mask:
            for pattern in (_ATTRIBUTED, _NUMBERED_ATTRIBUTED, _ANOTHER_REQUIRES, _BLOCK_QUOTE, _EXAMPLE_HEADING):
                text = self._foreign_paragraphs(text, pattern)
        text = _EXAMPLE_GROUP.sub(marker, text)
        text = _BLOCK_QUOTE.sub("", text)
        text = _ATTRIBUTED.sub(marker, text)
        text = _NUMBERED_ATTRIBUTED.sub(
            lambda match: (
                match.group()
                if not self.own_issue_number
                or (match.group("kind").lower() == "issue" and match.group("number") == self.own_issue_number)
                else marker
            ),
            text,
        )
        text = _ANOTHER_REQUIRES.sub(marker, text)
        quote_marker = marker if mask else "."
        return _QUOTED.sub(
            lambda match: match.group()[1:-1] if re.fullmatch(r"[\w./-]+", match.group()[1:-1]) else quote_marker,
            text,
        )


def extract_constraints(text: str, *, own_issue_number: str = "") -> tuple[BriefConstraint, ...]:
    source = _BriefSource(text, own_issue_number)
    allow_frozen_seed = _allows_frozen_seed(source.owned(mask=True))
    text = source.owned(mask=False)
    allowed_settings = frozenset(
        name.strip() for match in _ALLOWED_SETTINGS.finditer(text) for name in match.group(1).split(",")
    )
    found: dict[tuple[ConstraintKind, str], BriefConstraint] = {}
    for match in _NEGATIVE.finditer(text):
        for kind in _banned_kinds(match.group(1).lower()):
            found[kind, ""] = BriefConstraint(
                kind,
                "",
                match.group(0).strip(),
                allowed_settings if kind == "no_setting" else frozenset(),
                allow_frozen_seed=kind == "no_migration" and allow_frozen_seed,
            )
    for pattern in (_KEEP, _STAYS, _DO_NOT_TOUCH):
        for match in pattern.finditer(text):
            target = match.group(1).removeprefix("./")
            found["unchanged_file", target] = BriefConstraint("unchanged_file", target, match.group(0))
    return tuple(found[key] for key in sorted(found))


def _public_names(source: str) -> set[str]:
    tree = ast.parse(source)
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return {name for name in names if not name.startswith("_")}


def _setting_fields(source: str) -> set[str]:
    tree = ast.parse(source)
    fields = {
        f"{node.name}.{field.target.id}"
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name.lower().endswith("settings")
        for field in node.body
        if isinstance(field, ast.AnnAssign) and isinstance(field.target, ast.Name)
    }
    registries = {"REGISTRY_SETTINGS", "COLD_SETTINGS", "COLD_HOOK_SETTINGS", "OVERLAY_OVERRIDABLE_SETTINGS"}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [target.id for target in node.targets if isinstance(target, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            value = node.value
        else:
            continue
        if isinstance(value, ast.Dict):
            for target in targets:
                if target in registries:
                    fields.update(
                        f"{target}.{key.value}"
                        for key in value.keys
                        if isinstance(key, ast.Constant) and isinstance(key.value, str)
                    )
    return fields


def _source_violation(
    constraint: BriefConstraint,
    changed: ChangedSet,
    before: Mapping[str, str],
    after: Mapping[str, str],
) -> ConstraintViolation | None:
    paths = sorted(
        {
            entry.path
            for entry in changed.entries
            if entry.path.startswith("src/teatree/") and entry.path.endswith(".py")
        }
    )
    for path in paths:
        old = before.get(path)
        new = after.get(path)
        if old is None or new is None:
            return ConstraintViolation(constraint.kind, path, f"source unavailable for {path}; constraint unverified")
        try:
            old_names = _setting_fields(old) if constraint.kind == "no_setting" else _public_names(old)
            new_names = _setting_fields(new) if constraint.kind == "no_setting" else _public_names(new)
        except SyntaxError:
            return ConstraintViolation(
                constraint.kind, path, f"source could not be parsed for {path}; constraint unverified"
            )
        added = sorted(new_names - old_names - constraint.allowed_settings)
        if added:
            return ConstraintViolation(constraint.kind, path, f"{path} adds {', '.join(added)}")
    return None


def _seed_expressions(value: ast.expr) -> str | None:
    if not isinstance(value, ast.Tuple | ast.List):
        return None
    expressions = []
    for index, row in enumerate(value.elts):
        if not isinstance(row, ast.Dict):
            return None
        for key, item in zip(row.keys, row.values, strict=True):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                return None
            try:
                ast.literal_eval(item)
            except (ValueError, TypeError):
                expressions.append((index, key.value, ast.dump(item, include_attributes=False)))
    return repr(expressions)


def _without_seed_literals(source: str) -> str | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    found = False
    for node in tree.body:
        if (
            not isinstance(node, ast.Assign)
            or len(node.targets) != 1
            or not isinstance(node.targets[0], ast.Name)
            or node.targets[0].id not in _SEED_TABLES
        ):
            continue
        signature = _seed_expressions(node.value)
        if signature is None:
            return None
        node.value = ast.Constant(value=signature)
        found = True
    return ast.dump(tree, include_attributes=False) if found else None


def _allowed_seed_change(
    constraint: BriefConstraint, entry: ChangeEntry, before: Mapping[str, str], after: Mapping[str, str]
) -> bool:
    if not constraint.allow_frozen_seed or entry.status != "M" or not _FIRST_MIGRATION.search(entry.path):
        return False
    old, new = before.get(entry.path), after.get(entry.path)
    if old is None or new is None:
        return False
    original = _without_seed_literals(old)
    return original is not None and original == _without_seed_literals(new)


def check_constraints(
    constraints: tuple[BriefConstraint, ...],
    changed: ChangedSet,
    *,
    before: Mapping[str, str],
    after: Mapping[str, str],
) -> tuple[ConstraintViolation, ...]:
    paths = {entry.path for entry in changed.entries}
    violations: list[ConstraintViolation] = []
    for constraint in constraints:
        if constraint.kind == "no_migration":
            migrations = sorted(
                entry.path
                for entry in changed.entries
                if is_migration(entry.path) and not _allowed_seed_change(constraint, entry, before, after)
            )
            if migrations:
                violations.append(
                    ConstraintViolation(constraint.kind, migrations[0], f"migration changed: {migrations[0]}")
                )
        elif constraint.kind == "unchanged_file":
            if constraint.target in paths:
                violations.append(
                    ConstraintViolation(constraint.kind, constraint.target, f"required unchanged: {constraint.target}")
                )
        elif violation := _source_violation(constraint, changed, before, after):
            violations.append(violation)
    return tuple(violations)
