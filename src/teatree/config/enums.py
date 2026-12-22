"""TeaTree config enums for setting-change actions."""

from enum import StrEnum


class SettingChangeAction(StrEnum):
    SET = "set"
    SEED = "seed"
    CLEAR = "clear"
    ATTEST = "attest"
    LEGACY = "legacy"
    BASELINE = "baseline"
