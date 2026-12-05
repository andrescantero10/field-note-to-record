"""Settings: read from a .env file and from environment variables.

This is the one place the app looks at its environment. Everything else is
handed the settings it needs. Values are secrets (API keys): never print or
log what these functions return.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


def read_env_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """Read KEY=value lines from a file. A missing file gives no settings.

    Blank lines, lines starting with # and lines without = are skipped.
    Quotes around a value are removed. Nothing is evaluated or expanded.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}

    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def update_env_file(path: str | os.PathLike[str], values: Mapping[str, str]) -> None:
    """Set KEY=value lines in a .env file, keeping every other line as it is.

    A key already in the file is replaced where it stands; a new key is added
    at the end. The file is written to a temporary file first and then moved
    into place, and only its owner may read it. Values must be one line.
    """
    for key, value in values.items():
        if not key.isidentifier() or "\n" in value or "\r" in value:
            raise ValueError(f"cannot write setting {key!r}")
    target = Path(path)
    lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
    remaining = dict(values)
    for i, line in enumerate(lines):
        key = line.partition("=")[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in remaining:
            lines[i] = f"{key}={remaining.pop(key)}"
    lines += [f"{key}={value}" for key, value in remaining.items()]
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)


def load_settings(
    env_file: str | os.PathLike[str] = ".env",
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The settings from env_file, overridden by real environment variables.
    environ defaults to os.environ; tests pass their own."""
    return {**read_env_file(env_file), **(os.environ if environ is None else environ)}
