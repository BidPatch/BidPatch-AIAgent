"""Exercise the pinned LangSmith clients without contacting any remote service."""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

import httpx2
import requests

from agent.trace_langsmith import HOST, export_langsmith


class LangSmithV2HttpTests(unittest.TestCase):
    def test_existing_root_batch_child_and_verify_after_indexing(self):
        project, workspace = str(uuid4()), str(uuid4())
        self.enterContext(patch.dict(os.environ, {
            "LANGSMITH_API_KEY": "offline-canary",
            "LANGSMITH_PROJECT": "OfflineQA",
            "LANGSMITH_WORKSPACE_ID": workspace,
        }, clear=True))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("no network")))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("no DNS")))
        sleep = self.enterContext(patch("time.sleep"))
        bundle = Path(self.enterContext(TemporaryDirectory())) / "bundle"
        bundle.mkdir()
        events = [
            {"seq": i, "event": name, "data": data, "at": f"2026-12-19T01:00:0{i}Z"}
            for i, (name, data) in enumerate([
                ("request.accepted", {}),
                ("input.loaded", {"documentCount": 1}),
                ("job.finalized", {"jobStatus": "SUCCEEDED"}),
            ], 1)
        ]
        case = {"caseId": "A", "type": "INITIAL_CHECKLIST", "executionMode": "scripted",
                "jobStatus": "SUCCEEDED", "events": events}
        (bundle / "transport.json").write_text(json.dumps({"schemaVersion": 1, "cases": [case]}))
        root = export_langsmith(bundle)["roots"]["A"]
        child = str(uuid5(UUID(root), "2"))
        metadata = {"executionMode": "scripted", "exportMode": "post_run"}
        common = {"run_type": "CHAIN", "trace_id": root, "project_id": project,
                  "metadata": metadata, "extra": {"metadata": metadata}}
        existing = {**common, "id": root, "parent_run_ids": [], "name": "BidPatch.INITIAL_CHECKLIST",
                    "inputs": {"caseId": "A"}, "outputs": {"jobStatus": "SUCCEEDED", "observations": [
                        {"seq": 3, "event": "job.finalized", "jobStatus": "SUCCEEDED"}]}}
        writes, probes, reads = [], [], []

        def check_headers(request):
            self.assertTrue(str(request.url).startswith(HOST + "/"))
            self.assertEqual(request.headers["X-API-Key"], "offline-canary")
            self.assertEqual(request.headers["X-Tenant-Id"], workspace)

        def legacy_send(session, request, **kwargs):
            check_headers(request)
            response = requests.Response()
            response.request, response.url, response.status_code = request, request.url, 200
            path = urlsplit(request.url).path
            if (request.method, path) == ("GET", "/sessions"):
                body = [{"id": project, "name": "OfflineQA", "tenant_id": workspace,
                         "reference_dataset_id": None}]
            else:
                self.assertEqual((request.method, path), ("POST", "/runs/batch"))
                self.assertEqual(probes, [child])
                payload = json.loads(request.body)
                self.assertEqual(set(payload), {"post"})
                row, = payload["post"]
                self.assertEqual((row["id"], row["parent_run_id"], row["session_id"]), (child, root, project))
                self.assertNotIn("offline-canary", json.dumps(payload))
                writes.append(row)
                body = {}
            response._content = json.dumps(body).encode()
            return response

        def v2_send(client, request, **kwargs):
            check_headers(request)
            if request.method == "GET":
                self.assertEqual(request.url.path, f"/api/v2/runs/{child}")
                self.assertEqual(request.url.params["project_id"], project)
                self.assertTrue(reads)
                probes.append(child)
                return httpx2.Response(404, json={"detail": "not found"}, request=request)
            self.assertEqual((request.method, request.url.path), ("POST", "/api/v2/runs/query"))
            params = json.loads(request.content)
            self.assertEqual(params["project_ids"], [project])
            self.assertLessEqual(set(params["ids"]), {root, child})
            self.assertTrue({"ID", "TRACE_ID", "PROJECT_ID", "PARENT_RUN_IDS", "INPUTS", "OUTPUTS",
                             "NAME", "RUN_TYPE"} <= set(params["selects"]))
            reads.append(bool(writes))
            if len(reads) == 1:
                return httpx2.Response(429, headers={"Retry-After": "2"}, json={}, request=request)
            rows = [existing]
            if reads.count(True) > 1:
                stored = {k: writes[0][k] for k in ("id", "name", "inputs", "outputs")}
                rows.append({**stored, **common, "parent_run_ids": [root]})
            items = [row for row in rows if row["id"] in params["ids"]]
            return httpx2.Response(200, json={"items": items, "next_cursor": None}, request=request)

        with patch.object(requests.Session, "send", legacy_send), patch.object(httpx2.Client, "send", v2_send):
            first = export_langsmith(bundle, send=True)
            self.assertEqual((first["created"], first["verified"]), (1, 2))
            self.assertGreaterEqual(reads.count(True), 2)
            self.assertTrue(any(call.args[0] >= 2 for call in sleep.call_args_list))
            second = export_langsmith(bundle, send=True)
            self.assertEqual((second["created"], second["verified"]), (0, 2))
            self.assertEqual(probes, [child])
            self.assertEqual(len(writes), 1)
