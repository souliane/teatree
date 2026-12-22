import pytest

from teatree.utils.local_settings import is_local_setting


@pytest.mark.parametrize(
    ("relative", "local"),
    [
        (".claude/settings.local.json", True),
        ("apps/web/config.local.json", True),
        ("chart/values.local.yaml", True),
        (".env", True),
        (".env.staging", True),
        ("service.env", True),
        (".envrc", True),
        ("CLAUDE.local.md", True),
        (".vscode/settings.json", True),
        (".idea/workspace.xml", True),
        ("pkg/sub/.envrc", True),
        ("Claude.Local.md", True),
        ("docs/CLAUDE.local.md", True),
        ("app/.VSCode/settings.json", True),
        ("CONFIG.LOCAL.JSON", True),
        (".ENV", True),
        ("deep/.Env.Production", True),
        (".env.example", False),
        (".ENV.EXAMPLE", False),
        (".claude/settings.json", False),
        ("src/environment.py", False),
        ("docs/local.md", False),
        ("", False),
    ],
)
def test_one_machines_own_settings_are_told_from_the_projects_files(relative: str, *, local: bool) -> None:
    assert is_local_setting(relative) is local
