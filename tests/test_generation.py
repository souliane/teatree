"""``teatree.generation`` — the running process's immutable code generation, read from the image."""

from unittest.mock import patch

from teatree.generation import current_generation, generation_image, is_image_generation, short_sha

SHA = "0123456789abcdef0123456789abcdef01234567"


def test_an_unset_generation_is_the_legacy_empty_string() -> None:
    with patch.dict("os.environ", {}, clear=True):
        assert current_generation() == ""
        assert not is_image_generation()


def test_the_generation_comes_from_the_image_environment() -> None:
    with patch.dict("os.environ", {"FACTORY_GENERATION": f" {SHA}\n"}, clear=True):
        assert current_generation() == SHA
        assert is_image_generation()


def test_the_image_tag_is_derived_from_the_sha() -> None:
    with patch.dict("os.environ", {}, clear=True):
        assert generation_image(SHA) == f"teatree-factory:{SHA}"
    assert short_sha(SHA) == "0123456789ab"


def test_a_registry_repository_names_the_image_a_cloud_box_pulls() -> None:
    with patch.dict("os.environ", {"FACTORY_IMAGE_REPOSITORY": "registry.example/team/teatree-factory"}, clear=True):
        assert generation_image(SHA) == f"registry.example/team/teatree-factory:{SHA}"
