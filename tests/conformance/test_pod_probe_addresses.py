"""The metadata probes share a TCP verdict and both loopback consumers use the same predicate."""

from teatree.deploy_layout import ENTRYPOINT
from tests.conformance._src_tree import REPO_ROOT, calling_sites, defining_sites


def test_metadata_probes_share_the_connection_outcome() -> None:
    assert defining_sites("probe_tcp_endpoint") == ["teatree/utils/tcp_probe.py"]
    assert {
        "teatree/agent_sandbox/self_check.py",
        "teatree/forge_writer/probe/rows.py",
    } <= set(calling_sites("probe_tcp_endpoint"))
    entrypoint = (REPO_ROOT / ENTRYPOINT).read_text()
    assert "python -P -m teatree.agent_sandbox.self_check --metadata-only" in entrypoint
    assert "/dev/tcp/" not in entrypoint


def test_metadata_probes_read_the_same_setting() -> None:
    assert defining_sites("metadata_address") == ["teatree/forge_writer/venue.py"]
    assert {
        "teatree/agent_sandbox/self_check.py",
        "teatree/forge_writer/probe/rows.py",
    } <= set(calling_sites("metadata_address"))


def test_both_loopback_decisions_use_the_validated_predicate() -> None:
    assert len(defining_sites("is_loopback_host")) == 1
    assert {
        "teatree/core/models/e2e_blocked_outside.py",
        "teatree/utils/django_db/importer.py",
    } <= set(calling_sites("is_loopback_host"))
