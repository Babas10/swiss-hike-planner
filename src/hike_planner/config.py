"""Settings read from the environment (and an optional .env file)."""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.getenv("HIKE_DATA_DIR", ROOT / "data"))
CACHE_DIR = DATA_DIR / "raw"

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://hike:hike@localhost:5432/hike")
# The longest any query may run, in ms (0: no limit). The web app sets it, so an odd
# request cannot keep Postgres busy; loading data leaves it off.
STATEMENT_TIMEOUT_MS = int(os.getenv("HIKE_STATEMENT_TIMEOUT_MS", "0"))

EMBED_MODEL = os.getenv("HIKE_EMBED_MODEL", "voyage-4")
EMBED_DIM = 1024  # must match vector(1024) in sql/schema.sql

# Sent to the public APIs we call, as their usage policies ask.
USER_AGENT = "swiss-hike-planner/0.1"
