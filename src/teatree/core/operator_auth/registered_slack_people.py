"""The Slack ids of the people the factory knows: every operator's seat, everyone else registered, and its admins."""


def _registered_slack_ids(*, superuser: bool) -> frozenset[str]:
    from teatree.core.models import operator_identity

    return frozenset(
        operator_identity.OperatorIdentity.objects.filter(
            platform="slack", user__is_active=True, user__is_superuser=superuser
        ).values_list("handle", flat=True)
    )


def registered_operator_slack_ids() -> frozenset[str]:
    return _registered_slack_ids(superuser=True)


def registered_colleague_slack_ids() -> frozenset[str]:
    return _registered_slack_ids(superuser=False)


def is_a_registered_admin(slack_id: object) -> bool:
    from teatree.core.models import operator_identity

    return isinstance(slack_id, str) and operator_identity.OperatorIdentity.objects.names_an_admin("slack", slack_id)
