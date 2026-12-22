"""Dependency-free constants shared by dream processing and backlog scanning."""

from typing import Final

#: Opens every batch manifest; the extract drops any line carrying it, since text the pass rendered is never drift.
DREAM_BATCH_MANIFEST_HEADER: Final = "Dream promotion batch (#4776)"

#: Words of an owner turn that says they repeat themselves or are angry; the correction keeper and must-fix both read
#: it.
OWNER_FRUSTRATION_MARKERS: Final = (
    "i am tired",
    "i'm tired",
    "i am angry",
    "i'm angry",
    "i repeat",
    "again",
    "how many times",
    "red card",
    "told you",
    "wtf",
)
