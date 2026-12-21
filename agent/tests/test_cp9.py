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

    def spring_fixture(self, version, *, mode="spring-fixture", root=None):
        root = root or self.root / str(uuid.uuid4())
        root.mkdir(parents=True)
        (root / "index.md").write_text("report")
        (root / "COMPLETE").write_text(root.name)
        events = []

        def add(scenario, variant, labels=(), **values):
            expected = values or {"ok": True}
            events.append({"schemaVersion": version, "runId": root.name, "mode": mode,
                           "eventId": f"e{len(events) + 1:03}", "scenarioId": scenario, "variant": variant,
                           "agentCases": list(labels) if mode == "full-real" else [],
                           "result": "PASS", "reason": "fixture", "expected": expected, "observed": expected.copy()})

        add("S01", "V1", ["C01"])
        add("S01", "MANUAL", ["C02"])
        add("S01", "AUTO", ["C03", "C04"])
        add("S02", "REPEAT")
        add("S03", "DOWNLOAD")
        add("F01", "OUTAGE")
        add("S01", "REPLACEMENT", ["C05"])
        if mode == "spring-fixture":
            add("S06", "SATISFIED")
            add("S06", "NEEDS_CONFIRMATION")
            for variant in (*"ABCDE", "REPLACED"):
                add("S07", variant)
            if version == 1:
                for variant in ("APPROVE", "REJECT", "CANCEL", "CONFLICT"):
                    add("S08", variant)
            else:
                add("S08", "AUTO_SENT", approvalRequests=0, m2=1, senderCalls=1, status="SENT")
                add("S08", "OPT_OUT", senderCalls=0, reason="NOTIFICATIONS_DISABLED")
                add("S08", "STALE_REVIEW", senderCalls=0, reason="REVIEW_NO_LONGER_APPLICABLE")
                add("S08", "DEDUPLICATED", notifications=1, m2=1, senderCalls=1)
        summary = {"runId": root.name, "mode": mode, "PASS": len(events), "events": len(events),
                   "FAIL": 0, "INCOMPLETE": 0}
        if version == 2:
            summary["schemaVersion"] = version
        self.write_report(root, summary, events)
        return root, summary, events

    def write_report(self, root, summary, events):
        cp9.write_json(root / "summary.json", summary)
        (root / "decisions.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))

    def test_indexes_show_original_spring_version_without_rewriting_evidence(self):
        for version in (1, 2):
            with self.subTest(version=version):
                root, summary, events = self.spring_fixture(version)
                path = cp9.index(root)
                data = cp9.read(path.with_suffix(".json"))
                self.assertEqual(data["springSchemaVersion"], version)
                self.assertIn(f"Spring 기록 v{version}", path.read_text())
                self.assertEqual(len(data["events"]), 19)
                self.assertEqual(cp9.validate_events(root), (summary, events))
                with self.assertRaises(FileExistsError):
                    cp9.index(root)

    def test_summary_and_every_event_must_agree_on_a_supported_integer_version(self):
        for version in (1, 2):
            root, summary, events = self.spring_fixture(version)
            for target in (summary, events[-1]):
                for value in (None, True, False, str(version), float(version), 3, 3 - version):
                    with self.subTest(version=version, target=target.get("eventId"), value=value), \
                            patch.dict(target, schemaVersion=value):
                        self.write_report(root, summary, events)
                        with self.assertRaises(ValueError):
                            cp9.validate_events(root)
            wrong_summary = summary.copy()
            if version == 1:
                wrong_summary["schemaVersion"] = 1
            else:
                del wrong_summary["schemaVersion"]
            self.write_report(root, wrong_summary, events)
            with self.assertRaises(ValueError):
                cp9.validate_events(root)
            del events[0]["schemaVersion"]
            self.write_report(root, summary, events)
            with self.assertRaises(ValueError):
                cp9.validate_events(root)

    def test_incomplete_mixed_or_unrelated_results_cannot_be_joined(self):
        for version in (1, 2):
            root, summary, events = self.spring_fixture(version)
            (root / "COMPLETE").write_text("incomplete")
            with self.assertRaises(ValueError):
                cp9.validate_events(root)
            (root / "COMPLETE").write_text(root.name)
            for change in ({"PASS": 18}, {"events": 19.0}, {"FAIL": 1}, {"INCOMPLETE": 1}):
                self.write_report(root, {**summary, **change}, events)
                with self.assertRaises(ValueError):
                    cp9.validate_events(root)
            for change in ({"runId": str(uuid.uuid4())}, {"agentCases": ["C01"]}, {"observed": {"ok": False}},
                           {"result": "INCOMPLETE"}, {"mode": "full-real"}, {"eventId": events[1]["eventId"]}):
                with self.subTest(version=version, change=change), patch.dict(events[0], change):
                    self.write_report(root, summary, events)
                    with self.assertRaises(ValueError):
                        cp9.validate_events(root)
            for variant in (events[-2]["variant"], "AUTO_SENT" if version == 1 else "APPROVE"):
                with patch.dict(events[-1], variant=variant):
                    self.write_report(root, summary, events)
                    with self.assertRaises(ValueError):
                        cp9.validate_events(root)
            self.write_report(root, dict(summary, PASS=18, events=18), events[:-1])
            with self.assertRaisesRegex(ValueError, "필수 사건"):
                cp9.validate_events(root)

    def test_v2_mail_contract_cannot_be_weakened_by_changing_expectations(self):
        root, summary, events = self.spring_fixture(2)
        for event in events[-4:]:
            expected = event["expected"]
            for field, value in expected.items():
                wrong = [1 - value, bool(value), float(value), 0.5] if type(value) is int else ["wrong"]
                missing = {key: val for key, val in expected.items() if key != field}
                for changed in [missing, *({**expected, field: v} for v in wrong)]:
                    with self.subTest(case=event["variant"], field=field, changed=changed), \
                            patch.dict(event, expected=changed, observed=changed):
                        self.write_report(root, summary, events)
                        with self.assertRaises(ValueError):
                            cp9.validate_events(root)
        for wrong in (True, 1.0, 0.5):
            with patch.dict(events[-1]["observed"], senderCalls=wrong):
                self.write_report(root, summary, events)
                with self.assertRaises(ValueError):
                    cp9.validate_events(root)

    def test_index_failure_leaves_room_for_retry(self):
        root, _, _ = self.spring_fixture(2)
        with patch.object(cp9, "write_private", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                cp9.index(root)
        self.assertFalse((root / "execution-records").exists())
        self.assertTrue(cp9.index(root).is_file())
        with self.assertRaises(FileExistsError):
            cp9.index(root)

    def real_fixture(self, version=2):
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
        self.spring_fixture(version, mode="full-real", root=root)
        return root, private, cases, db

    def test_full_real_keeps_seven_events_and_the_same_agent_links(self):
        for version in (1, 2):
            root, summary, events = self.spring_fixture(version, mode="full-real")
            self.assertEqual(len(cp9.validate_events(root)[1]), 7)
            for change in ({"agentCases": ["C04", "C03"]}, {"schemaVersion": 3 - version}):
                with patch.dict(events[2], change):
                    self.write_report(root, summary, events)
                    with self.assertRaises(ValueError):
                        cp9.validate_events(root)

    def test_real_index_links_unique_spring_attempts_and_uses_run_time_commit(self):
        def synthetic_trace(db, analysis_id, *, job):
            summary = summarize(job, [])
            summary.update(traceStatus="COMPLETE", executionMode="real", sourceMode="mysql",
                           tools={"calls": 1}, models={"calls": 1})
            return summary, []

        for version in (1, 2):
            root, _, cases, _ = self.real_fixture(version)
            with patch("agent.trace_export.inspect_record", side_effect=synthetic_trace):
                records = cp9.index(root).parent
            self.assertEqual(cp9.read(records / "index.json")["springSchemaVersion"], version)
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
