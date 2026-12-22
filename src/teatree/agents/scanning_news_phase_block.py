"""Decision envelope instructions for a shell-denied news scan."""

_ARTICLE_SUGGESTIONS_RETURN_LINES: tuple[str, ...] = (
    "",
    "DECIDE EACH NEWS CANDIDATE (this phase has no shell; return decisions for the server to settle):",
    "Check backlog fit, whether the base is already red, and duplicates of open tickets.",
    "Add an `article_suggestions` array to your final JSON result. Each item names its action:",
    '  "article_suggestions": [{"title": "<article title>", "url": "<article url>",',
    '                           "rationale": "<why>", "action": "file|drop",',
    '                           "decision_reason": "<why>", "backlog_checked": true,',
    '                           "base_red": false, "duplicate_of": "<open issue URL or empty>",',
    '                           "ticket_title": "<scoped idea>", "ticket_body": "<scope and evidence>"}]',
    "A file decision with a checked backlog, clean base and scoped draft asks an admin to keep or pass on the idea.",
    "An idea covered by an open issue is dropped.",
    "Each item's `url` MUST be non-empty. Return only articles you read; a quiet day returns an empty list.",
    "",
    "REPORT EVERY SOURCE: add a `source_reads` array with one row per SOURCES line, read or not:",
    '  "source_reads": [{"url": "<the SOURCES url as listed>", "read": true}]',
    "`read` is true only when the fetch returned the page's content. When no source could be read,",
    "mark every row false and return no article rows: the server fails the scan and alerts the owner.",
    "Never invent an article row to fill the envelope.",
)


def scanning_news_phase_lines() -> tuple[str, ...]:
    return ("", "PHASE: scanning_news", *_ARTICLE_SUGGESTIONS_RETURN_LINES)
