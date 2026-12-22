from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.second_opinion_gate import assert_second_opinion_before_merge, registered_overlays

_CLEAR = SimpleNamespace(pk=1)
_HEAD = "a" * 40


@dataclass
class _SecondOpinion:
    refusal: Exception | None = None
    asked: list[dict[str, object]] = field(default_factory=list)

    def assert_before_merge(self, **question: object) -> None:
        self.asked.append(question)
        if self.refusal is not None:
            raise self.refusal


def _ask(*opinions: _SecondOpinion | None) -> None:
    reviews = [SimpleNamespace(second_opinion=opinion) for opinion in opinions]
    assert_second_opinion_before_merge(reviews, clear=_CLEAR, slug="o/r", head=_HEAD)


def test_an_unreadable_overlay_registry_refuses_the_merge() -> None:
    with (
        patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("no registry")),
        pytest.raises(MergePreconditionError, match="second opinion cannot be judged"),
    ):
        registered_overlays()


def test_every_registered_overlay_is_asked() -> None:
    overlays = {"one": SimpleNamespace(), "two": SimpleNamespace()}

    with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
        assert registered_overlays() == list(overlays.values())


def test_no_overlay_offering_a_second_opinion_leaves_the_merge_unconditioned() -> None:
    _ask(None, None)


def test_the_first_second_opinion_is_asked_about_the_exact_head() -> None:
    first, second = _SecondOpinion(), _SecondOpinion()

    _ask(None, first, second)

    assert first.asked == [{"clear": _CLEAR, "slug": "o/r", "head": _HEAD}]
    assert second.asked == []


def test_a_refusing_second_opinion_stops_the_merge() -> None:
    with pytest.raises(MergePreconditionError, match="held"):
        _ask(_SecondOpinion(refusal=MergePreconditionError("held")))
