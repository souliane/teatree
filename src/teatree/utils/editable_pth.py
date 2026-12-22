"""Read editable ``.pth`` links: the uv tool install's and a project ``.venv``'s.

An editable ``.pth`` names a source directory the interpreter imports through, so a
checkout it names is still in use, and one naming a gone directory breaks every
import through that environment. Stdlib only, so it stays usable in a broken env.
"""

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

_TOOL_NAME = "teatree"
_PTH_NAME = f"{_TOOL_NAME}.pth"
_PYPROJECT_NAME = "pyproject.toml"
_VENDORED_CORE_SUBDIR = Path("vendor") / _TOOL_NAME


def uv_tool_dir() -> Path:
    """Return uv's tool dir (``$UV_TOOL_DIR`` or the default), not necessarily existing."""
    env_dir = os.environ.get("UV_TOOL_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".local" / "share" / "uv" / "tools"


def teatree_pth_path() -> Path | None:
    """Return the teatree editable ``.pth`` under the uv tool install, if present.

    Resolves ``<tool-dir>/teatree/lib/python*/site-packages/teatree.pth`` —
    the editable link the global ``t3`` launcher imports through. Returns
    ``None`` when the tool install or the ``.pth`` is absent (a non-uv-tool
    install, or teatree not installed as a tool).
    """
    site_root = uv_tool_dir() / _TOOL_NAME / "lib"
    if not site_root.is_dir():
        return None
    for py_dir in sorted(site_root.glob("python*")):
        candidate = py_dir / "site-packages" / _PTH_NAME
        if candidate.is_file():
            return candidate
    return None


def pth_source_dirs(pth: Path) -> list[Path]:
    """Return the directory paths a ``.pth`` file adds to ``sys.path``; an unreadable file yields none."""
    try:
        return _read_pth_source_dirs(pth)
    except OSError:
        return []


def _read_pth_source_dirs(pth: Path) -> list[Path]:
    """Return the directory paths a ``.pth`` file adds to ``sys.path``; an unreadable file RAISES ``OSError``.

    A ``.pth`` line that is blank, a comment (``#``), or an ``import`` directive
    is not a path entry and is skipped, matching the ``site`` module's own rules.
    """
    lines = pth.read_text(encoding="utf-8").splitlines()
    return [Path(line) for raw in lines if (line := raw.strip()) and not line.startswith(("#", "import ", "import\t"))]


@dataclass(frozen=True, slots=True)
class SitePackages:
    """One venv's site-packages directory, read for the ``.pth`` links it holds."""

    path: Path

    @classmethod
    def of_project(cls, root: Path) -> "SitePackages | None":
        """``<root>/.venv``'s site-packages, or ``None`` when *root* has no venv."""
        found = next(iter(sorted((root / ".venv" / "lib").glob("python*/site-packages"))), None)
        return cls(found) if found is not None else None

    def _entries(self) -> list[tuple[Path, Path]]:
        # A relative line resolves against the site directory, as the ``site`` module reads it. Strict:
        # a reference that cannot be read must stop a reaper, never read as no reference at all.
        return [
            (pth, self.path / entry) for pth in sorted(self.path.glob("*.pth")) for entry in _read_pth_source_dirs(pth)
        ]

    def dangling_entries(self) -> tuple[tuple[Path, Path], ...]:
        """``(pth, missing_dir)`` for every ``.pth`` line naming a directory that is gone."""
        return tuple((pth, entry) for pth, entry in self._entries() if not entry.is_dir())

    def referrers(self, checkout: Path) -> tuple[Path, ...]:
        """The ``.pth`` files with a line naming a path inside *checkout*."""
        roots = (checkout, checkout.resolve())
        return tuple(
            dict.fromkeys(
                pth
                for pth, entry in self._entries()
                if any(entry.is_relative_to(root) or entry.resolve().is_relative_to(root) for root in roots)
            )
        )


def distribution_name(project_dir: Path) -> str | None:
    """Return the distribution name ``<project_dir>/pyproject.toml`` declares, or ``None``.

    ``None`` covers every "not a Python project here" case — no ``pyproject.toml``,
    unreadable, unparsable, or no ``[project].name`` — so callers can probe a
    candidate directory without guarding each failure mode separately.
    """
    try:
        data = tomllib.loads((project_dir / _PYPROJECT_NAME).read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError):
        return None
    name = data.get("project", {}).get("name")
    return name if isinstance(name, str) else None


def host_root_for_checkout(checkout: Path) -> Path | None:
    """Return the vendoring fork root that must be co-installed alongside *checkout*.

    ``<root>/vendor/teatree`` builds the ``teatree`` distribution — the one owning
    the ``t3`` entry point — while ``<root>`` builds the fork's OWN distribution,
    which is where the ``teatree.overlays`` entry point lives. Installing the
    checkout alone therefore registers core and NO overlay, and every in-process
    ``get_overlay("<name>")`` raises ``Overlay '<name>' not found. Available:
    t3-teatree`` while the subprocess-bridged ``t3 <overlay> …`` commands keep
    working (they re-enter through the overlay project's own environment) — a
    split that reads as an intermittent fault rather than a missing install.

    Derived from the layout, mirroring the container entrypoint's
    ``detect_host_root`` so the containerized and host-native installs agree.
    ``None`` for a standalone core clone (no ``vendor/teatree`` parent) and for a
    vendor parent that builds no distribution of its own — the two layouts with
    nothing to co-install.
    """
    if checkout.parts[-2:] != _VENDORED_CORE_SUBDIR.parts:
        return None
    if distribution_name(checkout) != _TOOL_NAME:
        return None
    root = checkout.parent.parent
    name = distribution_name(root)
    return root if name is not None and name != _TOOL_NAME else None
