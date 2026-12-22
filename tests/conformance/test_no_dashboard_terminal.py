"""The dashboard launches no terminal and no interactive agent session.

This pin fails if a web terminal or a dashboard-launched agent session appears: a ``ttyd``
mention in the shipped tree, or a dash route that launches a terminal or a session.
"""

import re
from pathlib import Path

from django.urls import URLPattern, URLResolver

from teatree.dash.urls import urlpatterns

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCANNED = ("src", "deploy", "ci", "docs", "README.md")
_TERMINAL_WORDS = re.compile(r"\bttyd\b|terminal_launcher|web_terminal|launch_web_session|debug_session", re.IGNORECASE)
_SESSION_ROUTE = re.compile(r"terminal|debug_session|debug/session|interactive|pty|shell", re.IGNORECASE)


def _scanned_files() -> list[Path]:
    files: list[Path] = []
    for entry in _SCANNED:
        root = _REPO_ROOT / entry
        candidates = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
        files.extend(p for p in candidates if not p.name.endswith((".min.js", ".pyc", ".png", ".svg", ".ico")))
    return files


def _routes(patterns: list[URLPattern | URLResolver], prefix: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for pattern in patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            found.extend(_routes(pattern.url_patterns, route))
        else:
            found.append((route, pattern.name or ""))
    return found


def test_no_shipped_file_mentions_a_web_terminal() -> None:
    offenders = [
        f"{path.relative_to(_REPO_ROOT)}:{number}"
        for path in _scanned_files()
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1)
        if _TERMINAL_WORDS.search(line)
    ]
    assert offenders == []


def test_no_dash_route_launches_a_terminal_or_session() -> None:
    offenders = [(route, name) for route, name in _routes(urlpatterns) if _SESSION_ROUTE.search(f"{route} {name}")]
    assert offenders == []
