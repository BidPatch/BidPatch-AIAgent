import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from agent import trace_demo
from agent.job_store import JobStore


class TraceDemoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "demo"
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "", "BIDPATCH_INPUT_SOURCE": "mysql"}))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network not allowed")))

    def read(self, name):
        return json.loads((self.root / name).read_text(encoding="utf-8"))

    def test_scripted_graph_and_resume_preserve_results_across_all_five_cases(self):
        trace_demo.run(self.root, first_only=True)
        first, = self.read("cases.json")["cases"]
        self.assertEqual(first["caseId"], "A")
        cases_path = self.root / "cases.json"
        cases_path.write_text(json.dumps({"cases": [{**first, "executionMode": "real"}]}), encoding="utf-8")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "fake"}), patch("agent.trace_demo.create_app") as start:
            with self.assertRaisesRegex(ValueError, "모드"):
                trace_demo.run(self.root, live=True, resume=True)
            start.assert_not_called()
        cases_path.write_text(json.dumps({"cases": [first]}), encoding="utf-8")
        trace_demo.run(self.root, resume=True)
        cases = self.read("cases.json")["cases"]
        self.assertEqual(cases[0], first)
        self.assertEqual([c["caseId"] for c in cases], list("ABCDE"))
        self.assertEqual({c["executionMode"] for c in cases}, {"scripted"})
        self.assertEqual(len({c["analysisId"] for c in cases}), 5)
        summaries = [self.read(f"traces/{c['analysisId']}/summary.json") for c in cases]
        for summary in summaries:
            self.assertEqual(summary["traceStatus"], "COMPLETE")
            self.assertEqual(summary["executionMode"], "scripted")
            self.assertEqual(summary["sourceMode"], "manifest")
        self.assertEqual([s["models"]["calls"] for s in summaries], [3, 5, 4, 4, 4])
        self.assertEqual([s["tools"]["calls"] for s in summaries], [2, 4, 3, 3, 3])
        self.assertEqual(summaries[-1]["decisionAdjustments"], 1)
        duplicate = json.loads((self.root / "traces/requests.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(duplicate["event"], "request.reused")
        self.assertEqual(duplicate["analysisId"], cases[2]["analysisId"])
        db = self.root / "jobs.sqlite3"
        with closing(sqlite3.connect(db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM analysis_jobs").fetchone(), (5,))
        store = JobStore(db)
        a, b, c, d, e = [store.get(case["analysisId"])["result"] for case in cases]
        self.assertEqual(a["submissionUnits"][0]["unitCode"], "PROPOSAL")
        self.assertEqual(b["changes"][0]["kind"], "UPDATED")
        self.assertEqual(b["changes"][0]["previousItemIds"], ["A-1"])
        pinned_a = self.read("notices.json")["versions"][0]["checklist"]["items"]
        self.assertEqual(pinned_a, [{"id": "A-1", **a["checklistItems"][0]}])
        for review in self.read("reviews.json")["reviews"]:
            self.assertEqual(review["checklist"]["items"], [{"id": "B-1", **b["checklistItems"][0]}])
        for review, status in zip([c, d, e], ["NEEDS_UPDATE", "SATISFIED", "NEEDS_CONFIRMATION"], strict=True):
            item, = review["items"]
            self.assertEqual(item["status"], status)
            self.assertEqual(item["noticeEvidence"], b["checklistItems"][0]["evidence"])
            self.assertIn("무상으로", item["noticeEvidence"][0]["excerpt"])
        self.assertIn("판독", e["items"][0]["reason"])
        self.assertTrue(self.read("observations.json")["C-duplicate"]["sameAnalysisId"])
        self.assertEqual(os.environ["BIDPATCH_INPUT_SOURCE"], "mysql")
        with self.assertRaises(FileExistsError):
            trace_demo.run(self.root)
        with self.assertRaisesRegex(ValueError, "A만"):
            trace_demo.run(self.root, resume=True)

    def test_live_requires_key_and_cannot_relabel_offline_evidence(self):
        with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY"):
            trace_demo.run(self.root, live=True)
        self.assertFalse(self.root.exists())
        self.root.mkdir()
        (self.root / "cases.json").write_text('{"cases":[{"caseId":"A","executionMode":"scripted"}]}')
        with patch.dict(os.environ, {"OPENAI_API_KEY": "fake"}), patch("agent.trace_demo.create_app") as start:
            with self.assertRaisesRegex(ValueError, "같은 실행 방식"):
                trace_demo.run(self.root, live=True, resume=True)
            start.assert_not_called()

    def test_default_accepts_no_existing_service_database(self):
        self.root.mkdir()
        target = self.root / "jobs.sqlite3"
        target.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            trace_demo.run(self.root)
        self.assertEqual(target.read_bytes(), b"existing")
