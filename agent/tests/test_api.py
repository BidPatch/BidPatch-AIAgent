import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from agent.api import ANALYSES_PATH, AnalysisJobError, create_app
from agent.contracts import DocumentReviewResult, InitialChecklistResult, RevisionResult
from agent.evidence import RevisionDraft
from agent.job_store import JobStore


REVISION = {"type": "REVISION", "fromVersionId": "nv_01", "toVersionId": "nv_02"}
AUTH = {"Authorization": "Bearer test-service-token"}


def headers(key):
    return {**AUTH, "Idempotency-Key": key}


def wait_for_status(client, location, expected):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get(location, headers=AUTH)
        response.raise_for_status()
        job = response.json()
        if job["status"] in {expected, "FAILED", "SUCCEEDED"}:
            if job["status"] != expected:
                raise AssertionError(f"Expected {expected}, got {job}")
            return job
        time.sleep(0.01)
    raise AssertionError(f"Analysis did not reach {expected}")


def sample_revision():
    return RevisionResult(
        fromVersionId="nv_01",
        toVersionId="nv_02",
        changes=[],
        checklistItems=[],
        submissionUnits=[],
    )


class AnalysisApiTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.path = Path(temp_dir.name) / "jobs.sqlite3"

    def create_app(self, **options):
        return create_app(job_db=self.path, service_token="test-service-token", **options)

    def test_background_execution_and_idempotency(self):
        entered = Event()
        release = Event()
        executions = []

        def run_job(request):
            executions.append(request)
            entered.set()
            if not release.wait(5):
                raise TimeoutError("Test did not release the worker")
            return sample_revision()

        request_headers = headers("analysis:revision:nv_02:1")
        with TestClient(self.create_app(run_job=run_job)) as client:
            try:
                submitted = client.post(ANALYSES_PATH, json=REVISION, headers=request_headers)
                self.assertEqual(submitted.status_code, 202)
                accepted = submitted.json()
                location = submitted.headers["Location"]
                self.assertEqual(location, f"{ANALYSES_PATH}/{accepted['analysisId']}")
                self.assertEqual(accepted["status"], "QUEUED")
                self.assertTrue(entered.wait(2))

                running = client.get(location, headers=AUTH).json()
                self.assertEqual(running["status"], "RUNNING")
                self.assertIsNone(running["result"])
                self.assertIsNone(running["failure"])

                replay = client.post(ANALYSES_PATH, json=dict(reversed(REVISION.items())), headers=request_headers)
                self.assertEqual(replay.status_code, 202)
                self.assertEqual(replay.json(), accepted)
                conflict = client.post(ANALYSES_PATH, json={**REVISION, "fromVersionId": "nv_00"}, headers=request_headers)
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(conflict.json()["code"], "IDEMPOTENCY_CONFLICT")
            finally:
                release.set()

            result = wait_for_status(client, location, "SUCCEEDED")
            self.assertEqual(result["result"], sample_revision().model_dump(mode="json"))

        with TestClient(self.create_app(run_job=run_job)) as restarted:
            self.assertEqual(restarted.get(location, headers=AUTH).json(), result)
            self.assertEqual(restarted.post(ANALYSES_PATH, json=REVISION, headers=request_headers).json(), accepted)
        self.assertEqual(len(executions), 1)

    def test_auth_and_request_shapes(self):
        with TestClient(self.create_app()) as client:
            self.assertEqual(client.post(ANALYSES_PATH, json=REVISION).status_code, 401)
            self.assertEqual(client.post(ANALYSES_PATH, json=REVISION, headers=AUTH).status_code, 422)
            self.assertEqual(client.get(f"{ANALYSES_PATH}/unknown").status_code, 401)
            self.assertEqual(client.get(f"{ANALYSES_PATH}/unknown", headers=AUTH).status_code, 404)
            invalid = {**REVISION, "previous": {"documents": []}}
            self.assertEqual(client.post(ANALYSES_PATH, json=invalid, headers=headers("bad")).status_code, 422)

    def test_legacy_endpoint_is_absent_without_explicit_opt_in(self):
        for value in (None, "false", "typo"):
            with self.subTest(value=value), patch.dict(os.environ):
                if value is None:
                    os.environ.pop("BIDPATCH_ENABLE_LEGACY_ANALYZE", None)
                else:
                    os.environ["BIDPATCH_ENABLE_LEGACY_ANALYZE"] = value
                app = self.create_app()
                self.assertNotIn("/analyze", app.openapi()["paths"])
                with TestClient(app, client=("127.0.0.1", 12345)) as client:
                    self.assertEqual(client.post("/analyze", json={}).status_code, 404)

    def test_opt_in_legacy_endpoint_only_accepts_direct_loopback_requests(self):
        fixture = Path(__file__).parents[1] / "examples" / "notice-change.json"
        payload = json.loads(fixture.read_text(encoding="utf-8"))
        output = {"summary": "offline", "changes": [], "pending_checks": []}
        with (
            patch.dict(os.environ, {"BIDPATCH_ENABLE_LEGACY_ANALYZE": "true", "OPENAI_API_KEY": "offline"}),
            patch("agent.api.analyze", return_value=output) as analyze,
        ):
            for host in ("127.0.0.1", "::1"):
                with self.subTest(host=host), TestClient(self.create_app(), client=(host, 12345)) as client:
                    response = client.post("/analyze", json=payload)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), output)
                    self.assertEqual(client.post(ANALYSES_PATH, json=REVISION).status_code, 401)
                    self.assertEqual(client.get(f"{ANALYSES_PATH}/unknown").status_code, 401)
            for host, forwarded in (
                ("192.0.2.1", {}),
                ("testclient", {}),
                ("192.0.2.1", {"X-Forwarded-For": "127.0.0.1"}),
                ("127.0.0.1", {"X-Forwarded-For": "127.0.0.1"}),
                ("::1", {"Forwarded": "for=192.0.2.1"}),
                ("127.0.0.1", {"X-Real-IP": "192.0.2.1"}),
            ):
                with self.subTest(host=host, headers=forwarded), TestClient(
                    self.create_app(), client=(host, 12345)
                ) as client:
                    denied = client.post("/analyze", json=payload, headers=forwarded)
                    self.assertEqual(denied.status_code, 403)
            self.assertEqual(analyze.call_count, 2)

    def test_other_work_types_have_distinct_result_contracts(self):
        expected = {
            "INITIAL_CHECKLIST": InitialChecklistResult(noticeVersionId="nv_01", checklistItems=[], submissionUnits=[]),
            "DOCUMENT_REVIEW": DocumentReviewResult(reviewId="rev_02", items=[]),
        }
        with TestClient(self.create_app(run_job=lambda request: expected[request.type])) as client:
            for request in (
                {"type": "INITIAL_CHECKLIST", "noticeVersionId": "nv_01"},
                {"type": "DOCUMENT_REVIEW", "reviewId": "rev_02"},
            ):
                work_type = request["type"]
                accepted = client.post(ANALYSES_PATH, json=request, headers=headers(work_type))
                self.assertEqual(accepted.status_code, 202)
                result = wait_for_status(client, accepted.headers["Location"], "SUCCEEDED")
                self.assertEqual(result["type"], work_type)
                self.assertEqual(result["result"], expected[work_type].model_dump(mode="json"))

    def test_queued_jobs_start_when_service_reopens(self):
        store = JobStore(self.path)
        store.initialize()
        analysis_id, _ = store.enqueue("analysis:revision:nv_02:1", REVISION)
        with TestClient(self.create_app(run_job=lambda _: sample_revision())) as client:
            wait_for_status(client, f"{ANALYSES_PATH}/{analysis_id}", "SUCCEEDED")

    def test_interrupted_worker_requires_new_attempt_after_restart(self):
        store = JobStore(self.path)
        store.initialize()
        first_key = "analysis:revision:nv_02:1"
        interrupted_id, _ = store.enqueue(first_key, REVISION)
        interrupted_url = f"{ANALYSES_PATH}/{interrupted_id}"
        child = textwrap.dedent("""\
            import sys
            from threading import Event

            from fastapi.testclient import TestClient

            from agent.api import create_app

            stop = Event()
            app = create_app(job_db=sys.argv[1], run_job=lambda _: stop.wait())
            with TestClient(app):
                stop.wait()
            """)

        with subprocess.Popen(
            [sys.executable, "-c", child, str(self.path)],
            cwd=Path(__file__).resolve().parents[2],
        ) as process:
            try:
                deadline = time.monotonic() + 10
                while store.get(interrupted_id)["status"] != "RUNNING":
                    self.assertIsNone(process.poll(), "Worker exited before claiming its job.")
                    self.assertLess(time.monotonic(), deadline, "Worker did not claim its job.")
                    time.sleep(0.01)

                with self.assertRaisesRegex(RuntimeError, "already owns the database"):
                    with TestClient(self.create_app()):
                        self.fail("A second worker started on the same database.")
                self.assertEqual(store.get(interrupted_id)["status"], "RUNNING")
            finally:
                process.kill()
                process.wait(timeout=5)

        executions = []

        def run_job(request):
            executions.append(request)
            return sample_revision()

        with TestClient(self.create_app(run_job=run_job)) as client:
            failed = wait_for_status(client, interrupted_url, "FAILED")
            self.assertIsNone(failed["result"])
            self.assertEqual(failed["failure"]["code"], "ANALYSIS_INTERRUPTED")
            self.assertTrue(failed["failure"]["retryable"])

            repeated = client.post(ANALYSES_PATH, json=REVISION, headers=headers(first_key))
            self.assertEqual(repeated.headers["Location"], interrupted_url)
            self.assertEqual(client.get(interrupted_url, headers=AUTH).json(), failed)

            retry = client.post(ANALYSES_PATH, json=REVISION, headers=headers("analysis:revision:nv_02:2"))
            self.assertEqual(retry.status_code, 202)
            retry_url = retry.headers["Location"]
            self.assertNotEqual(retry_url, interrupted_url)
            wait_for_status(client, retry_url, "SUCCEEDED")

        with TestClient(self.create_app(run_job=run_job)) as restarted:
            self.assertEqual(restarted.get(interrupted_url, headers=AUTH).json(), failed)
            self.assertEqual(restarted.get(retry_url, headers=AUTH).json()["status"], "SUCCEEDED")
        self.assertEqual(len(executions), 1)

    def test_retries_terminal_write_without_rerunning_analysis(self):
        connect = sqlite3.connect

        def connect_with_short_timeout(path):
            return connect(path, timeout=0.02)

        for expected_status in ("SUCCEEDED", "FAILED"):
            with self.subTest(expected_status=expected_status):
                entered, ready, retry_waiting, database_released = Event(), Event(), Event(), Event()
                executions = []

                def run_job(request):
                    executions.append(request)
                    entered.set()
                    if not ready.wait(5):
                        raise TimeoutError("The test did not release the analysis.")
                    if expected_status == "FAILED":
                        raise AnalysisJobError("INPUT_FAILED", "예제 입력을 읽을 수 없습니다.")
                    return sample_revision()

                def wait_for_lock_release(_):
                    retry_waiting.set()
                    if not database_released.wait(5):
                        raise TimeoutError("The test did not release the SQLite lock.")

                with (
                    patch("agent.job_store.sqlite3.connect", side_effect=connect_with_short_timeout),
                    patch("agent.job_store.sleep", side_effect=wait_for_lock_release) as retry_delay,
                    TestClient(self.create_app(run_job=run_job)) as client,
                ):
                    receipt = client.post(ANALYSES_PATH, json=REVISION, headers=headers(expected_status))
                    self.assertEqual(receipt.status_code, 202)
                    self.assertTrue(entered.wait(5))
                    with closing(connect(self.path)) as connection:
                        connection.execute("BEGIN IMMEDIATE")
                        try:
                            ready.set()
                            self.assertTrue(retry_waiting.wait(5), "Terminal status write was not retried.")
                        finally:
                            connection.rollback()
                            database_released.set()

                    persisted = wait_for_status(client, receipt.headers["Location"], expected_status)
                    retry_delay.assert_called_once()
                    self.assertEqual(len(executions), 1)
                    if expected_status == "SUCCEEDED":
                        self.assertEqual(persisted["result"], sample_revision().model_dump(mode="json"))
                    else:
                        self.assertEqual(persisted["failure"]["code"], "INPUT_FAILED")

    def test_unconfigured_input_is_a_failed_job(self):
        with patch.dict(os.environ, {"BIDPATCH_NOTICE_MANIFEST": ""}), TestClient(self.create_app()) as client:
            request = {"type": "INITIAL_CHECKLIST", "noticeVersionId": "nv_01"}
            accepted = client.post(ANALYSES_PATH, json=request, headers=headers("analysis:initial_checklist:nv_01:1"))
            self.assertEqual(accepted.status_code, 202)
            failed = wait_for_status(client, accepted.headers["Location"], "FAILED")
            self.assertIsNone(failed["result"])
            self.assertEqual(failed["failure"]["code"], "INPUT_SOURCE_NOT_CONFIGURED")
            self.assertFalse(failed["failure"]["retryable"])

    def test_revision_fixture_runs_through_the_document_tools(self):
        fixture = Path(__file__).parents[1] / "examples" / "notice-change.json"

        def make_agent(**options):
            self.assertIs(options["response_format"], RevisionDraft)
            list_documents, read_document = options["tools"]

            def invoke(_):
                documents = list_documents()
                self.assertEqual([doc["source"] for doc in documents], ["previous", "current"])
                evidence = []
                for document in documents:
                    blocks = read_document(document["source"], document["document_id"])["blocks"]
                    evidence.append([{
                        "blockId": block["blockId"],
                        "excerpt": block["text"],
                    } for block in blocks])
                (before_deadline, before), (after_deadline, after) = evidence
                return {"structured_response": {
                    "fromVersionId": "nv_01",
                    "toVersionId": "nv_02",
                    "changes": [{
                        "category": "REQUIREMENT",
                        "kind": "UPDATED",
                        "summary": "개발 범위에 KWCAG 2.2 준수 요건이 명시됐다.",
                        "beforeEvidence": [before],
                        "afterEvidence": [after],
                        "previousItemIds": [],
                        "newItemPositions": [1],
                    }, {
                        "category": "DEADLINE",
                        "kind": "UPDATED",
                        "summary": "제안서 제출 마감을 12월 18일 17:00으로 변경했다.",
                        "beforeEvidence": [before_deadline],
                        "afterEvidence": [after_deadline],
                        "previousItemIds": [],
                        "newItemPositions": [2],
                    }],
                    "checklistItems": [{
                        "title": "웹 접근성 기준 준수",
                        "applicability": "모든 사용자 화면",
                        "requiredDocuments": [],
                        "criteria": "KWCAG 2.2에 맞게 개발하고 결과 점검",
                        "dueAt": None,
                        "submissionMethod": None,
                        "evidence": [after],
                        "position": 1,
                        "previousItemId": None,
                    }, {
                        "title": "제안서 제출",
                        "applicability": None,
                        "requiredDocuments": ["제안서"],
                        "criteria": None,
                        "dueAt": "2026-12-18T17:00:00+09:00",
                        "submissionMethod": None,
                        "evidence": [after_deadline],
                        "position": 2,
                        "previousItemId": None,
                    }],
                    "submissionUnits": [],
                }}

            return SimpleNamespace(invoke=invoke)

        configuration = {
            "OPENAI_API_KEY": "test-key",
            "BIDPATCH_NOTICE_MANIFEST": "",
            "BIDPATCH_REVISION_FIXTURE": str(fixture),
        }
        with (
            patch.dict(os.environ, configuration),
            patch("deepagents.create_deep_agent", side_effect=make_agent) as create_agent,
            patch("deepagents.register_harness_profile"),
            patch("langchain_openai.ChatOpenAI"),
            TestClient(self.create_app()) as client,
        ):
            accepted = client.post(ANALYSES_PATH, json=REVISION, headers=headers("analysis:revision:nv_02:1"))
            self.assertEqual(accepted.status_code, 202)
            response = wait_for_status(client, accepted.headers["Location"], "SUCCEEDED")["result"]
            before, = response["changes"][0]["beforeEvidence"]
            after, = response["changes"][0]["afterEvidence"]
            self.assertEqual(before["noticeVersionId"], "nv_01")
            self.assertEqual(after["noticeVersionId"], "nv_02")
            self.assertEqual(before["location"], after["location"])
            self.assertIsNone(after["attachmentId"])
            self.assertNotIn("blockId", json.dumps(response))
            self.assertEqual(response["changes"][0]["newItemPositions"], [1])
            self.assertIn("KWCAG 2.2", response["checklistItems"][0]["evidence"][0]["excerpt"])
            self.assertEqual(response["changes"][1]["newItemPositions"], [2])
            self.assertEqual(response["checklistItems"][1]["dueAt"], "2026-12-18T17:00:00+09:00")
            self.assertEqual(response["submissionUnits"], [])
            create_agent.assert_called_once()

    def test_technical_change_without_a_checklist_link_is_not_saved_as_a_success(self):
        fixture = Path(__file__).parents[1] / "examples" / "notice-change.json"
        data = json.loads(fixture.read_text())
        # Only the technical requirement changes, so a deadline guard cannot catch this.
        data["current"]["documents"][0]["blocks"][0] = data["previous"]["documents"][0]["blocks"][0]
        path = self.path.with_suffix(".json")
        path.write_text(json.dumps(data))
        reads = []

        def make_agent(**options):
            list_documents, read_document = options["tools"]

            def invoke(_):
                refs = {}
                for doc in list_documents():
                    page = read_document(doc["source"], doc["document_id"])
                    reads.append(doc["source"])
                    block = page["blocks"][1]
                    refs[doc["source"]] = {"blockId": block["blockId"], "excerpt": block["text"]}
                result = sample_revision().model_dump()
                result["changes"] = [{
                    "category": "REQUIREMENT", "kind": "UPDATED", "summary": "접근성 기준 변경",
                    "beforeEvidence": [refs["previous"]], "afterEvidence": [refs["current"]],
                    "previousItemIds": [], "newItemPositions": [],
                }]
                return {"structured_response": result}

            return SimpleNamespace(invoke=invoke)

        with (
            patch.dict(os.environ, {"BIDPATCH_INPUT_SOURCE": "manifest", "OPENAI_API_KEY": "offline",
                                    "BIDPATCH_NOTICE_MANIFEST": "", "BIDPATCH_REVISION_FIXTURE": str(path)}),
            patch("deepagents.create_deep_agent", side_effect=make_agent),
            patch("deepagents.register_harness_profile"),
            patch("langchain_openai.ChatOpenAI"),
            TestClient(self.create_app()) as client,
        ):
            accepted = client.post(ANALYSES_PATH, json=REVISION, headers=headers("omitted-technical"))
            status = wait_for_status(client, accepted.headers["Location"], "FAILED")
            self.assertEqual(reads, ["previous", "current"])
            self.assertIsNone(status["result"])
            self.assertEqual(status["failure"]["code"], "ANALYSIS_FAILED")
            self.assertIn("재검토", status["failure"]["detail"])
            self.assertIn("체크리스트 항목이 누락", status["failure"]["detail"])

    def test_wrong_result_target_is_rejected(self):
        def run_job(_):
            return sample_revision().model_copy(update={"toVersionId": "nv_03"})

        with TestClient(self.create_app(run_job=run_job)) as client:
            accepted = client.post(ANALYSES_PATH, json=REVISION, headers=headers("analysis:revision:nv_02:1"))
            failed = wait_for_status(client, accepted.headers["Location"], "FAILED")
            self.assertIsNone(failed["result"])
            self.assertEqual(failed["failure"]["code"], "ANALYSIS_FAILED")
