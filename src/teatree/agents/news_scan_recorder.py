"""A news scan that read none of its sources fails and tells the owner once; one that read any closes that alert."""

from teatree.agents.result_payloads import suggestion_url
from teatree.agents.result_schema import AgentResultBlob
from teatree.core.factory.access_failure import AccessFailure, AccessKind, announce, clear
from teatree.core.modelkit.phases import SCANNING_NEWS_PHASE, normalize_phase
from teatree.core.models import Task
from teatree.core.news_sources import NEWS_SOURCES, read_sources
from teatree.failure_signatures import CAPABILITY_MISSING_MARKER

SOURCES_UNREAD = AccessFailure(
    kind=AccessKind.WEB,
    refused=f"The daily news scan could read none of its {len(NEWS_SOURCES)} sources",
    effect="no press review is sent and no article is checked until a scan reads them",
    fix="let the scan's web fetches reach the source sites; the next daily scan then runs by itself",
    subject="news-sources",
)


def record_returned_news_scan(task: Task, result: AgentResultBlob, *, phase: str) -> str:
    """The refusal that fails a news scan before anything it returned is recorded, or ``""``."""
    if normalize_phase(phase or task.phase) != SCANNING_NEWS_PHASE:
        return ""
    if not read_sources(result.get("source_reads")):
        announce(SOURCES_UNREAD)
        return f"{CAPABILITY_MISSING_MARKER} {SOURCES_UNREAD.refused}, so it recorded nothing"
    clear(SOURCES_UNREAD)
    suggestions = result.get("article_suggestions")
    if isinstance(suggestions, list) and suggestions and not any(suggestion_url(item) for item in suggestions):
        return f"missing required evidence for phase '{SCANNING_NEWS_PHASE}': no article_suggestions item has a url"
    return ""
