from teatree.core.models.fix_record_types import FIX_RECORD_FIELDS


def test_a_fix_record_requires_these_fields_and_no_failing_run_attestation() -> None:
    assert FIX_RECORD_FIELDS == ("root_cause", "evidence", "regression_test", "recurrence_fingerprint")
