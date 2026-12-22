from itertools import islice

from teatree.utils.exception_chain import exception_chain


def test_follows_the_cause_and_the_context_a_from_none_leaves_behind() -> None:
    socket_error, pool, client = OSError(), RuntimeError(), ValueError()
    pool.__context__ = socket_error
    client.__cause__ = pool

    assert list(exception_chain(client)) == [client, pool, socket_error]


def test_stops_where_a_chain_loops_back_on_itself() -> None:
    first, second = RuntimeError(), RuntimeError()
    first.__cause__, second.__cause__ = second, first

    assert list(islice(exception_chain(first), 3)) == [first, second]
