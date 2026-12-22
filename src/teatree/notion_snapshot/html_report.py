"""Self-contained HTML rendering of a diff run — the format a human reads.

Everything is inline: one ``<style>`` block, no fonts, no scripts, no images, so
the file opens identically from a mail attachment and an offline laptop.

Colour is never the only signal. An addition carries a plus and an underline, a
deletion carries a minus and a strikethrough, and every change block is labelled
in words — so the report reads the same to someone who cannot distinguish the
two hues, and prints legibly in greyscale.
"""

import html
from datetime import datetime

from teatree.notion_snapshot.blocks import Block
from teatree.notion_snapshot.diff import ChangedBlock, Segment, line_diff, word_segments
from teatree.notion_snapshot.report import DiffRun, PageDiff, group_by_section
from teatree.notion_snapshot.report_fields import requested_bounds

_KIND_LABEL = {
    "para": "paragraph",
    "bullet": "list item",
    "heading": "heading",
    "code": "code block",
    "row": "table row",
    "callout": "callout",
}
_MARK = {"added": "+", "removed": "&minus;", "changed": "~"}

_LIGHT_TOKENS = """
  color-scheme: light dark;
  --bg:#f6f7f9; --card:#ffffff; --fg:#1b1f24; --muted:#5b6470; --faint:#8a929e;
  --border:#d8dee6; --border-strong:#b9c2cd; --head-bg:#eef2f8;
  --add-bg:#d6f2dd; --add-fg:#08421c; --add-line:#1a7f37;
  --del-bg:#fbdcdc; --del-fg:#4d0d0d; --del-line:#c33131;
  --chg-bg:#fdf3d3; --chg-line:#9a6700;
  --code-bg:#f2f4f7; --warn-bg:#fff4e0; --warn-fg:#5a3a00; --warn-line:#c98a00;
"""

_DARK_TOKENS = """
  --bg:#12151a; --card:#191d24; --fg:#e4e8ee; --muted:#9aa4b2; --faint:#78828f;
  --border:#2b323c; --border-strong:#3c4552; --head-bg:#1c2532;
  --add-bg:#123d22; --add-fg:#b6f0c6; --add-line:#3fb950;
  --del-bg:#4a1717; --del-fg:#ffc9c9; --del-line:#f4736c;
  --chg-bg:#3a2f10; --chg-line:#d9a441;
  --code-bg:#11151b; --warn-bg:#3a2f10; --warn-fg:#f2ddb0; --warn-line:#d9a441;
"""

