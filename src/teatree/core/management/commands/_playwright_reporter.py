import json
from collections.abc import Sequence
from pathlib import Path

NODE_OPTIONS_ENV = "NODE_OPTIONS"
PLAYWRIGHT_REPORTER_ENV = "PW_TEST_REPORTER"
_COUNTS_REPORTER = Path(__file__).with_name("playwright_counts.cjs")
_PRELOAD = Path(__file__).with_name("playwright_reporter_preload.cjs")


def config_option(args: Sequence[str]) -> tuple[slice, str] | None:
    end = args.index("--") if "--" in args else len(args)
    for index in range(end - 1, -1, -1):
        name, equals, attached = args[index].partition("=")
        if name in {"--config", "-c"}:
            if equals:
                return slice(index, index + 1), attached
            if index + 1 < end:
                return slice(index, index + 2), args[index + 1]
            return slice(index, index + 1), ""
        if name.startswith("-c"):
            return slice(index, index + 1), args[index][2:]
    return None


def add_counts_reporter(env: dict[str, str]) -> None:
    if env.get(PLAYWRIGHT_REPORTER_ENV):
        preload = json.dumps(str(_PRELOAD), ensure_ascii=False)
        env[NODE_OPTIONS_ENV] = f"{env.get(NODE_OPTIONS_ENV, '')} --require {preload}".strip()
    else:
        env[PLAYWRIGHT_REPORTER_ENV] = str(_COUNTS_REPORTER)
