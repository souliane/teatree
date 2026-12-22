"""The dashboard's static assets are tracked in git and served with DEBUG off.

Two blockers this guards against:

BLOCKING #1 — the vendored htmx/mermaid JS was excluded by the ``*.min.js``
``.gitignore`` rule, so a fresh checkout 404s every ``{% static %}`` JS load.

BLOCKING #2 — under gunicorn with ``DEBUG`` off Django's staticfiles app serves
nothing, so ``/static/`` 404s wholesale without WhiteNoise.
"""

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from ac_ui import assets

_REPO_ROOT = Path(__file__).resolve().parents[2]
_VENDORED_JS = ("src/teatree/dash/static/dash/js/mermaid-11.min.js",)
# The vendored IBM Plex latin subsets (@font-face src in brand.css). Same tracked +
# served contract as the JS: a fresh checkout must ship them or every glyph 404s.
#: The ONE brand mark. Both the site-root ``/favicon.ico`` route and the dash base
#: template's ``<link rel="icon">`` load this file, so the mark has a single home
#: rather than a copy inlined as a data URI in the template.
_FAVICON = "src/teatree/dash/static/dash/favicon.png"
_VENDORED_FONTS = (
    "src/teatree/dash/static/dash/fonts/ibm-plex-sans-400.woff2",
    "src/teatree/dash/static/dash/fonts/ibm-plex-sans-500.woff2",
    "src/teatree/dash/static/dash/fonts/ibm-plex-sans-600.woff2",
    "src/teatree/dash/static/dash/fonts/ibm-plex-mono-400.woff2",
    "src/teatree/dash/static/dash/fonts/ibm-plex-mono-500.woff2",
)

# The pytest suite runs under the minimal ``tests.django_settings`` (no staticfiles
# app, no WhiteNoise, no STATIC_ROOT), so it cannot exercise the production static
# config. This subprocess boots the REAL ``teatree.settings`` with DEBUG off — the
# exact deployed gunicorn condition — and proves WhiteNoise serves the collected tree.
_SERVE_UNDER_DEBUG_OFF = textwrap.dedent(
    """
    import tempfile
    import django
    from ac_ui import assets
    django.setup()
    from django.conf import settings
    assert settings.DEBUG is False, "expected DEBUG off under FACTORY_DEBUG=0"
    assert settings.MIDDLEWARE[1] == "whitenoise.middleware.WhiteNoiseMiddleware", settings.MIDDLEWARE
    from django.core.management import call_command
    from django.test import Client, override_settings
    # ALLOWED_HOSTS matters here and nowhere above: WhiteNoise short-circuits a
    # /static/ path before CommonMiddleware ever calls get_host(), while the
    # site-root /favicon.ico route goes through the full middleware stack.
    with tempfile.TemporaryDirectory() as static_root, override_settings(
        STATIC_ROOT=static_root, ALLOWED_HOSTS=["testserver"]
    ):
        call_command("collectstatic", interactive=False, verbosity=0)
        client = Client()
        for path in (
            *(f"/static/{path}" for path in (assets.CSS, assets.ADMIN_CSS, assets.JS)),
            *(f"/static/{path}" for path in (assets.HTMX_JS, assets.IDIOMORPH_JS)),
            "/static/dash/js/mermaid-11.min.js",
            "/static/dash/css/brand.css",
            "/static/dash/fonts/ibm-plex-sans-400.woff2",
            "/static/dash/fonts/ibm-plex-mono-400.woff2",
            "/static/dash/favicon.png",
            "/static/dash/manifest.json",
            "/static/dash/icon-192.png",
            "/static/dash/icon-512.png",
            "/static/dash/icon-maskable-512.png",
        ):
            status = client.get(path).status_code
            assert status == 200, f"{path} -> {status} under DEBUG off"
        content_type = client.get("/static/dash/manifest.json")["Content-Type"]
        assert content_type == "application/json", content_type
        # A browser asks for /favicon.ico unprompted on any page that declares no
        # icon link — Django's admin declares none, so this 404'd and the console
        # guard's response listener recorded it as an error.
        status = client.get("/favicon.ico", follow=True).status_code
        assert status == 200, f"/favicon.ico -> {status} under DEBUG off"
    print("SERVED_OK")
    """
)


