"""A smoke count of recent events must stop at the time of its observation."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_recent_smoke_evidence_has_an_observation_cutoff() -> None:
    probes = parsed_file(SRC_DIR / "smoke" / "effect_probes.py")
    open_ended = []
    for call in (node for node in ast.walk(probes) if isinstance(node, ast.Call)):
        arguments = {kw.arg for kw in call.keywords if kw.arg is not None}
        open_ended.extend(
            name for name in arguments if name.endswith("_at__gte") and name.replace("__gte", "__lte") not in arguments
        )

    assert not open_ended
