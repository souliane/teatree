"""The commit a remote's branch points at now, listed by the remote and then held in this clone; a head's base on it.

Never a local ref: a remote-tracking ref or ``remote set-head`` is moved by whoever runs in the checkout, so a base
read from one could be chosen to hide a change from the check that compares against it.
"""

from collections.abc import Callable
from dataclasses import dataclass

type GitRun = Callable[..., tuple[int, str]]


@dataclass(frozen=True, slots=True)
class RemoteTip:
    sha: str = ""
    held: bool = False
    #: The remote did not answer the listing, which is never the same as a remote that lists no branch.
    listing_failed: bool = False

    @property
    def usable(self) -> str:
        """The tip when the clone holds it, else ``""``."""
        return self.sha if self.held else ""

    def base_of(self, run: GitRun, head: str) -> str:
        """*head*'s merge base with this tip; ``""`` when the clone lacks the tip or their histories never meet."""
        if not self.held:
            return ""
        code, base = run("merge-base", self.sha, head)
        return base.strip() if code == 0 else ""


def _held(run: GitRun, sha: str) -> bool:
    return run("cat-file", "-e", f"{sha}^{{commit}}")[0] == 0


def listed_default(listing: str) -> tuple[str, str]:
    """The default branch and its tip that ``ls-remote --symref <remote> HEAD`` lists; empty when none is."""
    heads = [line.removesuffix("\tHEAD") for line in listing.splitlines() if line.endswith("\tHEAD")]
    branch = next((head.removeprefix("ref: ") for head in heads if head.startswith("ref: ")), "")
    tip = next((head for head in heads if not head.startswith("ref: ")), "")
    return branch, tip


def remote_default_branch(run: GitRun, remote: str) -> str | None:
    """The default branch *remote* lists; ``""`` when it lists none, ``None`` when it could not be listed."""
    code, text = run("ls-remote", "--symref", remote, "HEAD")
    return listed_default(text)[0] if code == 0 else None


def remote_tip(run: GitRun, remote: str, branch: str = "") -> RemoteTip:
    """The tip *remote* lists for *branch*, its default branch when none, fetched into this clone when missing."""
    code, text = run("ls-remote", remote, ref := f"refs/heads/{branch}" if branch else "HEAD")
    if code != 0:
        return RemoteTip(listing_failed=True)
    listed = (line.partition("\t") for line in text.splitlines())
    sha = next((head for head, _, name in listed if name == ref and head and " " not in head), "")
    if not sha:
        return RemoteTip()
    if not _held(run, sha):
        run("fetch", "--quiet", "--no-tags", remote, sha)
    return RemoteTip(sha, held=_held(run, sha))
