"""The runtime image stamps its generation before it first runs ``t3``.

Importing the CLI resolves the data directory, which accepts a baked tree only once the tree carries the generation
marker and the process carries ``FACTORY_GENERATION`` (``teatree.paths._is_sealed_generation_tree``). A ``t3`` call
earlier in the build fails the whole image build.
"""

import re
from pathlib import Path

from teatree.deploy_layout import RUNTIME_DOCKERFILE

DOCKERFILE = Path(__file__).resolve().parents[2] / RUNTIME_DOCKERFILE
FIRST_T3_CALL = re.compile(r"(?:^|[\s;&|(])t3\s")


def _first_t3_call(text: str) -> int:
    for line in re.finditer(r"^RUN .*?(?<!\\)$", text, flags=re.MULTILINE | re.DOTALL):
        if found := FIRST_T3_CALL.search(line.group(0)):
            return line.start() + found.start()
    msg = "the runtime Dockerfile runs no t3 command"
    raise AssertionError(msg)


def test_the_generation_is_in_the_environment_before_the_first_t3_call() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")

    assert text.index("ENV FACTORY_GENERATION=") < _first_t3_call(text)


def test_the_tree_carries_the_generation_marker_before_the_first_t3_call() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")

    assert text.index(">/src/.teatree-generation") < _first_t3_call(text)
