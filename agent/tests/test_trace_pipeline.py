"""Persistence boundaries, local-only export, and privacy regression tests."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

from fastapi.testclient import TestClient

from agent.api import ANALYSES_PATH, create_app
from agent.contracts import InitialChecklistResult
from agent.job_store import JobStore
from agent.trace_demo import run
from agent.trace_export import bundle
from agent.trace_langsmith import export_langsmith
from agent.tracing import TraceJournal, current_trace, inspect_record, read_record, write_json
from agent.worker import JobWorker

CANARY = "secret-never-write-to-events"
REQUEST = {"type": "INITIAL_CHECKLIST", "noticeVersionId": CANARY}
HEADERS = {"Authorization": f"Bearer {CANARY}", "Idempotency-Key": CANARY}


def success(request):
    return InitialChecklistResult(noticeVersionId=request.noticeVersionId, checklistItems=[], submissionUnits=[])


class TracePersistenceTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.db = self.root / "jobs.sqlite3"
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("no network")))

    def client(self, runner=success, **opts):
        return TestClient(create_app(job_db=self.db, service_token=CANARY, run_job=runner, **opts))

    def test_input_failure_and_duplicate_are_separate_and_no_secret_is_saved(self):
        with patch.dict(os.environ, {"BIDPATCH_INPUT_SOURCE": "manifest"}, clear=True):
            with TestClient(create_app(job_db=self.db, service_token=CANARY)) as client:
                response = client.post(ANALYSES_PATH, json=REQUEST, headers=HEADERS)
                ident = response.json()["analysisId"]
                self.assertEqual(response.status_code, 202)
                again = client.post(ANALYSES_PATH, json=REQUEST, headers=HEADERS)
                self.assertEqual(again.json(), response.json())
                changed = {**REQUEST, "noticeVersionId": "different"}
                self.assertEqual(client.post(ANALYSES_PATH, json=changed, headers=HEADERS).status_code, 409)
                self.wait(client, ident)
        summary, events = inspect_record(self.db, ident)
        self.assertEqual(summary["jobStatus"], "FAILED")
        self.assertEqual(summary["code"], "INPUT_SOURCE_NOT_CONFIGURED")
        self.assertEqual(summary["traceStatus"], "COMPLETE")
        self.assertEqual(summary["models"]["calls"], 0)
        self.assertEqual(events[0]["event"], "request.accepted")
        requests = (self.root / "traces/requests.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(r)["event"] for r in requests], ["request.reused", "request.conflict"])
        for file in (self.root / "traces").rglob("*.json*"):
            self.assertNotIn(CANARY, file.read_text())
            self.assertEqual(file.stat().st_mode & 0o077, 0)

    def wait(self, client, ident):
        for _ in range(250):
            status = client.get(f"{ANALYSES_PATH}/{ident}", headers=HEADERS).json()["status"]
            if status in {"FAILED", "SUCCEEDED"}:
                return status
            Event().wait(0.01)
        self.fail("job did not terminate")

    def test_recording_disabled_or_unwritable_preserves_api_result(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), patch("agent.tracing._append", side_effect=OSError(CANARY)) as append:
                with self.client(trace_enabled=enabled) as client:
                    job = client.post(ANALYSES_PATH, json=REQUEST, headers={**HEADERS, "Idempotency-Key": str(enabled)})
                    ident = job.json()["analysisId"]
                    self.assertEqual(self.wait(client, ident), "SUCCEEDED")
                self.assertEqual(append.called, enabled)
                self.assertEqual(inspect_record(self.db, ident)[0]["traceStatus"], "UNAVAILABLE")

    def test_late_response_and_recovery_never_invent_missing_history(self):
        release = Event()
        late = Event()
        self.addCleanup(release.set)

        def slow(req):
            trace = current_trace()
            trace.emit("model.started", span_id="model-1", phase="analysis")
            release.wait(3)
            trace.emit("model.finished", span_id="model-1", totalTokens=50)
            late.set()
            return success(req)

        with self.client(slow, job_timeout_seconds=0.15) as client:
            ident = client.post(ANALYSES_PATH, json=REQUEST, headers=HEADERS).json()["analysisId"]
            self.assertEqual(self.wait(client, ident), "FAILED")
            release.set()
            self.assertTrue(late.wait(1))
        summary, events = inspect_record(self.db, ident)
        self.assertEqual(summary["code"], "ANALYSIS_TIMEOUT")
        self.assertEqual(summary["traceStatus"], "PARTIAL")
        self.assertFalse(summary["usageComplete"])
        self.assertNotIn("model.finished", [e["event"] for e in events])
        root = self.root / "traces" / ident
        (root / "summary.json").unlink()
        with self.client():
            pass
        self.assertEqual(json.loads((root / "summary.json").read_text()), summary)
        self.assertEqual(inspect_record(self.db, ident)[1], events)

    def test_full_queue_cannot_stall_or_create_a_complete_history(self):
        journal = TraceJournal(self.db, capacity=1)
        job = "ana_" + "1" * 32
        journal.request("request.accepted", REQUEST["type"], job)
        trace = journal.claim(job, REQUEST)
        journal.queue.get_nowait()
        trace.emit("job.finalized", jobStatus="SUCCEEDED")
        self.assertTrue(journal.queue.get_nowait()["data"]["incomplete"])

    def test_invalid_queued_payload_does_not_crash_claim_recorder(self):
        for payload in ({}, {"type": []}, []):
            journal = TraceJournal(self.db)
            trace = journal.claim("ana_" + "1" * 32, payload)
            self.assertEqual(trace.kind, "UNKNOWN")

    def test_submit_receipt_precedes_claim_and_retries_do_not_rerun_model(self):
        store = JobStore(self.db)
        store.initialize()
        ran = []
        written = Event()
        release = Event()
        real_enqueue = store.enqueue
        def delayed_enqueue(*args):
            receipt = real_enqueue(*args)
            written.set()
            release.wait(2)
            return receipt

        def calculate(ident, payload):
            ran.append(ident)
            return {"noticeVersionId": CANARY, "checklistItems": [], "submissionUnits": []}

        original = store.succeed

        def flaky(ident, result):
            if save.call_count == 1:
                raise sqlite3.OperationalError("locked")
            original(ident, result)

        with patch.object(store, "enqueue", side_effect=delayed_enqueue), \
                patch.object(store, "succeed", side_effect=flaky) as save, \
                JobWorker(store, calculate, 5) as worker:
            submit = Thread(target=worker.submit, args=(CANARY, REQUEST))
            submit.start()
            self.assertTrue(written.wait(1))
            worker.wake.set()
            ident, = store.queued_ids()
            release.set()
            submit.join(timeout=1)
            for _ in range(100):
                if store.get(ident)["status"] == "SUCCEEDED":
                    break
                Event().wait(0.02)
        summary, events = inspect_record(self.db, ident)
        self.assertEqual(summary["jobStatus"], "SUCCEEDED")
        self.assertEqual(summary["storageRetries"], 1)
        self.assertEqual(ran, [ident])
        self.assertEqual([e["event"] for e in events[:2]], ["request.accepted", "job.claimed"])
        self.assertEqual(events[-1]["event"], "job.finalized")
        self.assertFalse(worker.traces._active)


class TraceExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.folder.cleanup)
        cls.root = Path(cls.folder.name) / "qa"
        with redirect_stdout(StringIO()):
            run(cls.root)
        cls.db = cls.root / "jobs.sqlite3"
        cls.cases = cls.root / "cases.json"
        cls.case = json.loads(cls.cases.read_text())["cases"][2]
        cls.ident = cls.case["analysisId"]

    def setUp(self):
        self.dest = Path(self.enterContext(tempfile.TemporaryDirectory())) / "bundle"
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))

    def test_bundle_and_preview_use_observed_metadata_only(self):
        with patch.dict(os.environ, {"LANGSMITH_PROJECT": "BidPatchQA"}, clear=True):
            result = bundle(self.db, self.cases, self.dest)
            self.assertEqual(result["real"], 0)
            preview = export_langsmith(self.dest)
            self.assertEqual(preview["cases"], 5)
            self.assertEqual(set(preview["executionModes"].values()), {"scripted"})
            self.assertEqual(preview["status"], "PREVIEW")
        text = "\n".join(f.read_text() for f in self.dest.rglob("*") if f.is_file())
        self.assertNotIn(self.ident, text)
        self.assertNotIn("무상", text)
        self.assertNotIn("proposal-", text)
        self.assertNotIn("OPENAI_API_KEY", text)
        self.assertIn("INLINE_GAP", text)
        self.assertEqual(json.loads((self.dest / "case-C/summary.json").read_text())["reusedRequests"], 1)
        with self.assertRaises(ValueError):
            bundle(self.db, self.cases, self.dest)
        evidence_dir = self.dest.parent / "examples"
        bundle(self.db, self.cases, evidence_dir, include_demo_evidence=True)
        self.assertIn("무상", (evidence_dir / "case-C/summary.md").read_text())
        self.assertEqual((evidence_dir / "transport.json").read_bytes(), (self.dest / "transport.json").read_bytes())

    def test_reject_duplicates_relabeling_and_path_escape(self):
        cases = self.dest.parent / "cases.json"
        for entry in ([self.case, {**self.case, "caseId": "F"}], [{**self.case, "caseId": "../leak"}],
                      [{**self.case, "executionMode": "real"}], [{**self.case, "analysisId": "../secret"}]):
            write_json(cases, {"cases": entry})
            with self.assertRaises(ValueError):
                bundle(self.db, cases, self.dest)
            self.assertFalse(self.dest.exists())

    def test_detect_missing_links_mismatched_database_and_damaged_jsonl(self):
        path = self.root / "traces" / self.ident / "events.jsonl"
        before = path.read_bytes()
        self.addCleanup(path.write_bytes, before)
        job = read_record(self.db, self.ident)
        job["result"]["items"][0]["status"] = "SATISFIED"
        self.assertEqual(inspect_record(self.db, self.ident, job=job)[0]["traceStatus"], "PARTIAL")
        rows = [json.loads(line) for line in before.splitlines()]
        rows = [row for row in rows if row["event"] != "evidence.linked"]
        for i, row in enumerate(rows, 1):
            row["seq"] = i
        edited = "".join(json.dumps(r) + "\n" for r in rows).encode()
        for broken in (before + b'{"incomplete"', before.replace(b'"scripted"', b'"wrong-value"'), edited,
                       before.replace(b'"readBlocks":1', b'"readBlocks":0'),
                       before.replace(b'list_checklist_items', b'list_documents')):
            path.write_bytes(broken)
            with self.assertRaisesRegex(ValueError, "완전"):
                bundle(self.db, self.cases, self.dest)
            self.assertFalse(self.dest.exists())
