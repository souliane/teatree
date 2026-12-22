from collections.abc import Iterator


def exception_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        # httpcore's pool re-raises `from None`, which erases the cause but leaves the OSError as the context
        current = current.__cause__ or current.__context__
