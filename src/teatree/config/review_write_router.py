"""The database router that keeps a review or critic session from writing the live config tables."""

from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.models import Model

from teatree.config.write_authority import review_write_refusal_for_connection

GUARDED_MODEL_LABELS = frozenset({"core.configsetting", "core.configsettingchange"})


class ReviewConfigWriteRouter:
    """Refuse a review or critic session's ORM write to the live config tables, whichever method reaches the router."""

    @staticmethod
    def db_for_write(model: type[Model], **_hints: object) -> str | None:
        if model.__dict__["_meta"].label_lower in GUARDED_MODEL_LABELS and (
            reason := review_write_refusal_for_connection(connections[DEFAULT_DB_ALIAS].settings_dict)
        ):
            raise ValidationError(reason)
        return None
