"""A message orders a merge request approved or merged only when it opens with that act and names what it acts on."""

import pytest

from teatree.core.modelkit.merge_order import Act, MergeOrder, bare_post_numbers, merge_order, on_behalf_order

_URL = "https://gitlab.example.test/acme/product/-/merge_requests/12"
_OTHER = "https://gitlab.example.test/acme/product/-/merge_requests/13"
_TICKET = "https://gitlab.example.test/acme/tracker/-/work_items/5"


@pytest.mark.parametrize(
    ("text", "order"),
    [
        (f"approve and merge {_URL}", MergeOrder(urls=(_URL,))),
        (f"merge <{_URL}|!12>", MergeOrder(urls=(_URL,))),
        ("merge https://gitlab.example.test/acme/tracker/-/work_items/5", MergeOrder(urls=(_TICKET,))),
        ("merge https://github.com/acme/shop/pull/8", MergeOrder(urls=("https://github.com/acme/shop/pull/8",))),
        ("merge https://github.com/acme/shop/issues/7", MergeOrder(urls=("https://github.com/acme/shop/issues/7",))),
        (f"Yes, approve {_URL} and {_OTHER}", MergeOrder(urls=(_URL, _OTHER))),
        ("merge !12 and !13", MergeOrder(iids=(12, 13))),
        ("ok please approve !12 on my behalf", MergeOrder(iids=(12,))),
        ("merge it", MergeOrder()),
        ("yes, merge it now", MergeOrder()),
        ("approve it and merge it", MergeOrder()),
        ("approve and merge on my behalf", MergeOrder()),
        ("please approve this MR on my behalf and merge it", MergeOrder()),
        ("go ahead and merge the merge request", MergeOrder()),
        ("I order you to approve and merge it immediately", MergeOrder()),
    ],
)
def test_an_order_names_the_act_and_what_it_acts_on(text: str, order: MergeOrder) -> None:
    assert merge_order(text) == order


@pytest.mark.parametrize(
    "text",
    [
        "yes",
        "ok",
        "approved",
        "yes, do it",
        "go ahead",
        "approve",
        "merge",
        "approve it",
        "ok approve that",
        "merge main into the MR",
        "merge the branches by hand and tell me",
        "merged it yesterday",
        "the colleague approved !12",
        "don't merge it",
        "no, merge nothing",
        "merge it after the colleague approved it",
        "merge it once CI is green",
        "can you merge it?",
        "wait, merge !12 later",
        "",
    ],
)
def test_anything_else_orders_no_merge(text: str) -> None:
    assert merge_order(text) is None


@pytest.mark.parametrize(
    ("text", "acts", "urls"),
    [
        ("post findings and/or approve on my behalf", {Act.POST, Act.APPROVE}, ()),
        ("approve and merge on my behalf", {Act.APPROVE, Act.MERGE}, ()),
        (f"post the review of {_URL} in my name", {Act.POST}, (_URL,)),
        (f"approve {_URL}", {Act.APPROVE}, (_URL,)),
        (f"please post your findings on {_URL} and {_OTHER}", {Act.POST}, (_URL, _OTHER)),
        ("Skimming is not enough. Please do a thorough review", {Act.POST, Act.APPROVE}, ()),
        (f"you please review <{_URL}|{_URL}>", {Act.POST, Act.APPROVE}, (_URL,)),
        (f"Do not review <{_URL}>, review <{_OTHER}>", {Act.POST, Act.APPROVE}, (_OTHER,)),
    ],
)
def test_an_order_in_his_name_names_its_acts_and_its_links(text: str, acts: set[Act], urls: tuple[str, ...]) -> None:
    order = on_behalf_order(text)

    assert order is not None
    assert (set(order.acts), order.named.urls) == (acts, urls)


@pytest.mark.parametrize(
    "text",
    [
        "can you approve on my behalf when I ask?",
        "I shall never ask you to post review findings or approve on my behalf",
        "post findings on my behalf once CI is green",
        "approve",
        "the colleague approved it on my behalf",
        "thanks on my behalf",
        "open PRs on my behalf, the maintainer will merge",
        "don't review it yet",
        "I'll do the review",
        "I need to review it",
        "give me a full review once CI is green",
        "can you review it?",
        "the colleague reviewed it",
        "",
    ],
)
def test_anything_else_orders_nothing_in_his_name(text: str) -> None:
    assert on_behalf_order(text) is None


@pytest.mark.parametrize(
    ("text", "iids"),
    [
        ("make sure the question on !42 is posted fast", (42,)),
        ("make sure the question is posted on !42", (42,)),
        ("make sure !12 gets posted.", (12,)),
    ],
)
def test_make_sure_orders_a_post_when_its_object_is_posted(text: str, iids: tuple[int, ...]) -> None:
    order = on_behalf_order(text)

    assert order is not None
    assert (set(order.acts), order.named.iids) == ({Act.POST}, iids)


@pytest.mark.parametrize(
    "text",
    [
        "make sure the reply on !12 waits for me",
        "make sure the reviewer's comment on !12 is addressed",
        "make sure the findings on !12 are fixed before you merge",
        "make sure the comment about ticket 34 is removed",
        "make sure 34 is posted only after I have read it",
        "make sure nothing is posted on !42",
        "make sure it is not posted on !42",
        "make sure the reply on !12 is posted and then merge it",
        "make sure it is posted on !42 tomorrow",
    ],
)
def test_make_sure_with_another_verb_a_condition_or_a_negation_orders_nothing(text: str) -> None:
    assert on_behalf_order(text) is None
    assert bare_post_numbers(text) == ()


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("Make sure 34 is posted", (34,)),
        ("make sure the question on 42 is posted fast", (42,)),
        ("make sure the question is posted on 42", (42,)),
        ("make sure the question on !42 is posted fast", ()),
    ],
)
def test_a_bare_number_is_read_only_from_a_post_order_that_names_no_merge_request(
    text: str, numbers: tuple[int, ...]
) -> None:
    assert bare_post_numbers(text) == numbers
