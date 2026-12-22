"""Masked prose rename: ``teatree`` reads "the factory" in prose and stays as it is in code, links, anchors and URLs.

A line is split into masked spans (inline code, link targets, reference definitions, heading anchors, URLs, HTML
comments and tags) and prose. Fenced blocks, generated blocks (``<!-- BEGIN ... -->`` to ``<!-- END ... -->``),
headings (their anchors are link targets) and a leading frontmatter block are skipped whole. Only prose is rewritten.
The first mention of a file reads "the factory". An article or quantifier before the word stays and takes
"factory" ("a teatree gate" reads "a factory gate", "no teatree hook" reads "no factory hook"); "core teatree" reads
"the factory core"; "upstream teatree" names the upstream project and stays. A bare ``t3`` is never rewritten: it
is reported, because the same word names the command in running prose.

    uv run python scripts/docs/rename_prose.py            # report only
    uv run python scripts/docs/rename_prose.py --write    # rewrite the corpus
"""

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORPUS_GLOBS = ("README.md", "AGENTS.md", "OPERATING.md", "docs/*.md", "docs/blueprint/*.md")
GENERATED = frozenset({"docs/skills-and-loops.md"})

_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_GENERATED_START = re.compile(r"<!--\s*BEGIN\b")
_GENERATED_END = re.compile(r"<!--\s*END\b")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s")
_MASKED = re.compile(
    r"`[^`\n]*`|\]\([^)\n]*\)|^\[[^\]\n]+\]:\s*\S+|\{#[^}\n]*\}|https?://\S+|<!--.*?-->|<[A-Za-z/][^>\n]*>"
)
_TEATREE = re.compile(
    r"(?<![\w./@-])(?:(?P<lead>[Tt]he|[Aa]n?|[Ii]ts|[Ee]very|[Ee]ach|[Nn]o|[Aa]ny|[Tt]wo|[Oo]ur|[Oo]ne|[Bb]oth|[Cc]ore|[Uu]pstream)\s+)?(?P<word>[Tt]ea[Tt]ree)(?P<possessive>'s)?(?![\w./-])"
)
_BARE_T3 = re.compile(r"(?<![\w./@-])t3(?![\w./:@-])")
_SENTENCE_START = re.compile(
    r"^(?:\s*(?:[#>*+-]+\s+|\d+\.\s+|\|\s*))*\s*(?:\*\*|__)?$|[.!?](?:\*\*|__)?\s+(?:\*\*|__)?$"
)


@dataclass(frozen=True)
class Unresolved:
    line: int
    text: str


def _prose_spans(line: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    position = 0
    for masked in _MASKED.finditer(line):
        spans.append((position, masked.start()))
        position = masked.end()
    spans.append((position, len(line)))
    return spans


def _replacement(match: re.Match[str], before: str) -> str:
    lead = match.group("lead") or ""
    possessive = match.group("possessive") or ""
    if lead.lower() == "upstream":
        return match.group(0)
    name = "factory"
    if lead and lead.lower() != "core":
        return f"{lead} {name}{possessive}"
    phrase = f"the {name} core" if lead else f"the {name}"
    if _SENTENCE_START.search(before):
        phrase = phrase[0].upper() + phrase[1:]
    return f"{phrase}{possessive}"


def _rewrite_line(line: str) -> str:
    pieces: list[str] = []
    cursor = 0
    for start, end in _prose_spans(line):
        pieces.append(line[cursor:start])
        prose = line[start:end]
        rebuilt: list[str] = []
        last = 0
        for match in _TEATREE.finditer(prose):
            rebuilt.extend((prose[last : match.start()], _replacement(match, line[:start] + prose[: match.start()])))
            last = match.end()
        rebuilt.append(prose[last:])
        pieces.append("".join(rebuilt))
        cursor = end
    pieces.append(line[cursor:])
    return "".join(pieces)


def rewrite(text: str) -> tuple[str, list[Unresolved]]:
    lines = text.split("\n")
    unresolved: list[Unresolved] = []
    in_fence = False
    in_generated = False
    in_frontmatter = bool(lines) and lines[0].strip() == "---"
    out: list[str] = []
    for number, line in enumerate(lines, start=1):
        if in_frontmatter:
            out.append(line)
            in_frontmatter = number == 1 or line.strip() != "---"
            continue
        if _GENERATED_START.search(line):
            in_generated = True
        if in_generated:
            in_generated = not _GENERATED_END.search(line)
            out.append(line)
            continue
        if _FENCE.match(line):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence or _HEADING.match(line):
            out.append(line)
            continue
        new_line = _rewrite_line(line)
        out.append(new_line)
        unresolved.extend(
            Unresolved(number, new_line.strip())
            for start, end in _prose_spans(new_line)
            for _ in _BARE_T3.finditer(new_line[start:end])
        )
    return "\n".join(out), unresolved


def corpus() -> list[Path]:
    found = {
        path
        for pattern in CORPUS_GLOBS
        for path in ROOT.glob(pattern)
        if path.is_file() and path.relative_to(ROOT).as_posix() not in GENERATED
    }
    return sorted(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="rewrite the files instead of reporting")
    parser.add_argument("paths", nargs="*", type=Path, help="files to process; default is the prose corpus")
    arguments = parser.parse_args(argv)
    changed = 0
    for path in arguments.paths or corpus():
        original = path.read_text(encoding="utf-8")
        rewritten, unresolved = rewrite(original)
        changed += rewritten != original
        for hit in unresolved:
            sys.stdout.write(f"UNRESOLVED {path}:{hit.line}: {hit.text}\n")
        if arguments.write and rewritten != original:
            path.write_text(rewritten, encoding="utf-8")
        elif rewritten != original:
            sys.stdout.write(f"WOULD CHANGE {path}\n")
    sys.stdout.write(f"{changed} file(s) {'rewritten' if arguments.write else 'to change'}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
