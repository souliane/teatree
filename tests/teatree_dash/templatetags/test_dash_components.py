"""Teatree's glue between its dashboard data and the ac-ui tags: lifecycle hues and the navigation."""

import pytest
from django.template import Context, Template
from django.urls import reverse

from teatree.dash.selectors import COLUMN_GROUPS
from teatree.dash.templatetags.dash_nav import NavBar
from teatree.dash.views.base import NAV_PLACES


def render(source: str, **context: object) -> str:
    return Template("{% load ac_ui dash_components %}" + source).render(Context(context))


class TestLifecycleHue:
    @pytest.mark.parametrize(("hue", "group"), list(enumerate((name for name, _states in COLUMN_GROUPS), start=1)))
    def test_each_lifecycle_group_badge_takes_its_own_category_hue(self, hue: int, group: str) -> None:
        assert f"ac-hue-{hue}" in render("{% ac_badge 'Coded' hue=group|group_hue %}", group=group.lower())

    def test_a_hidden_state_badge_has_no_hue(self) -> None:
        assert "ac-hue" not in render("{% ac_badge 'Ignored' hue=group|group_hue %}", group="ignored")


class TestDashNav:
    def navbar(self, **context: object) -> NavBar:
        template = Template("{% load dash_nav %}{% dash_nav as bar %}")
        rendered_context = Context({"nav_places": NAV_PLACES, **context})
        template.render(rendered_context)
        return rendered_context["bar"]

    def test_the_top_bar_holds_at_most_five_places_each_opening_on_its_first_page(self) -> None:
        links = self.navbar().links

        assert len(links) <= 5, "a phone shows the places as one bar at the bottom, which holds five"
        assert [(label, href) for label, href, _count, _what in links] == [
            (place, reverse(items[0][0])) for place, items in NAV_PLACES
        ]

    def test_the_pages_beside_the_open_one_are_listed_and_the_open_one_is_marked(self) -> None:
        bar = self.navbar(nav_active="dash:sessions")
        [(place, items)] = [(place, items) for place, items in NAV_PLACES if ("dash:sessions", "Sessions") in items]

        assert bar.place == place
        assert [(page.label, page.href) for page in bar.pages] == [(label, reverse(name)) for name, label in items]
        assert [page.label for page in bar.pages if page.current] == ["Sessions"]

    def test_a_page_with_no_neighbour_lists_none(self) -> None:
        assert self.navbar(nav_active="dash:inbox").pages == ()

    def test_only_the_skills_page_carries_the_collision_count(self) -> None:
        pages = self.navbar(nav_active="dash:skills", skills_collision_count=3).pages

        assert {page.label: page.count for page in pages if page.count} == {"Skills": 3}

    def test_the_inbox_carries_the_number_of_waiting_cards(self) -> None:
        counts = {label: count for label, _href, count, _what in self.navbar(cards_waiting=2).links}

        assert {label: count for label, count in counts.items() if count} == {"Inbox": 2}

    def test_the_open_page_is_named_by_its_href(self) -> None:
        bar = self.navbar(nav_active="dash:sessions")

        assert bar.current in [href for _label, href, _count, _what in bar.links]
        assert [page.href for page in bar.pages if page.current] == [reverse("dash:sessions")]
