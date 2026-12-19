"""Local recording for the asynchronous Agent. The writer never changes a job."""

import json
import logging
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from queue import Full, Queue
from sqlite3 import connect
from threading import Lock, Thread
from time import monotonic

from langsmith import tracing_context

from .trace_schema import (
    EVENTS, JOB_ID, MODES, SPAN, TYPES, checked_event, clean_data, failure_fields, summarize,
)

logger = logging.getLogger(__name__)
_bound = ContextVar("bidpatch_trace", default=None)


def current_trace():
    return _bound.get()


@contextmanager
def bind_trace(trace):
    token = _bound.set(trace)
    try:
        # The explicit local callbacks must be the only observers, even when
        # the parent shell enabled automatic LangSmith uploads.
        with tracing_context(enabled=False, parent=False):
            yield
    finally:
        _bound.reset(token)


def observe(event, **data):
    trace = current_trace()
    if trace is not None:
        trace.emit(event, **data)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _private_directory(path, *, create=True):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise PermissionError("추적 디렉터리는 실행 사용자 전용이어야 합니다.")


def write_private(path, text):
    """Atomic publish, even when a caller has a permissive umask."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(text)
            f.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def write_json(path, data):
    write_private(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _append(path, event):
    flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, 0o600), "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")


def read_record(db: Path, analysis_id: str):
    """Read-only reconciliation for both the background writer and inspect."""
    if not JOB_ID.fullmatch(analysis_id):
        raise ValueError("분석 ID 형식이 올바르지 않습니다.")
    with closing(connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
        row = conn.execute(
            "SELECT analysis_type,status,result_json,failure_json FROM analysis_jobs WHERE id=?",
            (analysis_id,),
        ).fetchone()
    if not row or row[0] not in TYPES:
        raise ValueError("작업 DB에서 해당 분석을 찾지 못했습니다.")
    job = {"analysisId": analysis_id, "type": row[0], "status": row[1],
           "result": json.loads(row[2]) if row[2] else None, "failure": json.loads(row[3]) if row[3] else None}
    return job


def inspect_record(db: Path, analysis_id: str, *, job=None):
    job = job or read_record(db, analysis_id)
    path = db.resolve().parent / "traces" / analysis_id / "events.jsonl"
    events = []
    damaged = False
    try:
        _private_directory(path.parent.parent, create=False)
        _private_directory(path.parent, create=False)
        if path.is_symlink():
            raise PermissionError
        with path.open("rb") as source:
            for line in source:
                if not line.endswith(b"\n"):
                    damaged = True
                    break
                events.append(checked_event(json.loads(line), job, len(events) + 1))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        damaged = True
    return summarize(job, events, damaged=damaged), events


class Trace:
    """Each invocation has one timeline. Only the dispatcher may close it."""

    def __init__(self, analysis_id, kind, sink, *, mode="unknown"):
        self.analysis_id = analysis_id
        self.kind = kind if isinstance(kind, str) and kind in TYPES else "UNKNOWN"
        self.mode = mode
        self.callbacks = None
        self._sink = sink
        self._start = monotonic()
        self._lock = Lock()
        self._seq = 0
        self._partial = False
        self._closed = False

    def partial(self):
        self._partial = True

    def emit(self, event, *, span_id=None, parent_span_id="job", **data):
        with self._lock:
            if self._closed and event not in {"storage.retry", "job.finalized"}:
                return
            if event == "calculation.closed":
                self._closed = True
            try:
                if event not in EVENTS or not SPAN.fullmatch(span_id or "job") or parent_span_id != "job":
                    self.partial()
                    return
                safe = clean_data(data)
                if any(k not in safe and v is not None for k, v in data.items()):
                    self.partial()
                if event == "job.finalized":
                    safe["incomplete"] = self._partial
                self._seq += 1
                self._sink({
                    "schemaVersion": 1, "analysisId": self.analysis_id, "type": self.kind,
                    "seq": self._seq, "at": _now(), "elapsedMs": int((monotonic() - self._start) * 1000),
                    "event": event, "spanId": span_id or "job", "parentSpanId": parent_span_id,
                    "data": safe,
                })
            except Exception:
                # Observation must never replace an analysis result or an exception.
                self.partial()


class TraceJournal:
    """One bounded queue per JobWorker. No I/O on the calculation thread."""

    def __init__(self, db, *, mode="unknown", enabled=True, capacity=4096):
        self.db = Path(db).resolve()
        self.root = self.db.parent / "traces"
        self.mode = mode if mode in MODES else "unknown"
        self.enabled = enabled
        self.queue = Queue(maxsize=capacity)
        self._active = {}
        self._lock = Lock()
        self._thread = Thread(target=self._write_loop, name="bidpatch-traces", daemon=True)

    def start(self):
        if self.enabled:
            try:
                self._thread.start()
            except RuntimeError:
                self.enabled = False
                logger.warning("Trace writer unavailable")

    def stop(self):
        self.enabled = False
        if self._thread.is_alive():
            try:
                self.queue.put(None, timeout=1)
                self._thread.join(timeout=2)
            except Full:
                logger.warning("Trace writer did not drain")

    def _submit(self, obj):
        if self.enabled:
            self.queue.put_nowait(obj)

    def _trace(self, job_id, kind, first):
        with self._lock:
            if job_id not in self._active:
                trace = Trace(job_id, kind, self._submit, mode=self.mode)
                self._active[job_id] = trace
                trace.emit(first)
            return self._active[job_id]

    def request(self, event, kind, job_id=None):
        if not self.enabled:
            return
        if event == "request.accepted":
            self._trace(job_id, kind, event)
        elif event in {"request.reused", "request.conflict"}:
            try:
                self._submit({"event": event, "at": _now(), "type": kind, "analysisId": job_id})
            except Full:
                logger.warning("Dropped trace request event")

    def claim(self, job_id, payload):
        if not self.enabled:
            return None
        kind = payload.get("type") if isinstance(payload, dict) else None
        trace = self._trace(job_id, kind, "job.resumed")
        trace.emit("job.claimed")
        return trace

    def close(self, job_id, outcome):
        if not self.enabled:
            return
        trace = self._trace(job_id, "UNKNOWN", "job.resumed")
        failure = None if isinstance(outcome, dict) else outcome.model_dump()
        trace.emit("calculation.closed", **failure_fields(failure))

    def retry(self, job_id, attempt):
        if self.enabled:
            self._trace(job_id, "UNKNOWN", "job.resumed").emit("storage.retry", attempt=attempt)

    def persisted(self, job_id):
        with self._lock:
            trace = self._active.pop(job_id, None)
        if trace is not None:
            try:
                self._submit(trace)
            except Full:
                logger.warning("Trace incomplete at persistence")

    def _finish(self, trace):
        job = read_record(self.db, trace.analysis_id)
        if job["status"] not in {"FAILED", "SUCCEEDED"}:
            return
        trace.kind = job["type"]
        # All earlier events have drained. Write the terminal event here,
        # without queuing another command behind the shutdown sentinel.
        trace._sink = self._write_event
        trace.emit("job.finalized", jobStatus=job["status"], **failure_fields(job["failure"]))
        self._snapshot(job)

    def _snapshot(self, job):
        job_id = job["analysisId"]
        _private_directory(self.root, create=False)
        _private_directory(self.root / job_id, create=False)
        summary, _ = inspect_record(self.db, job_id, job=job)
        write_json(self.root / job_id / "summary.json", summary)

    def _write_event(self, event):
        _private_directory(self.root)
        if event["event"] in {"request.reused", "request.conflict"}:
            _append(self.root / "requests.jsonl", event)
            return
        job_id = event["analysisId"]
        if not JOB_ID.fullmatch(job_id):
            return
        directory = self.root / job_id
        _private_directory(directory)
        path = directory / "events.jsonl"
        if event["event"] == "job.resumed" and path.exists():
            # No calculation ran while QUEUED. Preserve the original receipt
            # separately rather than splicing two unrelated monotonic clocks.
            path.replace(directory / "before-restart.jsonl")
        _append(path, event)

    def _recover(self):
        if not self.root.exists():
            return
        _private_directory(self.root, create=False)
        for directory in self.root.iterdir():
            if (not JOB_ID.fullmatch(directory.name) or directory.is_symlink()
                    or (directory / "summary.json").exists()):
                continue
            try:
                job = read_record(self.db, directory.name)
                if job["status"] in {"SUCCEEDED", "FAILED"}:
                    self._snapshot(job)
            except (OSError, ValueError, sqlite3.Error):
                logger.warning("Could not reconcile incomplete trace")

    def _write_loop(self):
        try:
            self._recover()
        except Exception:
            logger.warning("Trace recovery unavailable")
        while True:
            task = self.queue.get()
            if task is None:
                return
            try:
                if isinstance(task, Trace):
                    self._finish(task)
                else:
                    self._write_event(task)
            except Exception:
                logger.warning("Local trace write incomplete")
