import pytest


@pytest.fixture(autouse=True)
def _no_ambient_subscription_login() -> None:
    """A live proof spends the login its host exported, so the suite-wide removal of it stands aside here."""
