"""Where the running teatree's editable source tree is, and PEP 503 name normalisation.

Zero non-stdlib deps (``importlib.metadata``, ``json``, ``re``) so it stays usable even
when the environment it describes is partially broken.
"""

import json
import re
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

_NORMALIZE_RE = re.compile(r"[-_.]+")


def normalize(name: str) -> str:
    """Normalise a distribution name per PEP 503."""
    return _NORMALIZE_RE.sub("-", name).lower()


def editable_source_path() -> Path | None:
    """Return the editable source path of the running teatree, or ``None``.

    Reads PEP 660 ``direct_url.json`` from teatree's dist-info.  Returns
    ``None`` when teatree is installed non-editable (PyPI/wheel), when the
    metadata is missing/unparsable, or when the recorded URL is not a
    ``file://`` URL.
    """
    try:
        dist = distribution("teatree")
    except PackageNotFoundError:
        return None
    direct_url = dist.read_text("direct_url.json")
    if not direct_url:
        return None
    try:
        data = json.loads(direct_url)
    except json.JSONDecodeError:
        return None
    if not data.get("dir_info", {}).get("editable"):
        return None
    url = data.get("url", "")
    if not url.startswith("file://"):
        return None
    return Path(url.removeprefix("file://"))