_RULES = """
body{margin:0;padding:0 0 4rem;background:var(--bg);color:var(--fg);overflow-x:hidden;
  font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;}
.wrap{max-width:1360px;margin:0 auto;padding:0 20px;}
header.top{padding:32px 0 8px;}
h1{font-size:26px;margin:0 0 6px;letter-spacing:-.01em;}
.sub{color:var(--muted);font-size:14px;margin:0 0 18px;word-break:break-word;}
.panel{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px 18px;margin:0 0 16px;}
.panel h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:0 0 10px;}
.kv{display:grid;grid-template-columns:max-content 1fr;gap:4px 14px;font-size:13.5px;margin:0;}
.kv dt{color:var(--muted);}
.kv dd{margin:0;word-break:break-word;font-variant-numeric:tabular-nums;}
.note{border-left:4px solid var(--warn-line);background:var(--warn-bg);color:var(--warn-fg);
  padding:12px 14px;border-radius:6px;margin:0 0 16px;font-size:13.5px;}
.counts{display:flex;flex-wrap:wrap;gap:10px;margin:0 0 18px;}
.count{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:10px 16px;min-width:120px;}
.count .n{font-size:24px;font-weight:650;font-variant-numeric:tabular-nums;display:block;line-height:1.1;}
.count .l{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;}
.count.add{border-color:var(--add-line);} .count.add .n{color:var(--add-line);}
.count.del{border-color:var(--del-line);} .count.del .n{color:var(--del-line);}
.count.chg{border-color:var(--chg-line);} .count.chg .n{color:var(--chg-line);}
.legend{font-size:12.5px;color:var(--muted);margin:0 0 24px;display:flex;gap:16px;flex-wrap:wrap;align-items:center;}
.legend .sw{display:inline-block;padding:1px 6px;border-radius:4px;font-weight:600;}
.legend .sw.add{background:var(--add-bg);color:var(--add-fg);text-decoration:underline;}
.legend .sw.del{background:var(--del-bg);color:var(--del-fg);text-decoration:line-through;}
ul.coverage{list-style:none;padding:0;margin:0;font-size:13.5px;}
ul.coverage li{padding:3px 0;word-break:break-word;}
ul.coverage .tag{font-weight:700;font-size:11px;letter-spacing:.05em;padding:1px 7px;border-radius:20px;
  margin-right:8px;}
ul.coverage .tag.yes{background:var(--add-bg);color:var(--add-fg);}
ul.coverage .tag.no{background:var(--del-bg);color:var(--del-fg);}
ul.coverage .why{display:block;color:var(--muted);font-size:12.5px;margin:2px 0 0 4px;}
section.page > h2{font-size:19px;margin:26px 0 12px;padding:0 0 6px;border-bottom:2px solid var(--border-strong);}
section.sec > h3{font-size:15px;margin:18px 0 10px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;}
.item{background:var(--card);border:1px solid var(--border);border-radius:10px;margin:0 0 12px;overflow:hidden;}
.item.added{border-left:5px solid var(--add-line);}
.item.removed{border-left:5px solid var(--del-line);}
.item.changed{border-left:5px solid var(--chg-line);}
.item > .head{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;padding:8px 14px;
  border-bottom:1px solid var(--border);background:var(--head-bg);}
.badge{font-size:11px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;padding:2px 8px;
  border-radius:20px;white-space:nowrap;}
.badge.added{background:var(--add-bg);color:var(--add-fg);}
.badge.removed{background:var(--del-bg);color:var(--del-fg);}
.badge.changed{background:var(--chg-bg);color:var(--chg-line);}
.crumb{font-size:12.5px;color:var(--muted);}
.kindtag{font-size:11px;color:var(--faint);text-transform:uppercase;letter-spacing:.05em;margin-left:auto;}
.cols{display:grid;grid-template-columns:1fr 1fr;}
.col{padding:12px 14px;min-width:0;overflow-x:auto;}
.col + .col{border-left:1px solid var(--border);}
.col > .lbl{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--faint);margin:0 0 6px;}
.body{font-size:14px;overflow-wrap:anywhere;}
.body.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;}
.empty{color:var(--faint);font-style:italic;font-size:13px;}
del.w{background:var(--del-bg);color:var(--del-fg);text-decoration:line-through;text-decoration-thickness:1.5px;
  border-radius:3px;padding:0 2px;}
ins.w{background:var(--add-bg);color:var(--add-fg);text-decoration:underline;text-decoration-thickness:1.5px;
  border-radius:3px;padding:0 2px;}
pre{margin:0;background:var(--code-bg);border:1px solid var(--border);border-radius:6px;padding:10px 12px;
  overflow-x:auto;font-size:12.5px;line-height:1.45;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;}
pre span{display:block;white-space:pre;}
pre span.add{background:var(--add-bg);color:var(--add-fg);}
pre span.del{background:var(--del-bg);color:var(--del-fg);text-decoration:line-through;text-decoration-thickness:1px;}
footer{color:var(--muted);font-size:12.5px;border-top:1px solid var(--border);padding-top:14px;margin-top:24px;}
@media (max-width:820px){.cols{grid-template-columns:1fr;}
  .col + .col{border-left:0;border-top:1px solid var(--border);}}
"""


