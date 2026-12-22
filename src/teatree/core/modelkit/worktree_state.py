from django.db import models


class WorktreeState(models.TextChoices):
    CREATED = "created", "Created"
    PROVISIONED = "provisioned", "Provisioned"
    SERVICES_UP = "services_up", "Services up"
    READY = "ready", "Ready"
