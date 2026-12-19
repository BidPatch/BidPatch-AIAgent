"""Single SQLite job owner. Calculation threads never write to the job store."""

import logging
import math
import sqlite3
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic

from .contracts import AnalysisFailure
from .job_store import JobStore
from .tracing import TraceJournal, bind_trace


logger = logging.getLogger(__name__)
Outcome = dict | AnalysisFailure
RECHECK_SECONDS = 0.25
MAX_ATTEMPTS = 4


@dataclass
class Active:
    job_id: str
    deadline: float
    result: Future[tuple[float, Outcome]]


@dataclass
class PendingWrite:
    outcome: Outcome
    claim_failed: bool = False
    attempts: int = 0
    retry_at: float = 0


def _retryable(code: str, detail: str) -> AnalysisFailure:
    return AnalysisFailure(code=code, detail=detail, retryable=True)


class JobWorker:
    """Own claims, deadlines and final writes under JobStore.worker_lock()."""

    def __init__(self, store: JobStore, calculate: Callable[[str, dict], Outcome], timeout: float,
                 *, trace_mode: str = "unknown", trace_enabled: bool = True):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("분석 제한 시간은 0보다 큰 초 단위 숫자여야 합니다.")
        self.store = store
        self.traces = TraceJournal(store.path, mode=trace_mode, enabled=trace_enabled)
        self._admission = Lock()
        self.calculate = calculate
        self.timeout = timeout
        self.active: Active | None = None
        self.pending: dict[str, PendingWrite] = {}
        self.claim_errors: dict[str, int] = {}
        self.wake = Event()
        self.stopping = Event()
        self.thread = Thread(target=self._run, name="bidpatch-dispatcher", daemon=True)
        # One active calculation, plus room to continue after a blocking call times out.
        # Python cannot cancel a thread inside an external API call.
        self.capacity = BoundedSemaphore(2)

    def __enter__(self):
        self.traces.start()
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stopping.set()
        self.wake.set()
        self.thread.join()
        self.traces.stop()

    def submit(self, key: str, payload: dict) -> str:
        # A periodic queue scan can see the commit before the API thread wakes
        # us. Publish the receipt before allowing the new job to be claimed.
        with self._admission:
            job_id, created = self.store.enqueue(key, payload)
            self.traces.request("request.accepted" if created else "request.reused", payload["type"], job_id)
        if created:
            self.wake.set()
        return job_id

    def _run(self) -> None:
        while not self.stopping.is_set():
            self.wake.clear()
            self._collect()
            self._persist()
            if self.active is None:
                try:
                    queued = self.store.queued_ids()
                    # An error at commit can leave a RUNNING row even though no
                    # payload reached us. This dispatcher is its sole owner.
                    for job_id in self.claim_errors.keys() - set(queued):
                        self._queue_claim_failure(job_id)
                    for job_id in queued:
                        if self.stopping.is_set():
                            return
                        if job_id not in self.pending:
                            self._start(job_id)
                            if self.active is not None:
                                break
                except sqlite3.Error:
                    logger.warning("Cannot scan queued analyses, retrying", exc_info=True)
            delay = RECHECK_SECONDS if self.pending or self.claim_errors else 2.0
            if self.active is not None:
                delay = min(delay, self.active.deadline - monotonic())
            self.wake.wait(max(0.0, delay))
        # Flush completed work. Leave unfinished calls for startup recovery.
        self._collect()
        self._persist()

    def _start(self, job_id: str) -> None:
        try:
            with self._admission:
                payload = self.store.claim(job_id)
        except sqlite3.Error:
            attempts = self.claim_errors.get(job_id, 0) + 1
            self.claim_errors[job_id] = attempts
            if attempts >= MAX_ATTEMPTS:
                self._queue_claim_failure(job_id)
            return
        self.claim_errors.pop(job_id, None)
        if payload is None:
            return
        trace = self.traces.claim(job_id, payload)
        if not self.capacity.acquire(blocking=False):
            self.pending[job_id] = PendingWrite(_retryable("WORKER_BUSY", "이전 분석 호출이 지연되고 있습니다. 잠시 후 다시 시도해 주세요."))
            self.traces.close(job_id, self.pending[job_id].outcome)
            return
        active = Active(job_id, monotonic() + self.timeout, Future())
        self.active = active

        def calculate() -> None:
            try:
                with bind_trace(trace):
                    outcome = self.calculate(job_id, payload)
            except Exception:
                logger.exception("Unexpected worker error for %s", job_id)
                outcome = _retryable("ANALYSIS_INTERRUPTED", "분석을 완료하지 못했습니다. 다시 시도해 주세요.")
            finally:
                self.capacity.release()
            active.result.set_result((monotonic(), outcome))
            self.wake.set()

        try:
            Thread(target=calculate, name="bidpatch-analysis", daemon=True).start()
        except RuntimeError:
            self.capacity.release()
            self.active = None
            self.pending[job_id] = PendingWrite(_retryable("WORKER_BUSY", "분석을 시작하지 못했습니다. 다시 시도해 주세요."))
            self.traces.close(job_id, self.pending[job_id].outcome)

    def _collect(self) -> None:
        active = self.active
        if active is None:
            return
        if active.result.done():
            finished, outcome = active.result.result()
        elif monotonic() < active.deadline:
            return
        else:
            finished = math.inf
        if finished > active.deadline:
            outcome = _retryable("ANALYSIS_TIMEOUT", "분석 제한 시간이 지났습니다. 새 시도로 다시 접수해 주세요.")
        # Forget the future. A late calculation cannot overwrite a timeout.
        self.pending[active.job_id] = PendingWrite(outcome)
        self.traces.close(active.job_id, outcome)
        self.active = None

    def _queue_claim_failure(self, job_id: str) -> None:
        self.claim_errors.pop(job_id)
        self.pending[job_id] = PendingWrite(
            _retryable("CLAIM_FAILED", "작업 인수 결과를 확인할 수 없습니다. 새 시도로 접수해 주세요."),
            claim_failed=True,
        )
        self.traces.close(job_id, self.pending[job_id].outcome)

    def _resolve_failed_claim(self, job_id: str, failure: dict) -> bool:
        # No calculation was launched for this ID. A lost acknowledgement,
        # including on the final attempt, can leave either nonterminal state.
        row = self.store.get(job_id)
        if row is None:
            return False
        if row["status"] in {"SUCCEEDED", "FAILED"}:
            return True
        self.store.fail_incomplete(job_id, failure, unclaimed=row["status"] == "QUEUED")
        # Conditional writes can affect zero rows without raising an exception.
        row = self.store.get(job_id)
        return row is not None and row["status"] in {"SUCCEEDED", "FAILED"}

    def _persist(self) -> None:
        for job_id, write in list(self.pending.items()):
            if write.retry_at > monotonic():
                continue
            try:
                if isinstance(write.outcome, AnalysisFailure):
                    failure = write.outcome.model_dump(mode="json")
                    if write.claim_failed:
                        if not self._resolve_failed_claim(job_id, failure):
                            self.traces.retry(job_id, write.attempts + 1)
                            write.retry_at = monotonic() + RECHECK_SECONDS
                            continue
                    elif write.attempts >= MAX_ATTEMPTS:
                        self.store.fail_incomplete(job_id, failure, unclaimed=False)
                    else:
                        self.store.fail(job_id, failure)
                else:
                    self.store.succeed(job_id, write.outcome)
            except sqlite3.Error:
                write.attempts += 1
                self.traces.retry(job_id, write.attempts)
                write.retry_at = monotonic() + min(5.0, RECHECK_SECONDS * write.attempts)
                if write.attempts == MAX_ATTEMPTS:
                    logger.exception("Unable to persist analysis %s", job_id)
                    if not isinstance(write.outcome, AnalysisFailure):
                        write.outcome = _retryable(
                            "RESULT_PERSISTENCE_FAILED", "분석 결과를 저장하지 못했습니다. 새 시도로 접수해 주세요."
                        )
                # If even a failure can't be saved, keep retrying when SQLite recovers.
            else:
                del self.pending[job_id]
                self.traces.persisted(job_id)
