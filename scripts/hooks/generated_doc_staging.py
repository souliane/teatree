"""Stage a generated artifact at the path git will actually record for it.

A ``generate_*`` script in this directory that rewrites a file also ``git add``s it.
A bare ``git add <path>`` is correct only while the hook's cwd IS the top of the work
tree, and two independent rules conspire to make that false. Git exports ``GIT_DIR``
to a hook fired from a linked worktree, and its documented rule for a ``GIT_DIR`` given
without ``GIT_WORK_TREE``/``core.worktree`` is that the CURRENT DIRECTORY is the top of
the work tree. A prek workspace runs a NESTED project's hooks — any directory carrying
its own ``.pre-commit-config.yaml`` — with the cwd set to that project's directory.

Composed, they record the file one level off: a doc written correctly to
``<nested>/docs/generated/x.md`` is staged as ``docs/generated/x.md``, an index entry
for a file that exists nowhere. The committer unstages it by hand every cycle, or
misses it and ships the phantom path into the tree.

Anchoring the call on the file's own directory and dropping the two work-tree
overrides makes git rediscover the repository from the file itself, so the recorded
path is the real work-tree-relative one whatever cwd the hook was handed.
``GIT_INDEX_FILE`` is deliberately kept: it names the index the in-progress commit
will read, and a partial commit (``git commit --only``) points it at a temporary one.

``FACTORY_GENERATED_DOCS_NO_STAGE`` set to anything turns staging off for every generator: a drift check that
regenerates and then reads ``git diff`` must see the rewrite in the working tree, not in the index.

This module is the one home of how a generator writes its page (:func:`write_generated`) and how a drift check
reads the committed page (:func:`staged_or_working_text`).
"""

import os
import subprocess
from pathlib import Path

from teatree.utils import work_tree

#: The two variables that decide where git thinks the work tree starts. Everything
#: else a hook inherits is either irrelevant to ``add`` or load-bearing for it.
_WORK_TREE_OVERRIDES = frozenset({"GIT_DIR", "GIT_WORK_TREE"})
NO_STAGE_SETTING = "FACTORY_GENERATED_DOCS_NO_STAGE"


def stage(path: Path) -> None:
    if os.environ.get(NO_STAGE_SETTING):
        return
    target = path.resolve()
    env = {key: value for key, value in os.environ.items() if key not in _WORK_TREE_OVERRIDES}
    command = ["git", "-C", str(target.parent), "add", "--", str(target)]
    subprocess.run(command, check=False, env=env)


def write_generated(path: Path, text: str) -> bool:
    """Write *text* to *path* and stage it when it changed; ``True`` when it changed."""
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    stage(path)
    print(f"Updated {path}")
    return True


def staged_or_working_text(repo_root: Path, rel: str) -> str:
    """*rel* as the git index holds it, so an unstaged regeneration cannot hide a stale page.

    Outside a tracked tree, or for a path the index does not hold, the working-tree file (empty when absent).
    """
    try:
        staged = work_tree.resolve(repo_root).blob("", rel)
    except work_tree.WorkTreeError:
        staged = None
    if staged is not None:
        return staged
    path = repo_root / rel
    return path.read_text(encoding="utf-8") if path.is_file() else ""
