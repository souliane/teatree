"""One value per abstract tier, so a test can tell which tier a phase resolved to.

The shipped tiers share their effort (``xhigh``), so a phase that maps to the wrong tier
would still meet an assertion read from the shipped values.
"""

DISTINCT_TIER_MODELS = {
    "frontier": "tier-model-frontier",
    "balanced": "tier-model-balanced",
    "cheap": "tier-model-cheap",
}
# Each rung is valid on both harness scales.
DISTINCT_TIER_EFFORT = {"frontier": "high", "balanced": "medium", "cheap": "low"}
