"""Starts the web app with the settings from .env.

    .venv/bin/uvicorn --factory fieldnote.main:app

With LLM_PROVIDER=claude in .env, every submitted note makes a real, paid API
call and sends the note's text to Anthropic. Use invented notes only.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from fastapi import FastAPI

from fieldnote.api import create_app
from fieldnote.catalog import Catalog
from fieldnote.config import load_settings
from fieldnote.crm import crm_mode, get_crm
from fieldnote.llm import get_provider

ROOT = Path(__file__).resolve().parents[2]  # the repository folder
DEFAULT_DATABASE = "fieldnote.db"


def build_app(settings: Mapping[str, str], root: Path) -> FastAPI:
    """Build the app from settings. root is the folder that holds data/."""
    # Refuse to start with a CRM mode we cannot run, rather than find out at
    # the first write. In live mode, connect once now: that runs the org check,
    # so the app will not start pointed at the wrong Zoho org. Every write
    # connects and checks again.
    db_path = settings.get("DATABASE_PATH") or root / DEFAULT_DATABASE
    if crm_mode(settings) == "live":
        get_crm(settings, db_path).close()
    catalog_path = root / "data" / "catalog.csv"
    return create_app(
        db_path=db_path,
        provider=get_provider(settings),
        catalog=Catalog.from_csv(catalog_path),
        catalog_path=catalog_path,
        open_crm=lambda: get_crm(settings, db_path),
    )


def app() -> FastAPI:
    return build_app(load_settings(ROOT / ".env"), ROOT)
