"""Offline LangSmith tests, including the installed SDK's final serialized request."""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx2
from langsmith import Client, NotFoundError, RateLimitError
from langsmith.utils import LangSmithAuthError, LangSmithNotFoundError, LangSmithRateLimitError

from agent.trace_langsmith import HOST, READ_BACK_DELAYS, VerificationError, export_langsmith

SECRET = "private-canary-never-export"
KEY = "fake-authentication-canary"


class LangSmithExportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"LANGSMITH_PROJECT": "BidPatchQA"}, clear=True))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("no network")))
        self.enterContext(patch("socket.gethostbyname", side_effect=AssertionError("no DNS")))
        self.bundle = Path(self.enterContext(TemporaryDirectory())) / "cases"
        self.bundle.mkdir()
        (self.bundle / "summary.md").write_text(SECRET)
        self.events = []
        self.call("request.accepted")
        self.call("input.loaded", documentCount=1, model=SECRET)
        self.call("model.started", "model-1", phase="analysis", model="gpt-4o-mini")
        self.call("model.finished", "model-1", inputTokens=12, outputTokens=4, totalTokens=16,
                  reasoningTokens=1, cacheReadTokens=3)
        self.call("tool.started", "tool-1", tool="read_document")
        self.call("tool.started", "tool-2", tool="list_documents")
        self.call("tool.finished", "tool-2", count=1)
        self.call("tool.finished", "tool-1", blocks=["B1.1"])
        self.call("evidence.linked", blockId="B1.1", source="submission", item="Q01")
        self.call("decision.reviewed", item="Q01", final="SATISFIED", reasonCode=SECRET)
        self.call("validation.finished", passed=True, stage="response")
        self.call("calculation.closed")
        self.call("job.finalized", jobStatus="SUCCEEDED")
        self.save()

    def call(self, name, span="job", **fields):
        seq = len(self.events) + 1
        self.events.append({"event": name, "at": f"2026-12-19T01:00:{seq:02d}Z", "seq": seq,
                            "spanId": span, "analysisId": SECRET, "data": {**fields, "excerpt": SECRET}})

    def save(self):
        case = {"caseId": "C03", "type": "DOCUMENT_REVIEW", "executionMode": "scripted",
                "jobStatus": "SUCCEEDED", "events": self.events}
        (self.bundle / "transport.json").write_text(json.dumps({"schemaVersion": 1, "cases": [case]}))

    def test_preview_offline_without_credentials_and_approval_bound_to_target_and_data(self):
        with patch("agent.trace_langsmith.Client") as client:
            with self.assertRaisesRegex(ValueError, "dry-run"):
                export_langsmith(self.bundle, send=True)
            preview = export_langsmith(self.bundle)
            self.assertEqual(preview["status"], "PREVIEW")
            self.assertNotIn(SECRET, json.dumps(preview))
            self.assertEqual(preview, export_langsmith(self.bundle))
            with self.assertRaisesRegex(ValueError, "API_KEY"):
                export_langsmith(self.bundle, send=True)
            os.environ["LANGSMITH_API_KEY"] = KEY
            with patch.dict(os.environ, {"LANGSMITH_PROJECT": "Different"}):
                with self.assertRaisesRegex(ValueError, "dry-run"):
                    export_langsmith(self.bundle, send=True)
            self.events[1]["data"]["documentCount"] = 2
            self.save()
            with self.assertRaisesRegex(ValueError, "dry-run"):
                export_langsmith(self.bundle, send=True)
            client.assert_not_called()

    def test_bad_destination_or_unmatched_calls_refused(self):
        for settings in ({"LANGSMITH_PROJECT": ""}, {"LANGSMITH_RUNS_ENDPOINTS": SECRET},
                         {"LANGSMITH_AGENT_ID": "agent", "LANGSMITH_AGENT_ENVIRONMENT": "local"},
                         {"LANGSMITH_ENDPOINT": "https://example.org"}):
            with patch.dict(os.environ, settings), self.assertRaises(ValueError):
                export_langsmith(self.bundle)
        with patch.dict(os.environ, {"LANGSMITH_AGENT_ID": "agent", "LANGSMITH_AGENT_ENVIRONMENT": "local"},
                        clear=True):
            self.assertEqual(export_langsmith(self.bundle)["target"]["address"]["environment"], "LOCAL")
        self.events.pop(3)
        self.save()
        with self.assertRaises(ValueError):
            export_langsmith(self.bundle)

    def fake_cloud(self):
        os.environ.update(LANGSMITH_API_KEY=KEY, LANGCHAIN_METADATA=SECRET)
        self.project = str(uuid4())
        self.saved, self.posts = {}, []
        self.sleep = self.enterContext(patch("agent.trace_langsmith.time.sleep"))
        self.project_lookup = self.enterContext(patch.object(
            Client, "read_project", return_value=SimpleNamespace(id=self.project)))
        self.reader = self.enterContext(patch("agent.trace_langsmith._reader")).return_value.__enter__.return_value
        self.reader.runs.query.side_effect = self.query
        self.reader.runs.retrieve.side_effect = self.retrieve
        self.write = self.enterContext(patch.object(Client, "request_with_retries", side_effect=self.post))
        return export_langsmith(self.bundle)

    def remote(self, ident):
        row = self.saved[ident]
        return SimpleNamespace(**{**row, "project_id": self.project, "run_type": row["run_type"].upper(),
                                  "parent_run_ids": [row["parent_run_id"]] if "parent_run_id" in row else []})

    def query(self, *, ids, project_ids, **kwargs):
        self.assertEqual(project_ids, [self.project])
        return [self.remote(ident) for ident in reversed(ids) if ident in self.saved]

    def retrieve(self, ident, *, project_id, **kwargs):
        self.assertEqual(project_id, self.project)
        if ident not in self.saved:
            raise NotFoundError(SECRET, response=httpx2.Response(
                404, request=httpx2.Request("GET", HOST + "/api/v2/runs/" + ident)), body=None)
        return self.remote(ident)

    def post(self, method, url, *, request_kwargs, stop_after_attempt):
        self.assertEqual((method, url, stop_after_attempt), ("POST", "/runs/batch", 1))
        payload = json.loads(request_kwargs["data"])
        self.assertEqual(set(payload), {"post"})
        self.assertNotIn(KEY, json.dumps(payload))
        self.assertNotIn(SECRET, json.dumps(payload))
        self.posts.append(payload["post"])
        for data in payload["post"]:
            self.assertNotIn("runtime", data["extra"])
            self.assertEqual(data["session_id"], self.project)
            self.assertNotIn(data["id"], self.saved)
            self.saved[data["id"]] = data

    def test_slow_visibility_and_resume_without_reposting(self):
        count = self.fake_cloud()["runs"]
        self.reader.runs.query.side_effect = lambda **kwargs: []
        with self.assertRaisesRegex(VerificationError, "RUN_NOT_VISIBLE") as failure:
            export_langsmith(self.bundle, send=True)
        self.assertNotIn(SECRET, str(failure.exception))
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.reader.runs.query.call_count, 1 + len(READ_BACK_DELAYS))
        self.assertGreater(sum(call.args[0] for call in self.sleep.call_args_list), 1.3)
        # A filtered query does not prove absence. Individual GETs still find all IDs.
        progress = []
        sent = export_langsmith(self.bundle, send=True, progress=lambda i, n: progress.append((i, n)))
        self.assertEqual(progress, [(count, count)])
        self.assertEqual(sent["created"], 0)
        self.assertEqual(self.write.call_count, 1)

    def test_missing_project_or_denied_run_read_never_writes(self):
        self.fake_cloud()
        self.project_lookup.side_effect = LangSmithNotFoundError(SECRET)
        with self.assertRaisesRegex(VerificationError, "PROJECT_NOT_FOUND"):
            export_langsmith(self.bundle, send=True)
        self.project_lookup.side_effect = None
        self.reader.runs.retrieve.side_effect = LangSmithAuthError(SECRET)
        with self.assertRaises(ValueError) as failure:
            export_langsmith(self.bundle, send=True)
        self.assertNotIn(SECRET, str(failure.exception))
        self.write.assert_not_called()

    def test_rate_limits_never_become_a_missing_run_or_repeat_a_post(self):
        self.fake_cloud()
        self.reader.runs.query.side_effect = RateLimitError(SECRET, response=httpx2.Response(
            429, headers={"Retry-After": "120"}, request=httpx2.Request("POST", HOST + "/api/v2/runs/query")),
            body=None)
        with self.assertRaisesRegex(VerificationError, "RATE_LIMITED.*120") as failure:
            export_langsmith(self.bundle, send=True)
        self.assertNotIn(SECRET, str(failure.exception))
        self.write.assert_not_called()
        self.sleep.assert_not_called()
        self.reader.runs.query.side_effect = self.query
        self.write.side_effect = LangSmithRateLimitError(SECRET)
        with self.assertRaisesRegex(VerificationError, "RATE_LIMITED"):
            export_langsmith(self.bundle, send=True)
        self.assertEqual(self.write.call_count, 1)

    def test_final_sdk_payload_retry_and_remote_reconciliation(self):
        preview = self.fake_cloud()
        saved = self.saved
        def partial(*args, **kwargs):
            self.post(*args, **kwargs)
            for ident in list(saved)[2:]:
                del saved[ident]
            raise ConnectionError(SECRET)  # two runs reached destination, acknowledgement lost

        self.write.side_effect = partial
        with self.assertRaises(ValueError) as failed:
            export_langsmith(self.bundle, send=True)
        self.assertNotIn(SECRET, str(failed.exception))
        self.assertEqual(len(saved), 2)
        self.write.side_effect = self.post
        def delayed(**kwargs):
            if len(self.posts) == 2 and self.reader.runs.query.call_count < 7:
                return []
            return self.query(**kwargs)

        self.reader.runs.query.side_effect = delayed
        sent = export_langsmith(self.bundle, send=True)
        self.assertEqual(sent["created"], sent["runs"] - 2)
        self.assertEqual(sent["verified"], len(saved))
        self.assertEqual(len(saved), 7)
        self.assertEqual(export_langsmith(self.bundle, send=True)["created"], 0)
        root_id = preview["roots"]["C03"]
        self.assertEqual(UUID(root_id).version, 5)
        root = saved.pop(root_id)
        self.assertEqual(root["extra"]["metadata"]["executionMode"], "scripted")
        self.assertEqual(root["outputs"]["observations"][0]["blockId"], "B1.1")
        for child in saved.values():
            self.assertEqual(child["trace_id"], root_id)
            self.assertEqual(child["parent_run_id"], root_id)
            self.assertTrue(child["dotted_order"].startswith(root["dotted_order"] + "."))
        llm, = [s for s in saved.values() if s["run_type"] == "llm"]
        usage = llm["outputs"]["usage_metadata"]
        self.assertEqual(usage["total_tokens"], 16)
        self.assertEqual(usage["input_token_details"]["cache_read"], 3)
        self.assertEqual(usage["output_token_details"]["reasoning"], 1)
        saved[root_id] = root
        root["extra"]["metadata"]["executionMode"] = "real"
        with self.assertRaisesRegex(VerificationError, "RUN_MISMATCH.*metadata"):
            export_langsmith(self.bundle, send=True)
        root["extra"]["metadata"]["executionMode"] = "scripted"
        usage["total_tokens"] = 999
        with self.assertRaisesRegex(VerificationError, "RUN_MISMATCH.*outputs"):
            export_langsmith(self.bundle, send=True)
        self.assertEqual(self.write.call_count, 2)
