"""Persistent state for the internal analysis API."""

import fcntl
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import sleep
from typing import Any
from uuid import uuid4


TERMINAL_WRITE_ATTEMPTS = 3
TERMINAL_WRITE_RETRY_DELAY = 0.1


class IdempotencyConflict(ValueError):
    """An existing idempotency key was sent with a different request."""


class JobStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()

    @contextmanager
    def worker_lock(self) -> Iterator[None]:
        """Keep a single worker responsible for recovery and execution per database."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(f"{self.path.name}.lock")
        with lock_path.open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(f"An analysis worker already owns the database {self.path}.") from exc
            yield

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            yield connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS analysis_jobs (
                    id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    analysis_type TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED')),
                    result_json TEXT,
                    failure_json TEXT
                )
                """)

    def enqueue(self, idempotency_key: str, request: dict[str, Any]) -> tuple[str, bool]:
        request_json = json.dumps(request, sort_keys=True, ensure_ascii=False)
        analysis_id = f"ana_{uuid4().hex}"
        with self._connect() as connection:
            inserted = connection.execute(
                """
                INSERT INTO analysis_jobs (id, idempotency_key, analysis_type, request_json, status)
                VALUES (?, ?, ?, ?, 'QUEUED')
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                (analysis_id, idempotency_key, request["type"], request_json),
            )
            if inserted.rowcount == 1:
                return analysis_id, True
            existing_id, existing_request = connection.execute(
                "SELECT id, request_json FROM analysis_jobs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing_request != request_json:
                raise IdempotencyConflict("This idempotency key already identifies a different request.")
            return existing_id, False

    def queued_ids(self) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute("SELECT id FROM analysis_jobs WHERE status = 'QUEUED' ORDER BY rowid")
            return [analysis_id for (analysis_id,) in rows]

    def fail_interrupted_jobs(self, failure: dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE analysis_jobs SET status = 'FAILED', failure_json = ? WHERE status = 'RUNNING'",
                (json.dumps(failure, ensure_ascii=False),),
            )

    def claim(self, analysis_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            updated = connection.execute(
                "UPDATE analysis_jobs SET status = 'RUNNING' WHERE id = ? AND status = 'QUEUED'",
                (analysis_id,),
            )
            if updated.rowcount != 1:
                return None
            (request_json,) = connection.execute(
                "SELECT request_json FROM analysis_jobs WHERE id = ?",
                (analysis_id,),
            ).fetchone()
            return json.loads(request_json)

    def get(self, analysis_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT analysis_type, status, result_json, failure_json FROM analysis_jobs WHERE id = ?",
                (analysis_id,),
            ).fetchone()
        if row is None:
            return None
        analysis_type, status, result_json, failure_json = row
        return {
            "analysisId": analysis_id,
            "type": analysis_type,
            "status": status,
            "result": json.loads(result_json) if result_json is not None else None,
            "failure": json.loads(failure_json) if failure_json is not None else None,
        }

    def fail_incomplete(self, analysis_id: str, failure: dict[str, Any], *, unclaimed: bool) -> None:
        """Minimal fallback when starting a job or writing its final result failed."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE analysis_jobs SET status = 'FAILED', failure_json = ? WHERE id = ? AND status = ?",
                (json.dumps(failure, ensure_ascii=False), analysis_id, "QUEUED" if unclaimed else "RUNNING"),
            )

    def succeed(self, analysis_id: str, result: dict[str, Any]) -> None:
        self._save_terminal(analysis_id, result_json=json.dumps(result, ensure_ascii=False))

    def fail(self, analysis_id: str, failure: dict[str, Any]) -> None:
        self._save_terminal(analysis_id, failure_json=json.dumps(failure, ensure_ascii=False))

    def _save_terminal(
        self, analysis_id: str, *, result_json: str | None = None, failure_json: str | None = None
    ) -> None:
        status = "SUCCEEDED" if result_json is not None else "FAILED"
        for attempt in range(TERMINAL_WRITE_ATTEMPTS):
            try:
                with self._connect() as connection:
                    connection.execute(
                        "UPDATE analysis_jobs SET status = ?, result_json = ?, failure_json = ? "
                        "WHERE id = ? AND status = 'RUNNING'",
                        (status, result_json, failure_json, analysis_id),
                    )
            except sqlite3.OperationalError as exc:
                # Extended SQLite error codes keep the primary code in the low byte.
                code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or attempt + 1 == TERMINAL_WRITE_ATTEMPTS:
                    raise
                sleep(TERMINAL_WRITE_RETRY_DELAY)
            else:
                return
