"""A fresh scanner consumer loads only the implementation it asks for."""

import json
import subprocess
import sys
from textwrap import dedent

import pytest


@pytest.mark.parametrize(
    ("symbol", "module"),
    [("ScanSignal", "base"), ("DbBackupScanner", "db_backup")],
)
def test_one_scanner_import_leaves_unrelated_implementations_unloaded(symbol: str, module: str) -> None:
    program = dedent(f"""
        import importlib, json, sys
        from teatree.utils.django_bootstrap import ensure_django
        ensure_django()
        import teatree.loop.scanners as scanners
        item = getattr(scanners, {symbol!r})
        home = importlib.import_module(f"teatree.loop.scanners.{module}")
        assert item is getattr(home, {symbol!r})
        print(json.dumps(sorted(name for name in sys.modules if name.startswith("teatree.loop.scanners."))))
    """)
    result = subprocess.run([sys.executable, "-c", program], check=True, capture_output=True, text=True, timeout=60)
    loaded = set(json.loads(result.stdout.strip().splitlines()[-1]))
    assert "teatree.loop.scanners.pr_sweep" not in loaded
    assert "teatree.loop.scanners.notion_view" not in loaded
