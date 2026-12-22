import argparse
import re
import time
import tomllib
from collections.abc import Mapping
from pathlib import Path

import yaml

from teatree.quality.docs_history import stale_pages
from teatree.quality.docs_map import (
    CHECK_RULES,
    MAP_PATH,
    DocsMap,
    Finding,
    check_map,
    corpus_paths,
    load_map,
    tracked_paths,
)
from teatree.quality.docs_refs import ReferenceIndex, check_github_anchors, check_links, check_references

SHIPPED_ROOT = Path(__file__).resolve().parents[2]

_TABLE_WRAP = re.compile(r" *│\n│ *")
_GIT_CONFIG_KEY = re.compile(r'^\w*CONFIG_KEY\s*=\s*"([\w.]+)"', re.MULTILINE)


def check_facts(root: Path, path: str, text: str) -> list[Finding]:
    config = tomllib.loads((root / "pyproject.toml").read_text())
    floor = str(config["tool"]["coverage"]["report"]["fail_under"])
    python = re.search(r"\d+\.\d+", config["project"]["requires-python"])
    findings = [
        Finding(path, "facts", f"coverage floor is {floor}%, found {match[1]}%")
        for match in re.finditer(r"(?:>=|>|≥)\s*(\d+)%\s*(?:branch\s+|test\s+)?coverage", text)
        if match[1] != floor
    ]
    if python:
        findings.extend(
            Finding(path, "facts", f"Python floor differs from {python[0]}")
            for version in re.findall(r"Python (\d+\.\d+)\+", text)
            if version != python[0]
        )
    return findings


def check_settings(path: str, text: str, known: frozenset[str]) -> list[Finding]:
    keys = set(re.findall(r"(?<![\w./])(?:UserSettings|settings)\.([a-z][a-z0-9_]*)", text))
    files = {"py", "json", "template"}
    return [Finding(path, "settings_keys", f"unknown settings key: {key}") for key in sorted(keys - known - files)]


type CommandRegistry = tuple[set[str], set[str], Mapping[str, frozenset[str] | None]]


def command_registry() -> CommandRegistry:
    from teatree.cli import app, register_overlay_commands
    from teatree.cli_reference import command_groups, command_options, command_paths

    register_overlay_commands(allowlist={"t3-teatree"})
    return command_paths(app), command_groups(app), command_options(app)


def git_config_keys(root: Path, tracked: frozenset[str]) -> frozenset[str]:
    """The git settings the code declares: dotted names a page may cite that are no module."""
    return frozenset(
        key
        for path in tracked
        if path.startswith("src/teatree/") and path.endswith(".py") and (root / path).is_file()
        for key in _GIT_CONFIG_KEY.findall((root / path).read_text(encoding="utf-8"))
    )


def check_commands(path: str, text: str, registry: CommandRegistry) -> list[Finding]:
    """Every command *text* cites must exist; one that a help table wraps over two rows is read whole."""
    from teatree.eval.skill_command_validity import (
        ALLOWED_NON_RESOLVING,
        citation_resolves,
        iter_backticked_t3_commands,
        iter_fenced_t3_commands,
    )

    unwrapped = _TABLE_WRAP.sub(" ", text)
    commands = (*iter_backticked_t3_commands(unwrapped), *iter_fenced_t3_commands(text))
    return [
        Finding(path, "commands", f"unknown command: {command}")
        for command in commands
        if command not in ALLOWED_NON_RESOLVING and citation_resolves(command, *registry) is False
    ]


def check_rule_set(mapping: DocsMap) -> list[Finding]:
    missing = sorted(CHECK_RULES - mapping.rules)
    if not missing:
        return []
    return [
        Finding(
            MAP_PATH, "rules", f"the shipped map must enable every documentation rule; missing: {', '.join(missing)}"
        )
    ]


def check_tree(
    root: Path,
    *,
    only_map: bool = False,
    only_facts: bool = False,
    require_all_rules: bool = False,
    pages: frozenset[str] = frozenset(),
) -> list[Finding]:
    mapping = load_map(root)
    rules = {"map", "coverage"} if only_map else {"facts"} if only_facts else mapping.rules
    tracked = tracked_paths(root, use_index=True)
    findings = [finding for finding in check_map(mapping, tracked) if finding.rule in rules]
    if require_all_rules:
        findings.extend(check_rule_set(mapping))
    index = ReferenceIndex(root, tracked=tracked)
    ledger = root / "src/teatree/quality/known_unresolved_refs.yaml"
    allowed = yaml.safe_load(ledger.read_text()).get("charter", {}) if ledger.is_file() else {}
    config_keys = git_config_keys(root, tracked) if "symbols" in rules else frozenset()
    known = (
        frozenset((root / "src/teatree/config/declared_keys.txt").read_text().splitlines())
        if "settings_keys" in rules
        else frozenset()
    )
    registry = command_registry() if "commands" in rules else None
    anchor_cache: dict[Path, frozenset[str]] = {}
    github_anchor_cache: dict[Path, frozenset[str]] = {}
    for item in corpus_paths(root, mapping):
        path, text = item.relative_to(root).as_posix(), item.read_text(encoding="utf-8")
        if pages and path not in pages:
            continue
        if rules & {"symbols", "line_numbers"}:
            findings.extend(
                finding
                for finding in check_references(path, text, index, config_keys.union(allowed.get(path, [])))
                if finding.rule in rules
            )
        if "links" in rules:
            findings.extend(check_links(path, text, root, anchor_cache=anchor_cache))
            findings.extend(check_github_anchors(path, text, root, anchor_cache=github_anchor_cache))
        if "settings_keys" in rules:
            findings.extend(check_settings(path, text, known))
        if registry:
            findings.extend(check_commands(path, text, registry))
        if "facts" in rules:
            findings.extend(check_facts(root, path, text))
    return [finding for finding in findings if not pages or finding.path in pages]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--map", action="store_true")
    parser.add_argument("--facts", action="store_true")
    parser.add_argument("--timings", action="store_true")
    parser.add_argument("--advisory-staleness", action="store_true")
    parser.add_argument("pages", nargs="*", help="check only these pages, as paths relative to the root")
    args = parser.parse_args()
    started = time.monotonic()
    try:
        if args.advisory_staleness:
            for stale in stale_pages(args.root):
                print(f"Possibly stale: {stale.page.path} ({stale.changed_lines} changed lines; {stale.reason})")
            return 0
        if not (args.root / MAP_PATH).is_file():
            print(f"Missing documentation map: {MAP_PATH}")
            return 1
        findings = check_tree(
            args.root,
            only_map=args.map,
            only_facts=args.facts,
            require_all_rules=args.root.resolve() == SHIPPED_ROOT and not args.pages,
            pages=frozenset(args.pages),
        )
    except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        print(
            f"Documentation history unknown: {exc}" if args.advisory_staleness else f"Documentation check failed: {exc}"
        )
        return 0 if args.advisory_staleness else 1
    for finding in findings:
        print(finding)
    if args.timings:
        print(f"Documentation checks: {time.monotonic() - started:.3f}s")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
