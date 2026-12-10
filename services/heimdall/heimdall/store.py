"""Incident store on SQLite: one row per incident, the full document as JSON.

A few columns are copied out of the document so the common lookups (open incident
of a namespace, latest incidents) do not have to parse every row.
"""

import sqlite3
import threading
from pathlib import Path

from heimdall.models import Incident

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    namespace  TEXT NOT NULL,
    status     TEXT NOT NULL,
    opened_at  TEXT NOT NULL,
    document   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS incidents_open ON incidents (namespace, status);
"""


class IncidentStore:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._lock = threading.Lock()

    def ping(self) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1").fetchone() == (1,)

    def save(self, incident: Incident) -> Incident:
        """Inserts a new incident (and sets its id) or replaces an existing one."""
        with self._lock, self._conn:
            if incident.id is None:
                cursor = self._conn.execute(
                    "INSERT INTO incidents (namespace, status, opened_at, document) VALUES (?, ?, ?, '{}')",
                    (incident.namespace, incident.status, incident.opened_at.isoformat()),
                )
                incident.id = cursor.lastrowid
            self._conn.execute(
                "UPDATE incidents SET namespace = ?, status = ?, document = ? WHERE id = ?",
                (incident.namespace, incident.status, incident.model_dump_json(), incident.id),
            )
        return incident

    def get(self, incident_id: int) -> Incident | None:
        with self._lock:
            row = self._conn.execute("SELECT document FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        return Incident.model_validate_json(row[0]) if row else None

    def find_open(self, namespace: str) -> Incident | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT document FROM incidents WHERE namespace = ? AND status = 'open' "
                "ORDER BY id DESC LIMIT 1",
                (namespace,),
            ).fetchone()
        return Incident.model_validate_json(row[0]) if row else None

    def list(self, status: str | None = None, limit: int = 50) -> list[Incident]:
        query = "SELECT document FROM incidents"
        params: tuple = ()
        if status:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY id DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(query, (*params, limit)).fetchall()
        return [Incident.model_validate_json(row[0]) for row in rows]

    def count_open(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM incidents WHERE status = 'open'").fetchone()[0]
