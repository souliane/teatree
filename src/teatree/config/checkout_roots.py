"""The allowed destinations for linked worktrees of a managed clone."""

from dataclasses import dataclass
from pathlib import Path

from teatree.utils.disposable_checkout import disposable_roots


@dataclass(frozen=True, slots=True)
class CheckoutRoots:
    durable: tuple[Path, ...]
    disposable: tuple[Path, ...]
    harness: tuple[Path, ...]

    def allows(self, path: Path, *, durable: bool = False) -> bool:
        target = path.expanduser().resolve()
        roots = self.durable if durable else (*self.durable, *self.disposable, *self.harness)
        return any(target == root or target.is_relative_to(root) for root in roots)

    def refusal(self, path: Path, *, durable: bool = False) -> str:
        if self.allows(path, durable=durable):
            return ""
        roots = self.durable if durable else (*self.durable, *self.disposable, *self.harness)
        allowed = ", ".join(str(root) for root in roots)
        advice = "Use a path under the worktree base."
        if not durable:
            advice = "Use a path under the worktree base, or use a temp root for a disposable review checkout."
        return f"{path} is outside allowed worktree roots ({allowed}). {advice}"


def checkout_roots(
    *,
    source_clone: Path | None = None,
    home: Path | None = None,
    disposable: tuple[Path, ...] | None = None,
) -> CheckoutRoots:
    home_root = (home or Path.home()).expanduser().resolve()
    temporary = tuple(root.resolve() for root in (disposable if disposable is not None else disposable_roots()))
    base = (home_root / "workspace" / "t3-workspaces").resolve()
    harness = ((source_clone / ".claude" / "worktrees").resolve(),) if source_clone is not None else ()
    return CheckoutRoots((base,), temporary, harness)


__all__ = ["CheckoutRoots", "checkout_roots"]
