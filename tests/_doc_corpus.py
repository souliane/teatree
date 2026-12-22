import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_STUB = re.compile(r"<!-- detail:([\w-]+) -->.*\]\((blueprint/[^)#]+)#([^)]+)\)\.")
_HEADING = re.compile(r'^### <a id="([\w-]+)"></a>.+$')
_ATX_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+|$)")
_SETEXT_HEADING = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
_FENCE_START = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _heading_at(lines: list[str], index: int) -> bool:
    line = lines[index]
    return bool(
        _ATX_HEADING.match(line)
        or (
            line.strip()
            and not line.startswith(("    ", "\t"))
            and index + 1 < len(lines)
            and _SETEXT_HEADING.fullmatch(lines[index + 1].rstrip("\r\n"))
        )
    )


def _details(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    anchor = ""
    body: list[str] = []
    fence = ""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for index, line in enumerate(lines):
        if fence:
            if re.fullmatch(rf" {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*", line.rstrip("\r\n")):
                fence = ""
        elif opening := _FENCE_START.match(line):
            fence = opening[1]
        elif _heading_at(lines, index):
            if anchor:
                result[anchor] = "".join(body).strip("\r\n")
            heading = _HEADING.fullmatch(line.rstrip("\r\n"))
            anchor = heading[1] if heading else ""
            body = []
            continue
        if anchor:
            body.append(line)
    if anchor:
        result[anchor] = "".join(body).strip("\r\n")
    return result


def blueprint_corpus(root: Path = _ROOT) -> str:
    """The charter plus every docs/blueprint page: the charter and the detail it points to."""
    paths = [root / "docs/BLUEPRINT.md", *sorted((root / "docs/blueprint").glob("*.md"))]
    return "\n\n".join(path.read_text(encoding="utf-8") for path in paths)


def charter_text(root: Path = _ROOT) -> str:
    pages: dict[str, dict[str, str]] = {}
    lines: list[str] = []
    for line in (root / "docs/BLUEPRINT.md").read_text(encoding="utf-8").splitlines(keepends=True):
        stub = _STUB.search(line)
        if not stub:
            lines.append(line)
            continue
        if stub[1] != stub[3]:
            message = f"detail stub identity differs from its target: {stub[1]}"
            raise ValueError(message)
        if stub[2] not in pages:
            pages[stub[2]] = _details(root / "docs" / stub[2])
        detail = pages[stub[2]][stub[1]]
        lines.append(detail + ("\n" if line.endswith("\n") else ""))
    return "".join(lines)
