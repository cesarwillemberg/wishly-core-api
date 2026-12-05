import os
import re
from pathlib import Path

from dotenv import dotenv_values

from app import billing
from app.local_env import load_local_env

ROOT = Path(__file__).resolve().parents[1]
# Literal names passed to os.environ.get and to the small helpers that wrap it.
_READ = re.compile(r"""(?:environ\.get|_limit_from_env|_pool_size|_env)\(\s*["']([A-Z][A-Z0-9_]+)["']""")


def test_existing_environment_wins(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("WISHLY_TEST_KEEP=from-file\n", encoding="utf-8")
    monkeypatch.setenv("WISHLY_TEST_KEEP", "from-shell")
    load_local_env(env)
    assert os.environ["WISHLY_TEST_KEEP"] == "from-shell"


def test_blank_values_keep_the_code_default(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("WISHLY_TEST_BLANK=\nWISHLY_TEST_SPACES=   \n", encoding="utf-8")
    monkeypatch.delenv("WISHLY_TEST_BLANK", raising=False)
    monkeypatch.delenv("WISHLY_TEST_SPACES", raising=False)
    load_local_env(env)
    assert "WISHLY_TEST_BLANK" not in os.environ
    assert "WISHLY_TEST_SPACES" not in os.environ


def test_new_keys_are_set(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# comment\nWISHLY_TEST_NEW="value with spaces"\n', encoding="utf-8")
    monkeypatch.delenv("WISHLY_TEST_NEW", raising=False)
    load_local_env(env)
    assert os.environ["WISHLY_TEST_NEW"] == "value with spaces"
    monkeypatch.delenv("WISHLY_TEST_NEW")


def test_missing_file_is_ignored(tmp_path):
    load_local_env(tmp_path / "absent.env")


def test_only_the_command_line_entry_points_read_env():
    """The API module (imported by tests, uvicorn and Render) must never load a local .env."""
    users = sorted(
        str(path.relative_to(ROOT)).replace("\\", "/")
        for folder in ("app", "alembic")
        for path in (ROOT / folder).rglob("*.py")
        if "load_local_env" in path.read_text(encoding="utf-8")
    )
    assert users == ["alembic/env.py", "app/__main__.py", "app/local_env.py"]
    assert "if config.cmd_opts is not None:" in (ROOT / "alembic" / "env.py").read_text(encoding="utf-8")


def test_env_example_lists_every_variable_with_empty_values():
    example = dotenv_values(ROOT / ".env.example")
    filled = {key: value for key, value in example.items() if value}
    assert filled == {}, "o .env.example vai para o git: deixe os valores vazios"

    read: set[str] = set(billing._PRICE_ENV.values())
    for source in (ROOT / "app").rglob("*.py"):
        read.update(_READ.findall(source.read_text(encoding="utf-8")))
    missing = sorted(read - set(example))
    assert missing == [], f"variáveis lidas pelo código e ausentes do .env.example: {missing}"
