"""The forge probe as a test sees it: PRIVATE for the repositories the test declares, the real answer for the rest."""

from collections.abc import Callable, Iterable

DECLARED: list[str] = []


def declare_private(entries: Iterable[str]) -> None:
    DECLARED.extend(entry.strip().rstrip("/").lower() for entry in entries if entry.strip())


def answering(real_probe: Callable[[str], str | None]) -> Callable[[str], str | None]:
    def probe(slug: str) -> str | None:
        answer = real_probe(slug)
        candidate = slug.strip().rstrip("/").lower()
        if answer is None and any(candidate == entry or candidate.startswith(f"{entry}/") for entry in DECLARED):
            return "PRIVATE"
        return answer

    return probe
