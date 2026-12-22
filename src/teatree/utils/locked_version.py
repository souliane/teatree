"""Read the version a uv lockfile pins for a package, including during image builds."""

import sys
import tomllib
from pathlib import Path


def locked_version(lock: Path, package: str) -> str | None:
    """Return one unambiguous version, or None when the package is absent."""
    with lock.open("rb") as stream:
        packages = tomllib.load(stream).get("package", [])
    if not isinstance(packages, list) or not all(isinstance(row, dict) for row in packages):
        msg = "invalid package list"
        raise ValueError(msg)
    versions: set[str] = set()
    for row in packages:
        if row.get("name") == package:
            version = row.get("version")
            if not isinstance(version, str) or not version.strip():
                msg = f"{package} has no version"
                raise ValueError(msg)
            versions.add(version)
    if len(versions) > 1:
        msg = f"{package} has multiple pinned versions: {', '.join(sorted(versions))}"
        raise ValueError(msg)
    return next(iter(versions), None)


if __name__ == "__main__":
    path, name = sys.argv[1:]
    version = locked_version(Path(path), name)
    if not version:
        sys.exit(f"{path} does not pin {name}")
    sys.stdout.write(f"{version}\n")
