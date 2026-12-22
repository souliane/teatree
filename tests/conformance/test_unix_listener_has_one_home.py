"""A unix listener appears at its path only once it listens with its final mode: ``bind_staged`` binds every one."""

import ast
from collections.abc import Iterable

from tests.conformance._src_tree import defining_sites, every_src_module

HOME = "teatree/utils/staged_socket.py"
_ASYNCIO_SERVERS = frozenset({"start_unix_server", "create_unix_server"})
_STDLIB_SERVERS = frozenset(
    {
        "UnixStreamServer",
        "ThreadingUnixStreamServer",
        "ForkingUnixStreamServer",
        "UnixDatagramServer",
        "ThreadingUnixDatagramServer",
        "ForkingUnixDatagramServer",
    }
)

type Modules = Iterable[tuple[str, ast.Module]]


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _calls(node: ast.AST, name: str) -> list[ast.Call]:
    return [call for call in ast.walk(node) if isinstance(call, ast.Call) and _name(call.func) == name]


def _defers_binding(call: ast.Call) -> bool:
    return any(
        keyword.arg == "bind_and_activate" and isinstance(keyword.value, ast.Constant) and keyword.value.value is False
        for keyword in call.keywords
    )


def _stages_its_socket(node: ast.ClassDef) -> bool:
    return bool(_calls(node, "bind_staged")) and any(_defers_binding(call) for call in _calls(node, "__init__"))


def _bound_at_their_path(node: ast.AST) -> bool:
    if isinstance(node, ast.ClassDef):
        return any(_name(base) in _STDLIB_SERVERS for base in node.bases) and not _stages_its_socket(node)
    if not isinstance(node, ast.Call):
        return False
    if _name(node.func) in _STDLIB_SERVERS:
        return True
    return _name(node.func) in _ASYNCIO_SERVERS and (
        len(node.args) > 1 or any(keyword.arg == "path" for keyword in node.keywords)
    )


def _servers_bound_at_their_path(modules: Modules) -> list[str]:
    return [path for path, tree in modules if any(_bound_at_their_path(node) for node in ast.walk(tree))]


def _listens(tree: ast.Module) -> bool:
    return any(isinstance(call.func, ast.Attribute) for call in _calls(tree, "listen")) or any(
        _calls(tree, server) for server in _ASYNCIO_SERVERS
    )


def _unix_listeners_outside_home(modules: Modules) -> list[str]:
    return [
        path
        for path, tree in modules
        if path != HOME
        and any(isinstance(node, (ast.Attribute, ast.Name)) and _name(node) == "AF_UNIX" for node in ast.walk(tree))
        and _listens(tree)
    ]


def test_only_the_staged_socket_module_binds_a_listener_out_of_sight() -> None:
    assert defining_sites("bind_staged") == [HOME]


def test_no_other_module_makes_a_unix_socket_listen() -> None:
    assert _unix_listeners_outside_home(every_src_module()) == []


def test_no_unix_server_is_bound_at_its_final_path() -> None:
    assert _servers_bound_at_their_path(every_src_module()) == []


def test_the_scan_sees_a_unix_socket_made_to_listen_outside_the_home() -> None:
    raw_bind = "listener = socket.socket(socket.AF_UNIX)\nlistener.bind(str(final))\n"
    planted = {
        HOME: "listener = socket.socket(socket.AF_UNIX)\nlistener.listen(1)",
        "near_copy.py": "listener = socket.socket(socket.AF_UNIX)\nlistener.bind(p)\nlistener.listen(1)",
        "imported_name.py": "listener = socket(AF_UNIX)\nlistener.bind(p)\nlistener.listen(1)",
        "handed_to_asyncio.py": f"{raw_bind}await asyncio.start_unix_server(handle, sock=listener)",
        "handed_to_the_loop.py": f"{raw_bind}await loop.create_unix_server(factory, sock=listener)",
        "staged_for_asyncio.py": "await asyncio.start_unix_server(handle, sock=bind_staged(final, backlog=1))",
        "tcp.py": "listener = socket.socket(socket.AF_INET)\nlistener.listen(1)",
        "probe_bind.py": "planted = socket.socket(socket.AF_UNIX)\nplanted.bind(str(probe))",
    }

    assert _unix_listeners_outside_home((name, ast.parse(source)) for name, source in planted.items()) == [
        "near_copy.py",
        "imported_name.py",
        "handed_to_asyncio.py",
        "handed_to_the_loop.py",
    ]


def test_the_scan_sees_a_server_bound_at_its_path() -> None:
    server = "class Server(UnixStreamServer):\n    def __init__(self):\n"
    staged = "        super().__init__(p, h, bind_and_activate=False)\n        bind_staged(p)"
    planted = {
        "asyncio_keyword.py": "asyncio.start_unix_server(handle, path=str(target))",
        "asyncio_positional.py": "loop.create_unix_server(factory, str(target))",
        "asyncio_staged.py": "asyncio.start_unix_server(handle, sock=listener)",
        "stdlib_direct.py": "socketserver.UnixStreamServer(str(target), Handler)",
        "stdlib_subclass.py": "class Server(socketserver.UnixStreamServer):\n    pass",
        "stdlib_bound_then_staged.py": f"{server}        bind_staged(p)",
        "stdlib_staged.py": f"{server}{staged}",
    }

    assert _servers_bound_at_their_path((name, ast.parse(source)) for name, source in planted.items()) == [
        "asyncio_keyword.py",
        "asyncio_positional.py",
        "stdlib_direct.py",
        "stdlib_subclass.py",
        "stdlib_bound_then_staged.py",
    ]