def _stylesheet() -> str:
    dark_scope = '@media (prefers-color-scheme: dark){\n  :root:not([data-theme="light"]){' + _DARK_TOKENS + "  }\n}\n"
    explicit_dark = ':root[data-theme="dark"]{' + _DARK_TOKENS + "}\n"
    return ":root{" + _LIGHT_TOKENS + "}\n" + dark_scope + explicit_dark + _RULES


def render_html(run: DiffRun, *, generated_at: datetime) -> str:
    return "\n".join(
        [
            "<!doctype html>",
            '<html lang="en"><head>',
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f"<title>{_esc(run.title)} — changes</title>",
            "<style>" + _stylesheet() + "</style>",
            "</head><body>",
            '<div class="wrap">',
            *_header(run),
            *_window_panel(run),
            *_counts(run),
            *_legend(),
            *_coverage(run),
            *(line for page in run.pages for line in _page_section(page, multi_page=len(run.pages) > 1)),
            _footer(generated_at),
            "</div>",
            "</body></html>",
        ]
    )


def _header(run: DiffRun) -> list[str]:
    link = f'<a href="{_esc(run.pages[0].url)}">{_esc(run.pages[0].url)}</a>' if run.pages[0].url else ""
    return [
        '<header class="top">',
        f"<h1>{_esc(run.title)} — changes</h1>",
        f'<p class="sub">{link}</p>',
        "</header>",
    ]


def _window_panel(run: DiffRun) -> list[str]:
    root = run.pages[0]
    rows = [
        *((label, _esc(value)) for label, value in requested_bounds(run.window)),
        ("Baseline capture (the real cutoff)", _esc(run.effective_since.isoformat())),
        ("Baseline content unchanged since", _esc(root.before.unchanged_since.isoformat())),
        ("Newer side captured", _esc(root.after.captured_at.isoformat())),
        ("Capture source", _esc(root.after.source)),
    ]
    panel = [
        '<div class="panel"><h2>Window compared</h2><dl class="kv">',
        *(f"<dt>{label}</dt><dd>{value}</dd>" for label, value in rows),
        "</dl></div>",
    ]
    warnings = [
        (
            '<div class="note"><strong>The Notion API exposes no page history.</strong> Both sides of this '
            "diff are captures this tool took itself, so the window is bounded by when a capture happened, "
            "not by when an edit happened.</div>"
        )
    ]
    if run.nearest_used:
        warnings.append(
            '<div class="note"><strong>--nearest was used, so the cutoff is not the one you asked for.</strong> '
            f"No capture predates {_esc(run.window.since.isoformat())}; this report is measured from "
            f"<strong>{_esc(run.effective_since.isoformat())}</strong>, the oldest capture held. Anything "
            "edited before that moment is not in this report.</div>"
        )
    return warnings + panel


def _counts(run: DiffRun) -> list[str]:
    tiles = [("chg", run.changed, "Changed"), ("add", run.added, "Added"), ("del", run.removed, "Removed")]
    return [
        '<div class="counts">',
        *(
            f'<div class="count {css}"><span class="n">{value}</span><span class="l">{label}</span></div>'
            for css, value, label in tiles
        ),
        f'<div class="count"><span class="n">{len(run.pages)}</span><span class="l">Pages compared</span></div>',
        "</div>",
    ]


def _legend() -> list[str]:
    return [
        '<p class="legend">',
        '<span><span class="sw add">+ added text</span></span>',
        '<span><span class="sw del">&minus; deleted text</span></span>',
        (
            "<span>Only changed blocks are shown; unchanged prose is omitted. Comment wrappers were "
            "stripped from both sides before diffing, so a commented heading is not reported as an edit.</span>"
        ),
        "</p>",
    ]


def _coverage(run: DiffRun) -> list[str]:
    covered = [
        f'<li><span class="tag yes">covered</span>{_esc(page.title or page.page_id)} '
        f"<code>{_esc(page.page_id)}</code></li>"
        for page in run.pages
    ]
    missing = [
        f'<li><span class="tag no">not covered</span>{_esc(page.title)} '
        f'<code>{_esc(page.page_id)}</code><span class="why">{_esc(page.reason)}</span></li>'
        for page in run.uncovered
    ]
    return ['<div class="panel"><h2>Coverage</h2><ul class="coverage">', *covered, *missing, "</ul></div>"]


