"""Private checkpoints, deterministic replay and redacted diagnostics."""

import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from agent import initial_checklist, validation_capture
from agent.analysis import DocumentReader
from agent.analysis_service import execute_job
from agent.contracts import AnalysisFailure, InitialChecklistResult
from agent.evidence import InitialDraft, notice_blocks, resolve_evidence
from agent.examples.cp8.scenario import make_inputs
from agent.notice_loader import load_initial_checklist_documents
from agent.trace_callbacks import validating
from agent.trace_demo import run
from agent.trace_langsmith import _fields
from agent.trace_schema import _reads_match, checked_event, summarize
from agent.tracing import Trace, bind_trace, read_record, write_json
from agent.validation import READ_POLICY, ValidationIssue, diagnostics
from agent.validation_capture import capture_draft, capture_inputs, capture_result, digest
from agent.validation_replay import replay


SECRET = "private-excerpt-https://invalid.example/example.pdf"
REQUEST = {"type": "INITIAL_CHECKLIST", "noticeVersionId": "v1"}


class DiagnosticTests(unittest.TestCase):
    def test_private_issue_in_both_events_keeps_failed_trace_complete(self):
        def reject(_):
            with validating("result"):
                raise ValidationIssue("DEADLINE_LINK_MISSING", SECRET, position=2, index=0,
                                      checks={"owner": SECRET, "evidence": None})

        ident = "ana_" + uuid4().hex
        events = []
        trace = Trace(ident, REQUEST["type"], events.append)
        trace.emit("request.accepted")
        trace.emit("job.claimed")
        with bind_trace(trace), self.assertLogs("agent.analysis_service") as logs:
            result = execute_job(ident, REQUEST, run_job=reject)
        self.assertIsInstance(result, AnalysisFailure)
        self.assertEqual(result.code, "ANALYSIS_FAILED")
        self.assertFalse(result.retryable)
        trace.emit("calculation.closed")
        trace.emit("job.finalized", jobStatus="FAILED", code=result.code, retryable=False)
        job = {"analysisId": ident, "type": REQUEST["type"], "status": "FAILED", "failure": result.model_dump()}
        for index, event in enumerate(events, 1):
            checked_event(event, job, index)
        summary = summarize(job, events)
        self.assertEqual(summary["traceStatus"], "COMPLETE")
        self.assertEqual(summary["citationTextStatus"], "UNVERIFIED")
        expected = {"reasonCode": "DEADLINE_LINK_MISSING", "position": 2, "index": 0}
        for name, other in (("validation.finished", {"stage": "result", "passed": False}),
                            ("analysis.failed", {"category": "notice_coverage"})):
            self.assertEqual([e["data"] for e in events if e["event"] == name], [{**other, **expected}])
        self.assertNotIn(SECRET, str((logs.output, events, result)))
        for event in ("validation.finished", "analysis.failed"):
            unsafe = {**expected, "checks": [SECRET], "url": SECRET, "title": SECRET, "blocks": ["B1.1"]}
            self.assertEqual(_fields(unsafe, event), expected)
        unsafe = ValidationIssue(SECRET, SECRET, position=-1, index=True)
        self.assertEqual(diagnostics(unsafe), {"reasonCode": "VALIDATION_FAILED"})

    def test_old_partial_positive_is_not_reclassified_as_a_new_run(self):
        events = [
            {"event": "tool.finished", "data": {"tool": "list_checklist_items"}},
            {"event": "tool.finished", "data": {"tool": "read_document", "document": "D01", "blocks": ["B1.1"]}},
        ]
        coverage = [{"document": "D01", "readBlocks": 1, "totalBlocks": 1},
                    {"document": "D02", "readBlocks": 0, "totalBlocks": 1}]
        loaded = {"documentCount": 2, "totalBlocks": 2}
        positive = {"items": [{"status": "SATISFIED"}]}
        self.assertTrue(_reads_match(events, coverage, positive, loaded))
        loaded["readPolicy"] = "unknown"
        self.assertFalse(_reads_match(events, coverage, positive, loaded))
        loaded["readPolicy"] = READ_POLICY
        self.assertFalse(_reads_match(events, coverage, positive, loaded))
        events.append({"event": "decision.adjusted", "data": {"proposed": "SATISFIED"}})
        self.assertFalse(_reads_match(events, coverage, {"items": [{"status": "NEEDS_CONFIRMATION"}]}, loaded))


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.private = self.root / ".local" / "validation-replay"
        self.run_id = str(uuid4())
        self.enterContext(patch.object(validation_capture, "ROOT", self.private))
        self.enterContext(patch.dict(os.environ, {
            "BIDPATCH_VALIDATION_CAPTURE": "1", "BIDPATCH_VALIDATION_RUN_ID": self.run_id,
            "BIDPATCH_NOTICE_MANIFEST": str(self.root / "notices.json"),
        }, clear=True))
        self.network = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))
        self.repair = self.enterContext(patch("agent.evidence.request_repair", side_effect=AssertionError("repair")))

    def tearDown(self):
        self.network.assert_not_called()
        self.repair.assert_not_called()

    def capture(self, *, invalid_due=False, fix=False, unread=False):
        source = make_inputs(self.root)
        write_json(self.root / "notices.json", source)
        ident = "ana_" + uuid4().hex

        def analyze(request):
            inputs = load_initial_checklist_documents(request, manifest_path=self.root / "notices.json")
            reader = DocumentReader.for_current(inputs.current, page_blocks=200)
            capture_inputs(inputs, reader)
            doc = inputs.current.documents[0]
            if not unread:
                reader.read_document("current", doc.document_id)
            quote = {"blockId": "B1.1", "excerpt": doc.blocks[0].text}
            with validating("draft"):
                raw = {"noticeVersionId": "v1", "submissionUnits": [], "checklistItems": [{
                    "position": 1, "previousItemId": None, "title": "기술제안서 제출", "criteria": None,
                    "submissionMethod": None, "requiredDocuments": [], "applicability": None,
                    "dueAt": "2031-05-01T12:00:00+09:00" if invalid_due else None,
                    "evidence": [{**quote, "excerpt": SECRET} if fix else quote],
                }]}
                capture_draft(raw, reader)
                draft = InitialDraft.model_validate(raw)
                initial_checklist._validate_input(draft, inputs, reader)
            with validating("result"):
                blocks = notice_blocks(reader, {"current": "v1"}, inputs.attachments)
                def correction(_model, _prompt):
                    return {"fixes": [{"target": "checklistItems[0].evidence[0]", "citation": quote}]}
                result = InitialChecklistResult.model_validate(resolve_evidence(
                    draft, blocks, "offline", repair=correction if fix else None,
                ))
                capture_result(result)
                initial_checklist._validate_result(result, inputs, reader)
            return result

        runner = Mock(side_effect=analyze)
        output = execute_job(ident, REQUEST, run_job=runner)
        runner.assert_called_once()
        return self.private / self.run_id / ident / "manifest.json", output

    def test_all_five_scripted_jobs_preserve_originals_and_replay_without_a_graph(self):
        demo = self.root / "demo"
        with redirect_stdout(StringIO()):
            run(demo)
        cases = json.loads((demo / "cases.json").read_bytes())["cases"]
        self.assertEqual(len(cases), 5)
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch("agent.trace_callbacks.invoke_analysis", side_effect=AssertionError("graph")))
        for row in cases:
            ident, label = row["analysisId"], row["caseId"]
            manifest = self.private / self.run_id / ident / "manifest.json"
            before = manifest.read_bytes()
            data = json.loads(before)["capture"]
            if label == "E":
                self.assertTrue(any(b["inlineGap"] and b["partial"] for b in data["blocks"].values()))
            if label == "B":
                self.assertEqual(data["checklist"]["owners"], {"P1.1": "A-1"})
            job = read_record(demo / "jobs.sqlite3", ident)
            for stage in ("draft", "result"):
                with self.subTest(label=label, stage=stage):
                    result = replay(manifest, self.root / f"{label}-{stage}", stage=stage)
                    self.assertEqual(result["status"], "PASS", result)
                    self.assertEqual(result["observed"]["responseSha256"], digest(job["result"]))
            if label in {"B", "E"}:
                if label == "B":
                    prior = json.loads((demo / "notices.json").read_bytes())["versions"][0]["checklist"]
                else:
                    prior = json.loads((demo / "reviews.json").read_bytes())["reviews"][0]["checklist"]
                path = self.root / f"{label}-pinned.json"
                write_json(path, prior)
                # Rebuild from the pinned files alone as for an export of a MySQL-backed job.
                offline = replay(manifest, self.root / f"{label}-local", checklist=path)
                self.assertEqual(offline["status"], "PASS", offline)
                prior["items"][0]["id"] = "unrelated"
                write_json(path, prior)
                altered = replay(manifest, self.root / f"{label}-altered", checklist=path)
                self.assertEqual(altered["reasonCode"], "CHECKLIST_MISMATCH")
            self.assertEqual(before, manifest.read_bytes())

    def test_unread_draft_can_only_be_replayed_from_the_draft_stage(self):
        with self.assertLogs("agent.analysis_service"):
            manifest, output = self.capture(unread=True)
        self.assertIsInstance(output, AnalysisFailure)
        attempt = replay(manifest, self.root / "draft", stage="draft")
        self.assertEqual(attempt["observed"], {"stage": "draft", "passed": False, "reasonCode": "READ_INCOMPLETE"})
        self.assertEqual(attempt["status"], "PASS")
        unavailable = replay(manifest, self.root / "final")
        self.assertEqual(unavailable["status"], "UNVERIFIED")
        self.assertEqual(unavailable["reasonCode"], "STAGE_UNAVAILABLE")

    def test_capture_precedes_rejection_and_two_replays_preserve_the_checked_failure(self):
        with self.assertLogs("agent.analysis_service"):
            manifest, output = self.capture(invalid_due=True)
        self.assertIsInstance(output, AnalysisFailure)
        self.assertEqual(manifest.stat().st_mode & 0o777, 0o600)
        for directory in (self.private, manifest.parent, manifest.parent.parent):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        data = json.loads(manifest.read_bytes())["capture"]
        self.assertEqual(data["pageBlocks"], 200)
        self.assertIn("final", data)
        self.assertNotIn("하자보수 기간", manifest.read_text())
        first = replay(manifest, self.root / "first")
        second = replay(manifest, self.root / "second")
        self.assertNotEqual(first["replayId"], second["replayId"])
        self.assertEqual(first["observed"], second["observed"])
        self.assertEqual(first["observed"]["reasonCode"], "DEADLINE_EVIDENCE_MISSING")
        self.assertFalse(first["observed"]["passed"])
        self.assertEqual(first["status"], "PASS")
        with self.assertRaises(FileExistsError):
            replay(manifest, self.root / "first")
        for path in (self.root / "first").iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_python_entry_point_rejects_even_a_swallowed_external_access_attempt(self):
        manifest, _ = self.capture()
        for event in ("socket.connect", "sqlite3.connect", "subprocess.Popen"):
            def attempt(*args, **kwargs):
                # Raise the interpreter event without opening a socket, process or database.
                with self.assertRaises(PermissionError):
                    sys.audit(event, None, None)

            with patch.object(initial_checklist, "_validate_result", side_effect=attempt):
                summary = replay(manifest, self.root / event)
            self.assertEqual(summary["status"], "FAIL")
            self.assertEqual(summary["reasonCode"], "EXTERNAL_ACCESS_BLOCKED")
            sys.audit(event, None, None)  # guard released for subsequent unrelated calls

    def test_only_stored_repair_can_correct_a_bad_draft(self):
        with self.assertLogs("agent.evidence"):
            manifest, _ = self.capture(fix=True)
            self.assertEqual(replay(manifest, self.root / "full", stage="draft")["status"], "PASS")
            data = json.loads(manifest.read_bytes())["capture"]
            del data["repair"]
            write_json(manifest, {"capture": data, "sha256": digest(data)})
            result = replay(manifest, self.root / "missing", stage="draft")
        self.assertEqual(result["status"], "UNVERIFIED")
        self.assertEqual(result["reasonCode"], "REPAIR_REQUIRED")
        self.assertEqual(replay(manifest, self.root / "final")["status"], "PASS")

    def test_external_citation_edits_and_changed_source_cannot_pass(self):
        manifest, output = self.capture()
        for key in ("excerpt", "location"):
            original = json.loads(json.dumps(output))
            original["checklistItems"][0]["evidence"][0][key] = SECRET
            write_json(self.root / "edited.json", original)
            result = replay(manifest, self.root / key, result=self.root / "edited.json")
            self.assertEqual(result["status"], "FAIL")
            self.assertEqual(result["observed"]["reasonCode"], "RESULT_MISMATCH")
            self.assertNotIn(SECRET, str(result))
        (self.root / "notice-1.docx").write_bytes((self.root / "notice-2.docx").read_bytes())
        result = replay(manifest, self.root / "bad-source")
        self.assertEqual(result["status"], "UNVERIFIED")
        self.assertEqual(result["reasonCode"], "DOCUMENT_HASH_MISMATCH")

    def test_corrupt_or_incomplete_capture_cannot_imply_normal_extraction(self):
        manifest, _ = self.capture()
        data = json.loads(manifest.read_bytes())["capture"]
        data["readPolicy"] = "unknown"
        write_json(manifest, {"capture": data, "sha256": digest(data)})
        self.assertEqual(replay(manifest, self.root / "unknown")["reasonCode"], "CAPTURE_VERSION_MISMATCH")
        data["readPolicy"] = READ_POLICY
        del data["blocks"]["B1.1"]["inlineGap"]
        write_json(manifest, {"capture": data, "sha256": digest(data)})
        self.assertEqual(replay(manifest, self.root / "missing")["reasonCode"], "BLOCK_MAP_MISMATCH")
        write_json(manifest, {"capture": data, "sha256": "invalid"})
        self.assertEqual(replay(manifest, self.root / "corrupt")["reasonCode"], "CAPTURE_HASH_MISMATCH")
        manifest.write_bytes(b"{")
        self.assertEqual(replay(manifest, self.root / "truncated")["status"], "UNVERIFIED")

    def test_default_off_and_failed_capture_do_not_repeat_analysis(self):
        with patch.dict(os.environ, {"BIDPATCH_VALIDATION_CAPTURE": "0"}):
            _, expected = self.capture()
            self.assertFalse(self.private.exists())
        with (patch("agent.validation_capture.write_json", side_effect=OSError(SECRET)) as write,
              self.assertLogs("agent.validation_capture") as logs):
            manifest, observed = self.capture()
        self.assertEqual(observed, expected)
        write.assert_called_once()
        self.assertNotIn(SECRET, str(logs.output))
        self.assertFalse(manifest.exists())

    def test_expiry_only_removes_old_qa_manifests(self):
        expired, _ = self.capture()
        other = expired.parent / "keep.txt"
        other.write_text("keep")
        old = time.time() - 8 * 86400
        os.utime(expired, (old, old))
        os.utime(other, (old, old))
        current, _ = self.capture()
        self.assertTrue(current.exists())
        self.assertTrue(other.exists())
        self.assertFalse(expired.exists())
