from dataclasses import dataclass
from pathlib import Path

from teatree.quality.docs_map import MAP_PATH, DocPage, DocsMap, load_map, matches, repository_git


class HistoryUnknownError(ValueError):
    pass


@dataclass(frozen=True)
class StalePage:
    page: DocPage
    changed_files: tuple[str, ...]
    changed_lines: int
    base_sha: str | None
    reason: str


def stale_pages(root: Path, mapping: DocsMap | None = None, main_ref: str = "origin/main") -> list[StalePage]:
    if mapping is None and not (root / MAP_PATH).is_file():
        return []
    mapping = mapping or load_map(root)
    try:
        if repository_git(root, "rev-parse", "--is-shallow-repository").strip() == "true":
            message = "shallow repository: review history is unknown"
            raise HistoryUnknownError(message)
        head = repository_git(root, "rev-parse", "--verify", f"{main_ref}^{{commit}}").strip()
        introduction = repository_git(
            root, "log", "--first-parent", "--diff-filter=A", "-1", "--format=%H", main_ref, "--", MAP_PATH
        ).strip()
    except ValueError as exc:
        raise HistoryUnknownError(str(exc)) from exc
    stale = []
    for page in mapping.pages:
        base = introduction if page.reviewed_at == "introduced" else page.reviewed_at
        if base in {"", "unreviewed"}:
            stale.append(StalePage(page, (), 0, None, "unreviewed"))
            continue
        try:
            repository_git(root, "merge-base", "--is-ancestor", base, head)
            rows = repository_git(root, "diff", "--no-renames", "--numstat", base, head, "--").splitlines()
        except ValueError:
            stale.append(StalePage(page, (), 0, None, "review base is not a main ancestor"))
            continue
        changed = []
        count = 0
        for row in rows:
            added, removed, path = row.split("\t", 2)
            if any(matches(path, pattern) for pattern in page.covers):
                changed.append(path)
                count += sum(int(value) for value in (added, removed) if value.isdecimal())
        if changed:
            stale.append(StalePage(page, tuple(changed), count, base, "mapped source changed"))
    return sorted(stale, key=lambda item: (-item.changed_lines, item.page.path))
