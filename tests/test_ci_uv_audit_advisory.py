"""Tests for the ``uv audit`` allowlist config.

``uv audit`` (Astral, https://astral.sh/blog/uv-audit) is a uv-native,
``uv.lock``-accurate, OSV-backed vulnerability scanner. It is still a PREVIEW
feature, so ``pyproject.toml`` documents an allowlist structure for accepted advisories.
"""

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PYPROJECT = _REPO_ROOT / "pyproject.toml"


class TestUvAuditAllowlistConfig:
    def test_pyproject_has_uv_audit_allowlist_placeholder(self) -> None:
        # A documented, empty allowlist structure for accepted advisories.
        text = _PYPROJECT.read_text(encoding="utf-8")
        assert "[tool.teatree.uv_audit]" in text, (
            "pyproject.toml must declare a [tool.teatree.uv_audit] allowlist "
            "placeholder for accepted advisories (empty/documented)."
        )
        assert "ignore = [" in text.split("[tool.teatree.uv_audit]", 1)[1][:600], (
            "The [tool.teatree.uv_audit] section must document an 'ignore' allowlist key (empty placeholder is fine)."
        )
