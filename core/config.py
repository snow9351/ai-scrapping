"""Loads .env once, before anything reads a setting. Import this first."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{(ROOT / 'outreach.db').as_posix()}")
