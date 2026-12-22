"""Draw the tach module graph as Mermaid into ``docs/dependency-graph.md`` and stage it when it changed."""

import re
import subprocess
import sys
from pathlib import Path

from generated_doc_staging import write_generated

from teatree.core.diagrams import fenced_mermaid

_GRAPH_FILE = "docs/dependency-graph.md"


class TachShowError(RuntimeError):
    """``tach show`` did not run, so its empty output is not "no graph"."""


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _run_tach() -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["uv", "run", "tach", "show", "--mermaid", "-o", "-"],
        capture_output=True,
        text=True,
        check=False,
    )


def _generate_mermaid() -> str:
    result = _run_tach()
    if result.returncode != 0:
        message = f"tach show --mermaid failed (exit {result.returncode}): {result.stderr.strip()}"
        raise TachShowError(message)
    return result.stdout.strip()


def _fan_out(mermaid: str) -> str:
    """One source per line for adjacent plain edges; preserve every other Mermaid statement verbatim."""
    lines = mermaid.splitlines()
    result: list[str] = []
    index = 0
    while index < len(lines):
        match = re.fullmatch(r"(\s*)([\w.]+) --> ([\w.]+)", lines[index])
        if match is None:
            result.append(lines[index])
            index += 1
            continue
        indent, source, target = match.groups()
        targets = [target]
        index += 1
        while index < len(lines):
            following = re.fullmatch(r"(\s*)([\w.]+) --> ([\w.]+)", lines[index])
            if following is None or following.group(1, 2) != (indent, source):
                break
            targets.append(following[3])
            index += 1
        result.append(f"{indent}{source} --> {' & '.join(targets)}")
    return "\n".join(result)


def _write_graph_file(mermaid: str) -> Path | None:
    """Write the graph only when its content changed; ``None`` when it was already current."""
    graph_path = _repo_root() / _GRAPH_FILE
    body = f"# Module Dependency Graph\n\n{fenced_mermaid(_fan_out(mermaid))}\n"
    return graph_path if write_generated(graph_path, body) else None


def main() -> int:
    try:
        mermaid = _generate_mermaid()
    except TachShowError as exc:
        print(exc, file=sys.stderr)
        return 1
    if not mermaid:
        print("tach show --mermaid produced no output; skipping dependency graph update.")
        return 0

    if _write_graph_file(mermaid) is None:
        print(f"Dependency graph already current in {_GRAPH_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
