"""The source-derived documentation inventories and the generated blocks other pages carry: one list, two readers."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import doc_inventory_sources as sources

from teatree.quality.docs_map import MAP_PATH, load_map


@dataclass(frozen=True)
class Inventory:
    slug: str
    title: str
    render: Callable[[Path], str]
    source_pattern: str
    whole_file: bool = True
    canonical: str = ""

    @property
    def path(self) -> str:
        return f"docs/generated/{self.slug}.md"

    def document(self, root: Path) -> str:
        if self.canonical:
            if self.canonical.startswith("docs/"):
                target = "../" + self.canonical.removeprefix("docs/")
            else:
                config = (root / "mkdocs.yml").read_text(encoding="utf-8")
                match = re.search(r"(?m)^repo_url:\s*(\S+)", config)
                if match is None:
                    message = "missing canonical repository URL"
                    raise ValueError(message)
                target = match[1].rstrip("/") + "/blob/main/" + self.canonical
            return (
                f"# {self.title}\n\nThe complete source-derived catalogue is in [the canonical reference]({target}).\n"
            )
        return f"# {self.title}\n\nGenerated from shipped source declarations.\n\n{self.render(root)}"


def _request_capture_disclosure(root: Path) -> str:
    [line] = [
        line
        for path in (root / "skills").glob("*/SKILL.md")
        for line in re.findall(
            r"^<!-- SOURCE: request-capture-disclosure -->\n(.+)$", path.read_text(encoding="utf-8"), re.MULTILINE
        )
    ]
    return line


INVENTORIES = (
    Inventory("package-map", "Package map", sources.package_map, r"^(src/teatree/[^/]+/__init__\.py|tach\.toml)$"),
    Inventory("agent-roster", "Agent roster", sources.agent_catalogue, r"^agents/.*\.md$"),
    Inventory(
        "lifecycle-states",
        "Lifecycle states",
        sources.lifecycle_states,
        r"^src/teatree/core/(?:models|modelkit)/.*\.py$",
    ),
    Inventory("loop-roster", "Loop roster", sources.loop_roster, r"^src/teatree/(loops/|config/defaults\.toml)"),
    Inventory(
        "settings-reference",
        "Settings reference",
        sources.settings_reference,
        r"^src/teatree/config/",
        canonical="docs/blueprint/configuration.md#generated-settings-reference",
    ),
    Inventory(
        "command-front-doors",
        "Command front doors",
        sources.command_front_doors,
        r"^(src/teatree/cli/|pyproject\.toml)",
    ),
    Inventory(
        "hook-gates",
        "Hook and gate catalogue",
        sources.hook_gates,
        r"^(hooks/|src/teatree/hooks/gate_escape\.py)",
        canonical="hooks/CLAUDE.md#generated-hook-catalogue",
    ),
    Inventory("mcp-tools", "Built-in tool catalogue", sources.mcp_tools, r"^src/teatree/mcp/"),
    Inventory("toolchain", "Toolchain", sources.toolchain, r"^pyproject\.toml$", whole_file=False),
    Inventory(
        "request-capture-disclosure",
        "Request capture disclosure",
        _request_capture_disclosure,
        r"^skills/[^/]+/SKILL\.md$",
        whole_file=False,
    ),
)
SOURCE_PATTERN = "|".join(f"(?:{inventory.source_pattern})" for inventory in INVENTORIES)
_BLOCK = re.compile(r"<!-- BEGIN GENERATED: ([\w-]+) -->\n(.*?)<!-- END GENERATED: \1 -->", re.DOTALL)


def fragments(root: Path) -> dict[str, str]:
    rendered = {inventory.slug: inventory.render(root).rstrip() + "\n" for inventory in INVENTORIES}
    for diagram in (root / "docs/generated/diagrams").glob("*-lifecycle.md"):
        for match in _BLOCK.finditer(diagram.read_text(encoding="utf-8")):
            rendered[match[1]] = match[2]
    if (root / MAP_PATH).is_file():
        rows = [
            (f"[{page.path.rsplit('/', 1)[-1]}]({page.path.removeprefix('docs/')})", page.summary)
            for page in load_map(root).pages
            if page.path.startswith("docs/blueprint/")
        ]
        rendered["appendix-roster"] = sources.table(("Appendix", "Purpose"), rows)
    return rendered


def rendered_outputs(root: Path) -> dict[str, str]:
    blocks = fragments(root)
    output = {inventory.path: inventory.document(root) for inventory in INVENTORIES if inventory.whole_file}
    mapping = load_map(root) if (root / MAP_PATH).is_file() else None
    consumers = {root / inventory.canonical.split("#")[0] for inventory in INVENTORIES if inventory.canonical}
    if mapping:
        consumers.update(path for pattern in mapping.corpus for path in root.glob(pattern) if path.is_file())
        consumers.update(root / page.path for page in mapping.pages)
    for path in sorted(consumers):
        text = path.read_text(encoding="utf-8")
        matches = list(_BLOCK.finditer(text))
        if text.count("<!-- BEGIN GENERATED:") != len(matches) or text.count("<!-- END GENERATED:") != len(matches):
            message = f"unpaired generated marker: {path.relative_to(root)}"
            raise ValueError(message)
        if not matches:
            continue
        slugs = [match[1] for match in matches]
        if len(slugs) != len(set(slugs)):
            message = f"duplicate generated fragment: {path.relative_to(root)}"
            raise ValueError(message)
        unknown = set(slugs) - blocks.keys()
        if unknown:
            message = f"unknown generated fragments in {path.relative_to(root)}: {sorted(unknown)}"
            raise ValueError(message)
        output[path.relative_to(root).as_posix()] = _BLOCK.sub(
            lambda match: f"<!-- BEGIN GENERATED: {match[1]} -->\n{blocks[match[1]]}<!-- END GENERATED: {match[1]} -->",
            text,
        )
    for inventory in INVENTORIES:
        if inventory.canonical:
            name = inventory.canonical.split("#")[0]
            if name not in output or f"<!-- BEGIN GENERATED: {inventory.slug} -->" not in output[name]:
                message = f"missing canonical inventory block {inventory.slug}: {name}"
                raise ValueError(message)
    for page in mapping.pages if mapping else ():
        actual = (root / page.path).read_text(encoding="utf-8")
        for slug in page.generated:
            if slug not in blocks or actual.count(f"<!-- BEGIN GENERATED: {slug} -->") != 1:
                message = f"missing or unknown generated fragment {slug}: {page.path}"
                raise ValueError(message)
    return output
