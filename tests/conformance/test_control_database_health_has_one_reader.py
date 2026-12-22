"""The doctor and the Health page take the control database's backup and storage state from one reader."""

import ast

from tests.conformance._src_tree import every_src_module

_HOME = "teatree/config/control_storage.py"
_READS = frozenset({"maintenance_summary", "default_backup_dir", "BackupArtifact.latest"})
_SIZE_OF_THIS_DATABASE = "pg_database_size(current_database())"


def _imported_names(tree: ast.Module) -> dict[str, str]:
    return {
        alias.asname: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname
    }


def _called(node: ast.AST, names: dict[str, str]) -> str:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name | ast.Attribute):
        return ""
    if isinstance(node.func, ast.Name):
        return names.get(node.func.id, node.func.id)
    match node.func.value:
        case ast.Name(id=name):
            owner = names.get(name, name)
        case ast.Attribute(attr=name):
            owner = name
        case _:
            owner = ""
    return f"{owner}.{node.func.attr}" if owner == "BackupArtifact" else node.func.attr


def _reads_the_state_itself(tree: ast.Module) -> bool:
    names = _imported_names(tree)
    return any(_called(node, names) in _READS for node in ast.walk(tree))


def _size_queries(tree: ast.Module) -> int:
    return sum(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and _SIZE_OF_THIS_DATABASE in node.value
        for node in ast.walk(tree)
    )


def test_only_the_home_reads_the_backup_directory_and_the_maintenance_state_for_a_health_surface() -> None:
    surfaces = [
        path
        for path, tree in every_src_module()
        if path.startswith(("teatree/cli/doctor/", "teatree/dash/")) and _reads_the_state_itself(tree)
    ]

    assert surfaces == []


def test_the_home_does_read_them() -> None:
    (home,) = (tree for path, tree in every_src_module() if path == _HOME)

    assert _reads_the_state_itself(home)


def test_the_size_of_the_control_database_is_queried_in_one_place() -> None:
    queried = {path: count for path, tree in every_src_module() if (count := _size_queries(tree))}

    assert queried == {_HOME: 1}


def test_a_direct_read_of_the_latest_backup_is_seen() -> None:
    assert _reads_the_state_itself(ast.parse("backup = BackupArtifact.latest(folder, now=now)"))
    assert not _reads_the_state_itself(ast.parse("newest = rows.latest('created_at')"))


def test_a_read_under_an_imported_alias_is_seen() -> None:
    assert _reads_the_state_itself(
        ast.parse("from teatree.config.control_storage import maintenance_summary as storage\nstorage(cursor)")
    )
    assert _reads_the_state_itself(
        ast.parse("from teatree.utils.django_db.backup import BackupArtifact as Backup\nBackup.latest(folder, now=now)")
    )
    assert _reads_the_state_itself(
        ast.parse("import teatree.utils.django_db.backup as backup\nbackup.BackupArtifact.latest(folder, now=now)")
    )