def test_vendored_js_is_not_gitignored() -> None:
    # A zero exit from `git check-ignore` means the path IS ignored — the blocker.
    for rel in _VENDORED_JS:
        result = subprocess.run(
            ["git", "check-ignore", rel],  # noqa: S607 — git on PATH, repo convention
            cwd=_REPO_ROOT,
            capture_output=True,
            check=False,
        )
        assert result.returncode != 0, f"{rel} is gitignored — templates load it via {{% static %}}"


def test_vendored_js_is_tracked_in_git() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "--", *_VENDORED_JS],  # noqa: S607 — git on PATH, repo convention
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    for rel in _VENDORED_JS:
        assert rel in tracked, f"{rel} is not tracked — it 404s in a fresh checkout"


def test_vendored_fonts_tracked_and_not_gitignored() -> None:
    for rel in _VENDORED_FONTS:
        ignored = subprocess.run(
            ["git", "check-ignore", rel],  # noqa: S607 — git on PATH, repo convention
            cwd=_REPO_ROOT,
            capture_output=True,
            check=False,
        )
        assert ignored.returncode != 0, f"{rel} is gitignored — brand.css @font-face loads it"
    tracked = subprocess.run(
        ["git", "ls-files", "--", *_VENDORED_FONTS],  # noqa: S607 — git on PATH, repo convention
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    for rel in _VENDORED_FONTS:
        assert rel in tracked, f"{rel} is not tracked — a missing glyph file 404s in a fresh checkout"


def test_favicon_has_exactly_one_source() -> None:
    """The dash template loads the same file the ``/favicon.ico`` route serves.

    The mark used to be inlined as a data URI in ``base.html`` while the site root
    served nothing, so the dash pages were clean and every other page (the admin
    index) 404'd. One tracked file, two consumers, no second copy to drift.
    """
    tracked = subprocess.run(
        ["git", "ls-files", "--", _FAVICON],  # noqa: S607 — git on PATH, repo convention
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert _FAVICON in tracked, f"{_FAVICON} is not tracked — /favicon.ico 404s in a fresh checkout"

    base_template = (_REPO_ROOT / "src/teatree/dash/templates/dash/base.html").read_text(encoding="utf-8")
    assert "{% static 'dash/favicon.png' %}" in base_template
    assert "data:image/svg+xml" not in base_template, "the inlined copy is the drift this replaces"

    urlconf = (_REPO_ROOT / "src/teatree/urls.py").read_text(encoding="utf-8")
    assert "dash/favicon.png" in urlconf, "the site-root route must serve the same mark"


_APP_HEAD = '{% include "dash/_app_head.html" %}'
_BASE_TEMPLATES = ("src/teatree/dash/templates/dash/base.html", "src/teatree/templates/admin/base_site.html")
_MANIFEST = "src/teatree/dash/static/dash/manifest.json"


def _png_size(path: Path) -> str:
    header = path.read_bytes()[:24]
    assert header[:8] == b"\x89PNG\r\n\x1a\n", f"{path} is not a PNG"
    return f"{int.from_bytes(header[16:20], 'big')}x{int.from_bytes(header[20:24], 'big')}"


def test_every_dashboard_page_links_the_one_app_manifest() -> None:
    """The dash pages and the admin pages (sign-in included) share one head include, so either installs the app."""
    for template in _BASE_TEMPLATES:
        assert _APP_HEAD in (_REPO_ROOT / template).read_text(encoding="utf-8"), f"{template} does not link the app"


def test_the_manifest_icons_are_tracked_at_their_stated_sizes() -> None:
    manifest = json.loads((_REPO_ROOT / _MANIFEST).read_text(encoding="utf-8"))
    icons = {(_REPO_ROOT / _MANIFEST).parent / icon["src"]: icon["sizes"] for icon in manifest["icons"]}
    tracked = subprocess.run(
        ["git", "ls-files", "--", _MANIFEST, *(str(path.relative_to(_REPO_ROOT)) for path in icons)],  # noqa: S607 — git on PATH, repo convention
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()

    assert len(tracked) == 1 + len(icons), f"untracked app files: {tracked}"
    assert {path.name: _png_size(path) for path in icons} == {path.name: sizes for path, sizes in icons.items()}
    assert manifest["start_url"].startswith(manifest["scope"])


def test_the_app_colour_is_the_brand_accent() -> None:
    """The manifest and the theme-color tag need a literal colour, so both are pinned to brand.css's light accent."""
    brand = _light_dark_tokens((_REPO_ROOT / "src/teatree/dash/static/dash/css/brand.css").read_text(encoding="utf-8"))
    accent = brand["--ui-accent"][0]
    head = (_REPO_ROOT / "src/teatree/dash/templates/dash/_app_head.html").read_text(encoding="utf-8")

    assert json.loads((_REPO_ROOT / _MANIFEST).read_text(encoding="utf-8"))["theme_color"] == accent
    assert f'<meta name="theme-color" content="{accent}">' in head


@pytest.mark.integration
def test_static_is_served_with_debug_off() -> None:
    # Booted against the production ``teatree.settings`` with DEBUG off (the
    # deployed gunicorn condition) — Django's staticfiles app serves nothing there,
    # so a 200 proves WhiteNoise is doing the serving.
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "teatree.settings",
        "FACTORY_DEBUG": "0",
        "FACTORY_SECRET_KEY": "a-key-for-the-deployed-branch",
    }
    result = subprocess.run(
        [sys.executable, "-c", _SERVE_UNDER_DEBUG_OFF],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"static-serving check failed:\n{result.stdout}\n{result.stderr}"
    assert "SERVED_OK" in result.stdout


_BODY_TEXT_MINIMUM = 4.5
_MARK_MINIMUM = 3.0
_HEX = r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?\b"
_PAIR = re.compile(rf"(--(?:ui|color)-[a-z0-9-]+)\s*:\s*light-dark\(\s*({_HEX})\s*,\s*({_HEX})\s*\)")


def _light_dark_tokens(css: str) -> dict[str, tuple[str, str]]:
    return {name: (light, dark) for name, light, dark in _PAIR.findall(css)}


def _relative_luminance(hex_colour: str) -> float:
    digits = hex_colour.lstrip("#")
    digits = "".join(c * 2 for c in digits) if len(digits) == 3 else digits
    channels = (int(digits[i : i + 2], 16) / 255 for i in (0, 2, 4))
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(foreground: str, background: str) -> float:
    first, second = _relative_luminance(foreground), _relative_luminance(background)
    return (max(first, second) + 0.05) / (min(first, second) + 0.05)


def test_every_text_colour_reads_at_the_body_text_ratio_on_what_it_stands_on() -> None:
    kit = _light_dark_tokens((assets.STATIC_ROOT / assets.CSS).read_text(encoding="utf-8"))
    brand = _light_dark_tokens((_REPO_ROOT / "src/teatree/dash/static/dash/css/brand.css").read_text(encoding="utf-8"))
    colours = {**kit, **brand}
    surfaces = ("--ui-canvas", "--ui-surface", "--ui-surface-2")
    texts = ("--ui-ink", "--ui-ink-muted", "--ui-accent", "--ui-link", "--ui-ok", "--ui-warn", "--ui-danger")
    pairs = [(text, surface) for text in texts for surface in surfaces]
    pairs += [("--ui-on-accent", "--ui-accent"), ("--color-neutral-content", "--color-neutral")]

    failures = [
        f"{fg} on {bg} ({theme}) = {_contrast(colours[fg][side], colours[bg][side]):.2f}"
        for fg, bg in pairs
        for side, theme in enumerate(("light", "dark"))
        if _contrast(colours[fg][side], colours[bg][side]) < _BODY_TEXT_MINIMUM
    ]
    assert not failures, "these colours miss 4.5:1:\n" + "\n".join(failures)


def test_a_mark_of_state_or_place_stands_out_from_every_surface() -> None:
    brand = _light_dark_tokens((_REPO_ROOT / "src/teatree/dash/static/dash/css/brand.css").read_text(encoding="utf-8"))
    marks = ("--ui-highlight", "--ui-focus", "--ui-chart-1", "--ui-chart-2", "--ui-chart-3", "--ui-chart-4")

    faint = [
        (mark, surface, side)
        for mark in marks
        for surface in ("--ui-canvas", "--ui-surface", "--ui-surface-2")
        for side in (0, 1)
        if _contrast(brand[mark][side], brand[surface][side]) < _MARK_MINIMUM
    ]
    assert not faint, f"these marks miss 3:1: {faint}"
