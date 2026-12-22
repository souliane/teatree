"""Both host RAM consumers use the same Linux memory parser."""

import ast
from pathlib import Path


def test_the_admission_sampler_uses_the_shared_memory_reader() -> None:
    root = Path(__file__).resolve().parents[2] / "src/teatree"
    sampler = ast.parse((root / "core/admission/measured_host.py").read_text(encoding="utf-8"))
    imports = {alias.name for node in ast.walk(sampler) if isinstance(node, ast.ImportFrom) for alias in node.names}
    assert "linux_meminfo" in imports
    assert not any(isinstance(node, ast.Constant) and node.value == "MemAvailable:" for node in ast.walk(sampler))
