"""Whole-token matching of an overlay's redact terms.

Text and term are tokenized on ``-``, ``_``, whitespace, punctuation and camelCase boundaries,
case-insensitively (:mod:`teatree.utils.term_tokens`), so a short term never matches inside a
longer unbroken word: ``acme`` matches ``acme-corp`` and ``AcmeProduct`` but not ``acmecorp``.
A multi-token term also matches its glued spelling (``acme-corp`` matches ``acmecorp``).
"""

from teatree.utils.term_tokens import token_spans, tokens


def iter_term_matches(text: str, term: str) -> list[tuple[str, int]]:
    """Every whole-token occurrence of *term* in *text* as ``(matched, position)``."""
    term_tokens = tokens(term)
    if not term_tokens:
        return []
    spans = token_spans(text)
    matches: list[tuple[str, int]] = []
    span = len(term_tokens)
    for i in range(len(spans) - span + 1):
        window = spans[i : i + span]
        if [w[0] for w in window] == term_tokens:
            matched = "".join(w[0] for w in window)
            matches.append((matched, window[0][1]))
    if span > 1:
        glued = "".join(term_tokens)
        matches.extend((tok, start) for tok, start, _ in spans if tok == glued)
    return matches
