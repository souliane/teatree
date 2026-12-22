"""Classify stored settings rows before TOML export."""

from dataclasses import dataclass, field

from teatree.config.stored_row_health import is_operator_configuration, stored_row_kind
from teatree.core.config_interchange.secret_guard import ExportPrivacy, RedactedRow, redaction_reason, withheld_within
from teatree.core.config_interchange.types import OmittedRow
from teatree.core.models.config_setting import ConfigValue
from teatree.core.overlays.overlay_credentials import known_pass_key_credential


@dataclass
class ExportGuard:
    """The secret-guard context threaded through every export emitter.

    A SHARED export withholds every class :func:`redaction_reason` names; a PRIVATE one
    withholds nothing. Each withheld row is appended to the shared ``redacted`` accumulator.
    """

    privacy: ExportPrivacy
    redacted: list[RedactedRow] = field(default_factory=list)
    omitted: list[OmittedRow] = field(default_factory=list)

    @property
    def private_backup(self) -> bool:
        return self.privacy is not ExportPrivacy.SHARED

    def reason(self, key: str, value: ConfigValue) -> str | None:
        return None if self.private_backup else redaction_reason(key, value)

    def field_reason(self, key: str, value: ConfigValue) -> str | None:
        """:meth:`reason`, but asked at every depth of a SHARED value, as a seed field needs."""
        if self.private_backup:
            return None
        held = withheld_within(key, value)
        return held[0].reason if held else None


def _configuration_rows(rows: dict[str, ConfigValue], scope: str, *, guard: ExportGuard) -> dict[str, ConfigValue]:
    """Drop rows that are not configuration, recording each in ``guard.omitted``.

    The ``ConfigSetting`` store also holds internal runtime state and rows outliving the
    key they were written under. They are not settings — the registry refuses to ``get``
    them — so the import has no home for them and refuses the WHOLE file on one. Export and import are inverses or
    they are neither, and the safety posture worth keeping is the import's all-or-nothing
    refusal; so the export is the side that stops offering a key nothing can read back.

    Applied to SETTING rows only. An overlay's definition keys (``path`` / ``class``) and
    an e2e repo's fields are not settings and are not classified here.
    """
    kept: dict[str, ConfigValue] = {}
    for key, value in rows.items():
        if is_operator_configuration(key) or known_pass_key_credential(key) is not None:
            kept[key] = value
        else:
            guard.omitted.append(OmittedRow(scope, key, stored_row_kind(key)))
    return kept


def _exportable_rows(rows: dict[str, ConfigValue], scope: str, *, guard: ExportGuard) -> dict[str, ConfigValue]:
    """Drop the rows the guard withholds, recording each in ``guard.redacted``."""
    kept: dict[str, ConfigValue] = {}
    for key, value in rows.items():
        reason = guard.reason(key, value)
        if reason is None:
            kept[key] = value
        else:
            guard.redacted.append(RedactedRow(scope, key, reason))
    return kept
