"""The owner's own words the owner-ask store keeps, which no repository write may reproduce."""

from teatree.ops.models.owner_ask_message import OwnerAskMessage


def owner_words() -> list[str | frozenset[str]]:
    return OwnerAskMessage.objects.owner_words()
