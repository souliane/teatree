"""The ship-seam guard-rail ratchet: a change that shrinks a guard rail does not ship from an agent.

The pure inventory and comparison live in :mod:`teatree.quality.guard_rail_ratchet`; this wrapper reads the
merge-base tree and the HEAD tree of the repository being shipped through git and refuses when anything
shrank, or when either tree could not be read (a comparison nobody made proves nothing). It rides the same
seam as the debt-delta gate, through :func:`teatree.core.gates.debt_delta_gate.evaluate_ship_diff_gates`.

At the ship seam a shrink raises one owner card listing what is removed, and the owner's Slack approval of that card
lets exactly this diff (its base, its HEAD and the removed list) ship once. The push seam only refuses.

A repository that carries none of the guard-rail sources has an empty inventory on both sides and passes.
"""

import hashlib

from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.modelkit.gate_verdict import Pass, Refuse, Verdict, evaluate_gate
from teatree.quality.guard_rail_ratchet import Rail, guard_rails, shrinkage
from teatree.utils.default_tip import RemoteTip
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_run import replace_free_runner, run_strict

_RULE = (
    "A gate, refusal pattern, canary scenario or assertion may be added or strengthened by an agent, never "
    "removed or loosened: restore what is listed, or leave the change to the owner, whose approval for exactly "
    "this diff is the only way a loosening ships."
)
#: Removing a check switches a safety gate off, so its approval is that gate's owner card.
_OWNER_GATE = "gate_bypass"
_SHIP_ACTOR = "guard_rail_ratchet"
type _Inventories = tuple[dict[str, Rail], dict[str, Rail]]


class GitTree:
    """The files of one commit of *repo*, read with ``git show`` and ``git ls-tree``."""

    def __init__(self, repo: str, ref: str) -> None:
        self.repo = repo
        self.ref = run_strict(repo=repo, args=["rev-parse", "--verify", f"{ref}^{{commit}}"])

    def read(self, path: str) -> str | None:
        if not run_strict(repo=self.repo, args=["ls-tree", "--name-only", self.ref, "--", path]):
            return None
        return run_strict(repo=self.repo, args=["show", f"{self.ref}:{path}"])

    def paths(self, directory: str, suffix: str) -> list[str]:
        listing = run_strict(repo=self.repo, args=["ls-tree", "-r", "--name-only", self.ref, "--", directory])
        return [path for path in listing.splitlines() if path.endswith(suffix)]


def evaluate_guard_rail_ratchet(repo_path: str) -> str | None:
    """The rendered refusal when merge-base..HEAD shrinks a guard rail or cannot be read, else ``None``."""
    result = evaluate_gate(
        "guard_rail_ratchet",
        collect=lambda: _inventories(repo_path),
        judge=_verdict,
    )
    return None if result.passed else result.render()


def evaluate_ship_guard_rail_ratchet(repo_path: str) -> str | None:
    """As :func:`evaluate_guard_rail_ratchet`, except that a shrink the owner approved on its card passes, once."""
    result = evaluate_gate(
        "guard_rail_ratchet",
        collect=lambda: _inventories(repo_path),
        judge=lambda inventories: _ship_verdict(repo_path, inventories),
    )
    return None if result.passed else result.render()


def _inventories(repo_path: str) -> _Inventories:
    base = _comparison_base(repo_path)
    return guard_rails(GitTree(repo_path, base)), guard_rails(GitTree(repo_path, "HEAD"))


def _comparison_base(repo_path: str) -> str:
    tip = _remote_default_head(repo_path)
    if not (base := tip.base_of(replace_free_runner(repo_path), "HEAD")):
        message = f"HEAD shares no history with the remote's default branch at {tip.sha[:10]}"
        raise RuntimeError(message)
    return base


def _remote_default_head(repo_path: str) -> RemoteTip:
    """The commit the remote's own default branch points at, read from the remote rather than from any local ref.

    ``T3_DIFF_COVERAGE_BASE``, the target-branch git config, ``git remote set-head`` and a moved
    remote-tracking ref all let a caller choose the comparison base, which makes every shrink invisible.
    A remote that cannot be read, or whose head commit is not in the checkout, fails the gate instead.
    """
    tip = ForgeGit(repo_path).default_tip()
    if not tip.sha:
        message = "the remote did not report its default branch"
        raise RuntimeError(message)
    if not tip.held:
        message = (
            f"the remote's default branch is at {tip.sha[:10]}, which this checkout does not have and could not "
            "fetch: run `git fetch` and ship again"
        )
        raise RuntimeError(message)
    return tip


def _listed(shrunk: list[str]) -> str:
    listed = "\n".join(f"  - {item}" for item in shrunk)
    return f"this change shrinks {len(shrunk)} guard rail(s):\n{listed}"


def _verdict(inventories: _Inventories) -> Verdict:
    shrunk = shrinkage(*inventories)
    return Refuse(f"{_listed(shrunk)}\n{_RULE}") if shrunk else Pass()


def _removal_scope(repo_path: str, shrunk: list[str]) -> EscapeScope:
    """The one approval a shrink asks for, bound to its base, its HEAD and exactly what it removes."""
    base, head = _comparison_base(repo_path), GitTree(repo_path, "HEAD").ref
    removed = "; ".join(item.split(": ", 1)[0] for item in shrunk)
    return EscapeScope(
        gate=_OWNER_GATE,
        reason=f"Ship {head[:10]} of {repo_path}, which removes or loosens {len(shrunk)} checks: {removed}.",
        actor=_SHIP_ACTOR,
        subject=repo_path,
        head=head,
        action_digest=hashlib.sha256("\n".join([base, *shrunk]).encode()).hexdigest(),
        session_id=_SHIP_ACTOR,
        call_id=head,
    )


def _ship_verdict(repo_path: str, inventories: _Inventories) -> Verdict:
    from teatree.core.gates.gate_escape_request import owner_declined_escape, request_owner_escape
    from teatree.core.models.gate_escape import GateEscape

    if not (shrunk := shrinkage(*inventories)):
        return Pass()
    scope = _removal_scope(repo_path, shrunk)
    if GateEscape.objects.consume_human(scope) is not None:
        return Pass()
    answered = "the owner's card for this exact diff was already answered and no approval of it is in force"
    if owner_declined_escape(scope):
        return Refuse(f"{_listed(shrunk)}\n{answered}.\n{_RULE}")
    try:
        card = request_owner_escape(scope)
    except ValueError:
        asked = answered
    else:
        asked = f"owner card {card.pk} lists them; the owner's approval of it lets this exact diff ship once"
    return Refuse(f"{_listed(shrunk)}\n{asked}.\n{_RULE}")
