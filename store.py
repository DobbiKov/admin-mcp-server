"""SQLite storage for tool definitions and variables."""
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tools (
    name TEXT PRIMARY KEY,
    definition TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS variables (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: Path):
        self.path = str(path)
        with self._db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    # ---------------------------------------------------------------- tools
    def list_tools(self) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT definition, updated_at FROM tools ORDER BY name").fetchall()
        return [{**json.loads(r["definition"]), "updated_at": r["updated_at"]} for r in rows]

    def get_tool(self, name: str) -> dict | None:
        with self._db() as db:
            r = db.execute("SELECT definition, updated_at FROM tools WHERE name=?", (name,)).fetchone()
        return {**json.loads(r["definition"]), "updated_at": r["updated_at"]} if r else None

    def save_tool(self, defn: dict, replace_name: str | None = None) -> None:
        """Insert or update. `replace_name` is the previous name when a tool is renamed."""
        defn = {k: v for k, v in defn.items() if k != "updated_at"}
        defn.setdefault("enabled", True)
        with self._db() as db:
            if replace_name and replace_name != defn["name"]:
                db.execute("DELETE FROM tools WHERE name=?", (replace_name,))
            db.execute(
                "INSERT INTO tools(name, definition, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET definition=excluded.definition, updated_at=excluded.updated_at",
                (defn["name"], json.dumps(defn, ensure_ascii=False), self._now()),
            )

    def delete_tool(self, name: str) -> bool:
        with self._db() as db:
            return db.execute("DELETE FROM tools WHERE name=?", (name,)).rowcount > 0

    # ------------------------------------------------------------ variables
    def get_variables(self) -> dict:
        with self._db() as db:
            return {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM variables")}

    def set_variables(self, variables: dict) -> None:
        with self._db() as db:
            db.execute("DELETE FROM variables")
            db.executemany("INSERT INTO variables(key, value) VALUES(?,?)", list(variables.items()))

    # ------------------------------------------------------- import / export
    def export_config(self) -> dict:
        tools = [{k: v for k, v in t.items() if k != "updated_at"} for t in self.list_tools()]
        return {"variables": self.get_variables(), "tools": tools}

    def import_config(self, config: dict) -> None:
        self.set_variables(config.get("variables", {}))
        for defn in config.get("tools", []):
            self.save_tool(defn)

    def import_json_if_empty(self, path: Path) -> bool:
        """First run: seed the database from tools.json."""
        if self.list_tools() or not Path(path).exists():
            return False
        self.import_config(json.loads(Path(path).read_text(encoding="utf-8")))
        logger.info("Database seeded from %s", path)
        return True
