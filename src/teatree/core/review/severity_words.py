"""The severity words reviewers write: the finding standard decides with them and a review label is read from them."""

BLOCKING = frozenset({"blocker", "blocking", "critical", "high", "major", "p0", "sev0"})
LOW = frozenset({"nit", "minor", "low", "trivial", "info", "informational", "note", "suggestion"})
MEDIUM = frozenset({"medium", "med", "p1", "p2", "p3", "p4", "sev1", "sev2", "sev3", "sev4"})
SAFETY = frozenset({"critical", "p0", "sev0"})
SEVERITY_WORDS = BLOCKING | LOW | MEDIUM

NIT = "nit"
BLOCKER = "blocker"
#: The labels a review wrote for a blocker before every non-nit point went out plain; still read on old posts.
BLOCKER_LABELS = frozenset({BLOCKER, "blocking"})
