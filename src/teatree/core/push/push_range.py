"""What the next push newly EXPOSES — HEAD minus every commit the remote already holds.

``t3 fast-push`` pushes with the hook chain bypassed, so ``git push`` delivers every
committed-but-unpushed commit on the branch. The in-process leak gates it runs therefore read
that whole range, never the staged delta alone. This module bounds the scanned range.

What the remote holds comes from :mod:`teatree.hooks.remote_holds`, which reads the
heads the remote LISTS at the URL the push goes to, never a local
remote-tracking ref, which the pusher can write. It is HEAD ``--not`` those tips, not a
linear ``<remote-sha>..HEAD`` span, which a merge-forward inflates with the whole of
``main`` — already public, immutable, and full of findings and squash-merge identities
that are not this branch's to answer for. A remote that cannot be listed holds
nothing here, so the range gets wider and never narrower.

The CONTENT is ``git log --patch --cc <range>`` over that set, not a
two-endpoint ``git diff``, which would re-scan the branch's OWN already-pushed commits
and refuse every later push of a long-lived branch over one flagged line forever.
``--cc`` keeps a merge's conflict resolutions — content in neither parent — in scope while
leaving the already-public content the merge carried over out of it.

The whole commit objects, the stored messages and the noreply cut come from :mod:`teatree.hooks.commit_objects`,
so every in-process reader uses the same decoding.

Everything is read ONCE, at resolution, so the gates consume plain data and there is a
single failure point. A range git cannot walk returns ``None`` and the caller refuses —
never skips: a bypassed hook chain leaves no second net to fail open into.
"""

from dataclasses import dataclass
from pathlib import Path

from teatree.hooks.commit_objects import commit_objects, decode_robust, decoded_messages, without_the_noreply_domain
from teatree.hooks.remote_holds import RemoteHoldings, remote_holdings
from teatree.utils.env import environ
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_run import READ_FLAGS
from teatree.utils.run import run_allowed_to_fail

_REMOTE = "origin"


@dataclass(frozen=True, slots=True)
class PushRange:
    """The already-public tips this push is measured against, and what it adds to them."""

    public_tips: tuple[str, ...]
    diff_text: str
    commit_messages: str
    commit_objects: str
    commit_objects_blanked: str
    #: The commit the range was read up to: what the gates over it judged.
    tip: str = ""

    @staticmethod
    def held_by_remote(repo: Path, *, forge: ForgeGit | None = None) -> RemoteHoldings:
        through = forge if forge is not None else ForgeGit(str(repo), _REMOTE)
        if not (push_url := through.push_url()):
            return RemoteHoldings((), listed=False, reason=f"the repository has no push URL for {_REMOTE}")
        return remote_holdings(repo, remote_url=push_url, remote_name=through.remote, forge=through)

    @classmethod
    def resolve(cls, repo: Path, holdings: RemoteHoldings | None = None) -> "PushRange | None":
        tips = (holdings or cls.held_by_remote(repo)).tips
        if not (tip := (_git_output(repo, ["rev-parse", "--verify", "HEAD^{commit}"]) or "").strip()):
            return None
        rev_args = [tip, "--not", *tips] if tips else [tip]

        diff = _git_output(repo, ["log", *READ_FLAGS, "--format=", "--patch", "--cc", *rev_args])
        messages = decoded_messages(rev_args, repo)
        objects = commit_objects(rev_args, repo)
        if diff is None or messages is None or objects is None:
            return None
        return cls(
            tip=tip,
            public_tips=tips,
            diff_text=diff.rstrip("\n"),
            commit_messages=decode_robust(messages),
            commit_objects="\n".join(decode_robust(obj) for obj in objects),
            commit_objects_blanked="\n".join(decode_robust(without_the_noreply_domain(obj)) for obj in objects),
        )


def _git_output(repo: Path, args: list[str]) -> str | None:
    env = {**environ(), "GIT_NO_REPLACE_OBJECTS": "1"}
    result = run_allowed_to_fail(["git", *args], expected_codes=None, cwd=repo, env=env)
    return result.stdout if result.returncode == 0 else None


def diff_line_paths(diff_text: str) -> list[str]:
    paths: list[str] = []
    current = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current = line[len("+++ b/") :]
        paths.append(current)
    return paths


def path_for_line(scanned: list[tuple[str, str]], line: int) -> str:
    return scanned[line - 1][1] if 0 < line <= len(scanned) else ""
