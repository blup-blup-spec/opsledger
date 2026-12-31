"""Opens the SQLite database. Every other file gets its connection from here."""
import sqlite3
from datetime import date
from pathlib import Path

ROOT = Path(__file__).parent
DB_PATH = ROOT.parent / "opsledger.db"

# The shop's fixed "today". Refund windows count days, so with the real date
# the sample orders would expire and the tests would change every day.
DEMO_TODAY = date(2026, 12, 31)


def connect(path: Path | str = DB_PATH, must_exist: bool = False) -> sqlite3.Connection:
    """must_exist stops SQLite from quietly creating an empty file when the database is gone."""
    conn = sqlite3.connect(f"{Path(path).as_uri()}?mode=rw", uri=True) if must_exist else sqlite3.connect(path)
    conn.row_factory = sqlite3.Row             # read columns by name
    conn.execute("PRAGMA foreign_keys = ON")   # SQLite leaves this off by default
    return conn
