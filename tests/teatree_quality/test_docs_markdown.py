from teatree.quality.docs_markdown import headings


def test_docs_page_anchors_honour_attr_list_ids_and_skip_fenced_headings() -> None:
    text = "# Two words\n\n## Child {#stable:id}\n\n```mermaid\n# Hidden\n```\n"
    assert headings(text) == {"two-words", "stable:id"}


def test_root_anchors_keep_unicode_duplicates_nested_titles_and_explicit_html() -> None:
    text = (
        "# Résumé\n\n## __Bold__\n\n### Child\n\n# Résumé\n\n"
        '<a name="manual"></a>\n\n<span id="span-id"></span>\n\n'
        "````\n```\n# Hidden\n```\n````\n"
    )
    assert headings(text, github=True) == {"résumé", "résumé-1", "bold", "child", "manual", "span-id"}
