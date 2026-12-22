from typing import ClassVar

from django.db import models
from django.utils import timezone

from teatree.utils.command_redaction import redact_secrets

_TEXT_CAP = 2000


class McpCallAudit(models.Model):
    """One MCP tool call made by a person the transport verified: who, which tool, the outcome and the duration."""

    class Outcome(models.TextChoices):
        OK = "ok", "Ran"
        REFUSED = "refused", "Refused by the access check"
        FAILED = "failed", "The tool failed"

    caller_key = models.CharField(max_length=255)
    caller_source = models.CharField(max_length=32)
    tool = models.CharField(max_length=128)
    outcome = models.CharField(max_length=16, choices=Outcome.choices)
    detail = models.TextField(blank=True)
    arguments = models.TextField(blank=True)
    duration_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "teatree_mcp_call_audit"
        ordering: ClassVar = ["-created_at"]
        indexes: ClassVar = [models.Index(fields=["caller_key", "created_at"])]

    def __str__(self) -> str:
        return f"mcp-call<{self.caller_key} {self.tool} {self.outcome}>"

    @staticmethod
    def bounded(text: str) -> str:
        return redact_secrets(text)[:_TEXT_CAP]
