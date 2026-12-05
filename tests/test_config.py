"""Tests for reading settings from a .env file."""

import pytest

from fieldnote.config import load_settings, read_env_file


def write(tmp_path, text):
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


def test_reads_key_value_lines(tmp_path):
    path = write(
        tmp_path,
        "# a comment\n"
        "\n"
        "LLM_PROVIDER=claude\n"
        "  LLM_MODEL = claude-opus-5-5  \n"
        'QUOTED="hello world"\n'
        "SINGLE='x=y'\n"
        "EMPTY=\n"
        "URL=https://example.com/?a=b\n"
        "not a setting\n"
        "=no key\n",
    )
    assert read_env_file(path) == {
        "LLM_PROVIDER": "claude",
        "LLM_MODEL": "claude-opus-5-5",
        "QUOTED": "hello world",
        "SINGLE": "x=y",
        "EMPTY": "",
        "URL": "https://example.com/?a=b",
    }


def test_missing_file_gives_no_settings(tmp_path):
    assert read_env_file(tmp_path / "nope.env") == {}


def test_values_are_not_evaluated_or_expanded(tmp_path):
    path = write(tmp_path, "A=$HOME\nB=$(whoami)\nC=`date`\n")
    assert read_env_file(path) == {"A": "$HOME", "B": "$(whoami)", "C": "`date`"}


def test_real_environment_wins_over_the_file(tmp_path):
    path = write(tmp_path, "LLM_PROVIDER=claude\nLLM_MODEL=from-file\n")
    settings = load_settings(path, environ={"LLM_MODEL": "from-environment", "OTHER": "1"})
    assert settings == {"LLM_PROVIDER": "claude", "LLM_MODEL": "from-environment", "OTHER": "1"}


# --- Writing settings (used by scripts/zoho_connect.py) -------------------------------------

import stat

from fieldnote.config import update_env_file


def test_update_env_file_replaces_keys_in_place_and_keeps_everything_else(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# comment\nLLM_PROVIDER=claude\nZOHO_MODE=mock\nZOHO_REFRESH_TOKEN=\n", encoding="utf-8")

    update_env_file(env, {"ZOHO_REFRESH_TOKEN": "1000.abc", "ZOHO_ALLOWED_ORG_ID": "600123"})

    assert env.read_text(encoding="utf-8") == (
        "# comment\nLLM_PROVIDER=claude\nZOHO_MODE=mock\nZOHO_REFRESH_TOKEN=1000.abc\n"
        "ZOHO_ALLOWED_ORG_ID=600123\n")
    assert stat.S_IMODE(env.stat().st_mode) == 0o600  # only the owner can read it
    assert not (tmp_path / ".env.tmp").exists()


def test_update_env_file_creates_a_missing_file(tmp_path):
    env = tmp_path / ".env"
    update_env_file(env, {"A": "1"})
    assert env.read_text(encoding="utf-8") == "A=1\n"


def test_update_env_file_ignores_commented_out_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# ZOHO_MODE=live\nZOHO_MODE=mock\n", encoding="utf-8")
    update_env_file(env, {"ZOHO_MODE": "live"})
    assert env.read_text(encoding="utf-8") == "# ZOHO_MODE=live\nZOHO_MODE=live\n"


@pytest.mark.parametrize("key, value", [("BAD KEY", "x"), ("A", "two\nlines"), ("A", "x\rY=1"), ("", "x")])
def test_update_env_file_refuses_what_would_break_the_file(tmp_path, key, value):
    env = tmp_path / ".env"
    env.write_text("A=1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        update_env_file(env, {key: value})
    assert env.read_text(encoding="utf-8") == "A=1\n"
