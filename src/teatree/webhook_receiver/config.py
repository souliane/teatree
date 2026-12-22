"""What the receiver serves and how much it takes: off unless ``FACTORY_WEBHOOK_FORGES`` names a forge."""

from django.core.exceptions import ImproperlyConfigured

from teatree.utils.forge import FORGES

FORGES_SETTING = "FACTORY_WEBHOOK_FORGES"
#: GitHub's own cap on a delivery's payload; a larger declared body is refused before it is read.
MAX_DELIVERY_BYTES = 25 * 1024 * 1024
#: Signed deliveries each forge may store per burst, and how fast the allowance refills, per receiver process.
RATE_CAPACITY = 60
RATE_REFILL_PER_SECOND = 1.0


def served_forges(value: str) -> frozenset[str]:
    """The forges named in *value*, comma-separated; blank serves none, and a name that is no forge stops the role."""
    named = {name.strip().lower() for name in value.split(",") if name.strip()}
    if unknown := sorted(named - FORGES):
        msg = (
            f"{FORGES_SETTING} names {', '.join(unknown)}, which is no forge: name some of {', '.join(sorted(FORGES))}"
        )
        raise ImproperlyConfigured(msg)
    return frozenset(named)
