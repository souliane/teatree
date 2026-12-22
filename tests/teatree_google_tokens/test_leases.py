import datetime as dt

from teatree.google_tokens.leases import TokenLease


def test_a_lease_repr_never_contains_the_token() -> None:
    lease = TokenLease("synthetic-token", dt.datetime.now(dt.UTC) + dt.timedelta(minutes=15))
    assert "synthetic-token" not in repr(lease)