def _page_section(page: PageDiff, *, multi_page: bool) -> list[str]:
    heading = [f"<h2>{_esc(page.title or page.page_id)}</h2>"] if multi_page else []
    if not page.changes:
        body = ['<div class="panel">No change in this window.</div>']
    else:
        body = [
            line
            for section, changes in group_by_section(page.changes)
            for line in [
                '<section class="sec">',
                f"<h3>{_esc(section or '(page intro)')}</h3>",
                *(item for change in changes for item in _change_item(change)),
                "</section>",
            ]
        ]
    return ['<section class="page">', *heading, *body, "</section>"]


def _change_item(change: ChangedBlock) -> list[str]:
    crumb = f'<span class="crumb">under “{_esc(change.anchor.heading)}”</span>' if change.anchor.heading else ""
    kind = _KIND_LABEL.get(change.anchor.kind, change.anchor.kind)
    return [
        f'<div class="item {change.change}">',
        '<div class="head">',
        f'<span class="badge {change.change}">{_MARK[change.change]} {change.change}</span>',
        crumb,
        f'<span class="kindtag">{_esc(kind)}</span>',
        "</div>",
        '<div class="cols">',
        '<div class="col"><p class="lbl">&minus; Before</p>',
        _side(change, before=True),
        "</div>",
        '<div class="col"><p class="lbl">+ After</p>',
        _side(change, before=False),
        "</div>",
        "</div></div>",
    ]


def _side(change: ChangedBlock, *, before: bool) -> str:
    own = change.before if before else change.after
    other = change.after if before else change.before
    if own is None:
        absent = "not present in the baseline" if before else "removed"
        return f'<div class="body"><span class="empty">— {absent} —</span></div>'
    if own.kind == "code":
        return f"<pre>{_code_lines(own, other, before=before)}</pre>"
    if other is None:
        marked = _wrap_whole(own.text, before=before)
        return f'<div class="{_body_class(own)}">{marked}</div>'
    left, right = word_segments(change.before.text if change.before else "", change.after.text if change.after else "")
    return f'<div class="{_body_class(own)}">{_marked(left if before else right, before=before)}</div>'


def _body_class(block: Block) -> str:
    return "body mono" if block.kind == "row" else "body"


def _code_lines(own: Block, other: Block | None, *, before: bool) -> str:
    if other is None:
        marker = "-" if before else "+"
        css = "del" if before else "add"
        return "\n".join(f'<span class="{css}">{_esc(marker + " " + line)}</span>' for line in own.text.split("\n"))
    left, right = line_diff(own.text if before else other.text, other.text if before else own.text)
    return "\n".join(
        f'<span class="{_line_class(line.marker)}">{_esc(line.marker + " " + line.text)}</span>'
        for line in (left if before else right)
    )


def _line_class(marker: str) -> str:
    return {"+": "add", "-": "del"}.get(marker, "")


def _wrap_whole(text: str, *, before: bool) -> str:
    tag = "del" if before else "ins"
    return f'<{tag} class="w">{_esc(text)}</{tag}>'


def _marked(segments: list[Segment], *, before: bool) -> str:
    tag = "del" if before else "ins"
    return "".join(
        f'<{tag} class="w">{_esc(segment.text)}</{tag}>' if segment.changed else _esc(segment.text)
        for segment in segments
    )


def _footer(generated_at: datetime) -> str:
    return (
        f"<footer>Generated {_esc(generated_at.isoformat(timespec='minutes'))} from stored page captures. "
        "Block granularity: paragraph, list item, heading, table row, callout, fenced code block. "
        "Word-level highlighting inside changed blocks; line-level inside changed code blocks. "
        "No Notion write was performed.</footer>"
    )


def _esc(text: str) -> str:
    return html.escape(text)
