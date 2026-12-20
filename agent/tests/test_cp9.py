import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from agent import cp9
from agent.document_parser import parse_document
from agent.examples.cp9.fixtures import pdf, text
from agent.job_store import JobStore
from agent.trace_schema import summarize


class Cp9Tests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_korean_text_in_actual_pdf(self):
        for label in ("000", "001", "C", "D"):
            data = pdf(label)
            self.assertTrue(data.startswith(b"%PDF-"))
            blocks = parse_document(data, f"{label}.pdf", require_pdf_text_on_content_pages=True)
            self.assertEqual(len(blocks), 1)
            self.assertFalse(blocks[0].has_unreadable_content)
            self.assertEqual(blocks[0].text.split(), " ".join(text(label)).split())
        for before, after in (("000", "001"), ("C", "D")):
            self.assertEqual(text(before)[1], text(after)[1].replace("무상으로 ", ""))
            self.assertEqual(text(after)[1].count("무상으로 "), 1)

    def test_live_fails_closed_before_creating_db(self):
        folder = self.root / "agent"
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                cp9.serve(8200, folder)
        self.assertFalse(folder.exists())

    def test_offline_replay_validates_observations_and_links(self):
        folder = self.root / "qa"
        with patch("socket.socket.connect", side_effect=AssertionError("network")):
            dest = cp9.replay(folder).parent
        data = cp9.read(dest / "index.json")
        self.assertEqual(data["S04"]["differentBodyStatus"], 409)
        self.assertEqual(data["S04"]["totalAnalyses"], 5)
        self.assertEqual(data["S05"]["decisions"]["NEEDS_CONFIRMATION"], 1)
        self.assertFalse(data["remoteVerified"])
        self.assertTrue(all((dest / row["path"]).is_file() for row in data["cases"]))
        self.assertFalse(list(dest.rglob("*.sqlite3")))
        with self.assertRaises(FileExistsError):
            cp9.replay(folder)

    def test_incomplete_mixed_or_unrelated_results_cannot_be_joined(self):
        run_id = str(uuid.uuid4())
        folder = self.root / run_id
        folder.mkdir()
        (folder / "index.md").write_text("report")
        summary = {"runId": run_id, "mode": "spring-fixture", "PASS": 1, "events": 1}
        event = {"runId": run_id, "mode": "spring-fixture", "scenarioId": "S02", "variant": "REPEAT",
                 "eventId": "e01", "result": "PASS", "reason": "NO_CHANGE", "agentCases": [],
                 "expected": {"analysis": 0}, "observed": {"analysis": 0}}
        cp9.write_json(folder / "summary.json", summary)
        def replace(**updates):
            (folder / "decisions.jsonl").write_text(json.dumps({**event, **updates}) + "\n")
        replace()
        (folder / "COMPLETE").write_text("incomplete")
        with self.assertRaises(ValueError):
            cp9.validate_events(folder)
        (folder / "COMPLETE").write_text(run_id)
        for change in ({"runId": "another"}, {"agentCases": ["C01"]}, {"observed": {"analysis": 1}},
                       {"result": "INCOMPLETE"}, {"mode": "full-real"}):
            replace(**change)
            with self.assertRaises(ValueError):
                cp9.validate_events(folder)
        replace()
        with self.assertRaisesRegex(ValueError, "필수 사건"):
            cp9.validate_events(folder)
        with (folder / "decisions.jsonl").open("a") as log:
            log.write(json.dumps(event) + "\n")
        with self.assertRaises(ValueError):
            cp9.validate_events(folder)


    def test_index_failure_leaves_room_for_retry(self):
        events = [{"eventId": "e01", "scenarioId": "S01", "variant": "AUTO", "agentCases": []}]
        with patch.object(cp9, "validate_events", return_value=({"mode": "spring-fixture"}, events)):
            with patch.object(cp9, "write_private", side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):
                    cp9.index(self.root)
            self.assertFalse((self.root / "execution-records").exists())
            self.assertTrue(cp9.index(self.root).is_file())
            with self.assertRaises(FileExistsError):
                cp9.index(self.root)

    def real_fixture(self):
        run_id = str(uuid.uuid4())
        root = self.root / "reports/cp9" / run_id
        private = self.root / "cp9-private" / run_id
        (private / "agent").mkdir(parents=True)
        db = JobStore(private / "agent/jobs.sqlite3")
        db.initialize()
        cases = []
        for i, request in enumerate((
            {"type": "INITIAL_CHECKLIST", "noticeVersionId": "101"},
            {"type": "DOCUMENT_REVIEW", "reviewId": "201"},
            {"type": "REVISION", "fromVersionId": "101", "toVersionId": "102"},
            {"type": "DOCUMENT_REVIEW", "reviewId": "202"},
            {"type": "DOCUMENT_REVIEW", "reviewId": "203"},
        ), 1):
            key = f"analysis:{request['type'].lower()}:{list(request.values())[-1]}:1"
            analysis_id, _ = db.enqueue(key, request)
            db.claim(analysis_id)
            case = {"caseId": f"C{i:02d}", "springAttemptId": str(90 + i), "executionMode": "real",
                    "analysisId": analysis_id, "idempotencyKey": key, **request}
            result = {k: v for k, v in request.items() if k != "type"}
            if i == 1:
                result["checklistItems"] = [{"evidence": [{"noticeVersionId": "101", "excerpt": "original"}]}]
            if i == 3:
                result.update(changes=[dict(kind="UPDATED", category="REQUIREMENT",
                                            previousItemIds=["51"], newItemPositions=[1])],
                              checklistItems=[{"position": 1, "previousItemId": "51",
                                               "evidence": [{"noticeVersionId": "102", "excerpt": "updated"}]}])
            if "reviewId" in request:
                case.update(triggerSource="AUTO_REVISION" if i == 4 else "MANUAL",
                            noticeVersionId="101" if i == 2 else "102", documentId="302" if i == 5 else "301")
                result["items"] = [{"status": "NEEDS_UPDATE" if i == 4 else "SATISFIED",
                                    "checklistItemId": "51" if i == 2 else "52",
                                    "documentEvidence": [{"documentId": case["documentId"]}],
                                    "noticeEvidence": [{"noticeVersionId": case["noticeVersionId"],
                                                        "excerpt": "original" if i == 2 else "updated"}]},
                                   {"status": "NEEDS_UPDATE" if i == 4 else "SATISFIED",
                                    "checklistItemId": "other",
                                    "documentEvidence": [{"documentId": case["documentId"]}],
                                    "noticeEvidence": [{"noticeVersionId": "101"}]}]
            db.succeed(analysis_id, result)
            cases.append(case)
        cp9.write_json(private / "agent/source.json", {"runId": run_id, "commit": "a" * 40})
        cp9.write_json(private / "cases.json", {"runId": run_id, "cases": cases})
        root.mkdir(parents=True)
        events = []
        for scenario, variant, labels in (("S01", "V1", ["C01"]), ("S01", "MANUAL", ["C02"]),
                                          ("S01", "AUTO", ["C03", "C04"]), ("S02", "REPEAT", []),
                                          ("S03", "DOWNLOAD", []), ("F01", "OUTAGE", []),
                                          ("S01", "REPLACEMENT", ["C05"])):
            events.append({"eventId": variant, "scenarioId": scenario, "variant": variant, "agentCases": labels,
                           "runId": run_id, "mode": "full-real", "result": "PASS", "reason": "fixture",
                           "expected": {"ok": True}, "observed": {"ok": True}})
        cp9.write_json(root / "summary.json", {"runId": run_id, "mode": "full-real", "PASS": 7, "events": 7})
        (root / "decisions.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))
        (root / "index.md").write_text("report")
        (root / "COMPLETE").write_text(run_id)
        return root, private, cases, db

    def test_real_index_links_unique_spring_attempts_and_uses_run_time_commit(self):
        root, _, cases, _ = self.real_fixture()

        def synthetic_trace(db, analysis_id, *, job):
            summary = summarize(job, [])
            summary.update(traceStatus="COMPLETE", executionMode="real", sourceMode="mysql",
                           tools={"calls": 1}, models={"calls": 1})
            return summary, []

        with patch("agent.trace_export.inspect_record", side_effect=synthetic_trace):
            records = cp9.index(root).parent
        self.assertEqual(cp9.read(records / "agent/case-C05/summary.json")["sourceCommit"], "a" * 40)
        published = "".join(path.read_text() for path in records.rglob("*") if path.is_file())
        for key in ("springAttemptId", "idempotencyKey", "triggerSource", "reviewId", "documentId"):
            self.assertNotIn(key, published)
        for case in cases:
            self.assertNotIn(case["analysisId"], published)
            self.assertNotIn(case["idempotencyKey"], published)

    @patch.object(cp9, "bundle", side_effect=AssertionError("invalid mapping reached export"))
    def test_real_index_rejects_swapped_cases_and_unrelated_inputs(self, _export):
        root, private, cases, _ = self.real_fixture()
        for i, field, wrong in (
            (4, "springAttemptId", None), (4, "springAttemptId", "91"), (4, "springAttemptId", "093"),
            (1, "type", "REVISION"), (3, "executionMode", "scripted"), (0, "idempotencyKey", "other"),
            (1, "analysisId", cases[3]["analysisId"]), (2, "fromVersionId", "102"),
            (3, "reviewId", "204"), (3, "triggerSource", "MANUAL"), (3, "noticeVersionId", "101"),
            (3, "documentId", "302"), (4, "documentId", "301"), (4, "documentId", "303"),
        ):
            with self.subTest(field=field, wrong=wrong), self.assertRaises(ValueError):
                changed = [dict(c) for c in cases]
                changed[i][field] = wrong
                cp9.write_json(private / "cases.json", {"runId": root.name, "cases": changed})
                cp9.index(root)
        changed = [dict(c) for c in cases]
        changed[1]["analysisId"], changed[4]["analysisId"] = cases[4]["analysisId"], cases[1]["analysisId"]
        cp9.write_json(private / "cases.json", {"runId": root.name, "cases": changed})
        with self.assertRaisesRegex(ValueError, "분석 연결"):
            cp9.index(root)
        cp9.write_json(private / "cases.json", {"runId": str(uuid.uuid4()), "cases": cases})
        with self.assertRaisesRegex(ValueError, "연결할 실행"):
            cp9.index(root)
        cp9.write_json(private / "cases.json", {"runId": root.name, "cases": cases})
        cp9.write_json(private / "agent/source.json", {"runId": str(uuid.uuid4()), "commit": None})
        with self.assertRaisesRegex(ValueError, "연결할 실행"):
            cp9.index(root)
        self.assertFalse((root / "execution-records").exists())

    def test_job_links_do_not_depend_on_sqlite_row_order(self):
        _, private, cases, _ = self.real_fixture()
        path = private / "agent/jobs.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE analysis_jobs SET rowid = -rowid")
        cp9.verify_jobs(path, cases)

    def test_real_index_rejects_changed_or_extra_jobs_before_export(self):
        root, _, cases, db = self.real_fixture()
        review = db.get(cases[3]["analysisId"])["result"]
        review["items"][0]["status"] = "SATISFIED"
        with closing(sqlite3.connect(db.path)) as conn, patch.object(cp9, "bundle") as export:
            for column, replacement in (
                ("status", "FAILED"), ("analysis_type", "REVISION"),
                ("request_json", json.dumps({"type": "DOCUMENT_REVIEW", "reviewId": "203"})),
                ("result_json", json.dumps({"reviewId": "202", "items": []})),
                ("result_json", json.dumps(review)),  # NEEDS_UPDATE only cites the prior version.
                ("result_json", json.dumps(db.get(cases[4]["analysisId"])["result"])),
            ):
                with self.subTest(column=column):
                    original = conn.execute(f"SELECT {column} FROM analysis_jobs WHERE id=?",
                                            (cases[3]["analysisId"],)).fetchone()[0]
                    conn.execute(f"UPDATE analysis_jobs SET {column}=? WHERE id=?", (replacement, cases[3]["analysisId"]))
                    conn.commit()
                    with self.assertRaises(ValueError):
                        cp9.index(root)
                    export.assert_not_called()
                    conn.execute(f"UPDATE analysis_jobs SET {column}=? WHERE id=?", (original, cases[3]["analysisId"]))
                    conn.commit()
            db.enqueue("extra", {"type": "DOCUMENT_REVIEW", "reviewId": "204"})
            with self.assertRaisesRegex(ValueError, "분석 건수"):
                cp9.index(root)
            export.assert_not_called()

    def test_replacement_must_resolve_the_original_target(self):
        case = dict(caseId="C05", triggerSource="MANUAL", documentId="D", noticeVersionId="2")
        items = [dict(checklistItemId=key, status=status, documentEvidence=[{"documentId": "D"}],
                      noticeEvidence=[{"noticeVersionId": "2"}])
                 for key, status in [("target", "NEEDS_UPDATE"), ("other", "SATISFIED")]]
        for subset in (items, items[:1]):
            with self.assertRaises(ValueError):
                cp9.verify_review(case, subset, "1")
            with self.assertRaises(ValueError):
                cp9.verify_review(case, subset, "1", target_item_id="target")
        items[0]["status"] = "SATISFIED"
        cp9.verify_review(case, items, "1", target_item_id="target")

    def test_same_status_but_swapped_id_or_source_breaks_transition(self):
        _, _, cases, db = self.real_fixture()
        results = {case["caseId"]: db.get(case["analysisId"])["result"] for case in cases}
        cp9._verify_transition(cases, results, "101")
        current = results["C05"]["items"][0]
        for change in ({"checklistItemId": "another"},
                       {"noticeEvidence": [{"noticeVersionId": "102", "excerpt": "rewritten"}]}):
            with self.subTest(change=change), patch.dict(current, change), self.assertRaises(ValueError):
                cp9._verify_transition(cases, results, "101")
