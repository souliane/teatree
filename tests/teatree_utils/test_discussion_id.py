from teatree.utils.discussion_id import discussion_id_refusal, discussion_path_segment


def test_a_forge_thread_id_passes_and_a_path_does_not() -> None:
    assert discussion_id_refusal("6a9c1750b37d513a43987b574953fceb50b03ce7") == ""
    assert discussion_id_refusal("d-48") == ""
    assert "is not a discussion id" in discussion_id_refusal("../notes")
    assert "is not a discussion id" in discussion_id_refusal("a" * 65)


def test_the_path_segment_is_percent_encoded() -> None:
    assert discussion_path_segment("a/b?c") == "a%2Fb%3Fc"
