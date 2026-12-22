"""A turn where a person says they are tired, angry or repeating themselves becomes a must-fix row that points at it."""

import hashlib

from teatree.core.modelkit.source_reference import source_reference
from teatree.loops.dream.replay import ConsolidationExtract
from teatree.loops.dream.rule_texts import must_fix_rule
from teatree.loops.dream.transcript_extract import looks_like_owner_frustration, owner_words

MUST_FIX_DESTINATION = "skills/rules/RULES.md"


def record_must_fix(extract: ConsolidationExtract, *, overlay: str) -> int:
    from teatree.core.models import ConsolidatedMemory

    recorded = 0
    for snippet in extract.snippets:
        reference = source_reference(str(snippet.path))
        for line in snippet.text.splitlines():
            if looks_like_owner_frustration(line):
                words = owner_words(line)
                ConsolidatedMemory.record_cluster(
                    cluster_key=f"must-fix-{hashlib.sha256(words.encode()).hexdigest()[:16]}",
                    rule=must_fix_rule(reference),
                    source_files=[str(snippet.path)],
                    member_count=1,
                    max_member_weight=snippet.weight,
                    is_binding=False,
                    overlay=overlay,
                    durable_destination=MUST_FIX_DESTINATION,
                    verified_citation=reference,
                )
                recorded += 1
    return recorded
