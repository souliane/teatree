"""The loop's rows sit on the internal anchor: no source outside a frozen migration names the old forge issue for it."""

from tests.conformance._src_tree import SRC_DIR, src_modules

OLD_LOOP_ANCHORS = ("github.com/souliane/teatree/issues/3009", "souliane/teatree#3009")


def test_no_card_or_ticket_composer_names_the_old_forge_address_of_the_loop_anchor() -> None:
    offenders = sorted(
        str(path.relative_to(SRC_DIR))
        for path, _tree in src_modules()
        if "migrations" not in path.parts and any(old in path.read_text(encoding="utf-8") for old in OLD_LOOP_ANCHORS)
    )

    assert not offenders, f"a module still addresses the loop's rows on the old forge issue: {offenders}"
