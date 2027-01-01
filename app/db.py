from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class JarvisDB:
    def __init__(self, db_path: str = "data/jarvis.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS calls (
                    id TEXT PRIMARY KEY,
                    external_call_id TEXT,
                    provider TEXT NOT NULL,
                    direction TEXT NOT NULL DEFAULT 'inbound',
                    language TEXT NOT NULL DEFAULT 'auto',
                    caller_number TEXT NOT NULL,
                    caller_name TEXT DEFAULT '',
                    script_message TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    urgency TEXT NOT NULL DEFAULT 'normal',
                    urgency_reason TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    sentiment TEXT DEFAULT 'neutral',
                    owner_notified INTEGER NOT NULL DEFAULT 0,
                    transcript_json TEXT NOT NULL DEFAULT '[]',
                    started_at TEXT NOT NULL,
                    ended_at TEXT
                );

                CREATE TABLE IF NOT EXISTS escalations (
                    id TEXT PRIMARY KEY,
                    call_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    owner_number TEXT NOT NULL,
                    caller_number TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    urgency TEXT NOT NULL,
                    status TEXT NOT NULL,
                    external_call_id TEXT,
                    details_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (call_id) REFERENCES calls(id)
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    call_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    details TEXT DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'follow_up',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    due_date TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    artifact_path TEXT,
                    execution_log TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (call_id) REFERENCES calls(id)
                );
                """
            )
            # Lightweight forward-migration for existing DBs
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(calls)").fetchall()}
            if "direction" not in cols:
                conn.execute("ALTER TABLE calls ADD COLUMN direction TEXT NOT NULL DEFAULT 'inbound'")
            if "language" not in cols:
                conn.execute("ALTER TABLE calls ADD COLUMN language TEXT NOT NULL DEFAULT 'auto'")
            if "script_message" not in cols:
                conn.execute("ALTER TABLE calls ADD COLUMN script_message TEXT DEFAULT ''")

    def create_call(
        self,
        provider: str,
        caller_number: str,
        caller_name: str = "",
        external_call_id: str | None = None,
        call_id: str | None = None,
        direction: str = "inbound",
        language: str = "auto",
        script_message: str = "",
    ) -> dict[str, Any]:
        cid = call_id or f"call_{uuid.uuid4().hex[:12]}"
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO calls (
                    id, external_call_id, provider, direction, language,
                    caller_number, caller_name, script_message,
                    status, transcript_json, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', '[]', ?)
                """,
                (
                    cid,
                    external_call_id,
                    provider,
                    direction,
                    language,
                    caller_number,
                    caller_name,
                    script_message,
                    now,
                ),
            )
        return self.get_call(cid)  # type: ignore[return-value]

    def append_transcript(self, call_id: str, role: str, text: str) -> dict[str, Any]:
        call = self.get_call(call_id)
        if not call:
            raise KeyError(f"Call {call_id} not found")
        transcript = call["transcript"]
        transcript.append({"role": role, "text": text, "timestamp": utc_now()})
        with self._connect() as conn:
            conn.execute(
                "UPDATE calls SET transcript_json = ? WHERE id = ?",
                (json.dumps(transcript), call_id),
            )
        return self.get_call(call_id)  # type: ignore[return-value]

    def update_call(self, call_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {
            "status",
            "urgency",
            "urgency_reason",
            "summary",
            "sentiment",
            "owner_notified",
            "ended_at",
            "external_call_id",
            "language",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            call = self.get_call(call_id)
            if not call:
                raise KeyError(f"Call {call_id} not found")
            return call
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [call_id]
        with self._connect() as conn:
            conn.execute(f"UPDATE calls SET {set_clause} WHERE id = ?", values)
        call = self.get_call(call_id)
        if not call:
            raise KeyError(f"Call {call_id} not found")
        return call

    def get_call(self, call_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
        if not row:
            return None
        return self._serialize_call(row)

    def find_call_by_external_id(self, external_call_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM calls WHERE external_call_id = ? ORDER BY started_at DESC LIMIT 1",
                (external_call_id,),
            ).fetchone()
        if not row:
            return None
        return self._serialize_call(row)

    def list_calls(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM calls ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._serialize_call(r) for r in rows]

    def create_escalation(
        self,
        call_id: str,
        provider: str,
        owner_number: str,
        caller_number: str,
        reason: str,
        summary: str,
        urgency: str,
        status: str,
        external_call_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eid = f"esc_{uuid.uuid4().hex[:12]}"
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO escalations (
                    id, call_id, provider, owner_number, caller_number,
                    reason, summary, urgency, status, external_call_id,
                    details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    call_id,
                    provider,
                    owner_number,
                    caller_number,
                    reason,
                    summary,
                    urgency,
                    status,
                    external_call_id,
                    json.dumps(details or {}),
                    now,
                ),
            )
            conn.execute("UPDATE calls SET owner_notified = 1 WHERE id = ?", (call_id,))
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM escalations WHERE id = ?", (eid,)).fetchone()
        return self._serialize_escalation(row)

    def list_escalations(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM escalations ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._serialize_escalation(r) for r in rows]

    def create_task(
        self,
        call_id: str,
        title: str,
        details: str = "",
        category: str = "follow_up",
        priority: str = "normal",
        due_date: str | None = None,
        status: str = "pending",
        artifact_path: str | None = None,
        execution_log: str = "",
    ) -> dict[str, Any]:
        tid = f"task_{uuid.uuid4().hex[:12]}"
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    id, call_id, title, details, category, priority, due_date,
                    status, artifact_path, execution_log, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    call_id,
                    title,
                    details,
                    category,
                    priority,
                    due_date,
                    status,
                    artifact_path,
                    execution_log,
                    now,
                    now,
                ),
            )
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        return dict(row)

    def update_task_status(
        self, task_id: str, status: str, execution_log: str | None = None
    ) -> dict[str, Any] | None:
        now = utc_now()
        with self._connect() as conn:
            if execution_log is not None:
                conn.execute(
                    "UPDATE tasks SET status = ?, execution_log = ?, updated_at = ? WHERE id = ?",
                    (status, execution_log, now, task_id),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                    (status, now, task_id),
                )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    def list_tasks(self, limit: int = 100, call_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if call_id:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE call_id = ? ORDER BY created_at DESC LIMIT ?",
                    (call_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _serialize_call(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["owner_notified"] = bool(data["owner_notified"])
        try:
            data["transcript"] = json.loads(data.pop("transcript_json") or "[]")
        except json.JSONDecodeError:
            data["transcript"] = []
        return data

    @staticmethod
    def _serialize_escalation(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        try:
            data["details"] = json.loads(data.pop("details_json") or "{}")
        except json.JSONDecodeError:
            data["details"] = {}
        return data
