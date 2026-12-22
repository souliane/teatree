from django.db import models


class TicketKind(models.TextChoices):
    FEATURE = "feature", "Feature"
    FIX = "fix", "Fix"


class TicketRole(models.TextChoices):
    AUTHOR = "author", "Author"
    REVIEWER = "reviewer", "Reviewer"
