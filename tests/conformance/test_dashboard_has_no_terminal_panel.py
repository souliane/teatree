"""The removed dashboard terminal stays removed, and the dashboard page says so."""

from tests.conformance._src_tree import REPO_ROOT

_LAUNCHERS = ("ttyd", "web_terminal", "terminal_launcher", "launch_web_session")


def test_no_source_file_launches_a_browser_terminal() -> None:
    sources = [path for path in (REPO_ROOT / "src").rglob("*") if path.suffix in {".py", ".html", ".js"}]
    naming = [
        path.relative_to(REPO_ROOT).as_posix()
        for path in sources
        if "/static/" not in path.as_posix() and any(word in path.read_text(encoding="utf-8") for word in _LAUNCHERS)
    ]

    assert sources
    assert naming == []


def test_the_dashboard_page_records_the_removal() -> None:
    assert "The dashboard has no Terminal panel" in (REPO_ROOT / "docs/dashboard.md").read_text(encoding="utf-8")
