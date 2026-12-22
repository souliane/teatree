"""One explanation for unhonourable overlay rows on write and in doctor."""

from teatree.config.overlay_scope import unhonourable_overlay_scope_reason


def test_global_clock_rejects_overlay_scope() -> None:
    assert "one clock per box" in (unhonourable_overlay_scope_reason("gitlab_events_subscription", "demo") or "")


def test_per_overlay_setting_accepts_overlay_scope() -> None:
    assert unhonourable_overlay_scope_reason("provision_max_concurrency", "demo") is None
