"""Run the real Deep Agents graph with a scripted, offline ChatOpenAI response."""

import json
import os
import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import ChatOpenAI

from agent.analysis import Document, DocumentBlock, Snapshot
from agent.initial_checklist import analyze_initial_checklist
from agent.notice_loader import InitialChecklistDocuments


class InitialAgentFlowTests(unittest.TestCase):
    def test_tool_block_id_round_trips_through_structured_output_to_spring_evidence(self):
        repair = self._run_flow(missing_item=False)
        repair.assert_not_called()

    def test_empty_array_reaches_one_repair_for_the_item_only(self):
        with self.assertLogs("agent.evidence", level="WARNING") as logs:
            repair = self._run_flow(missing_item=True)
        repair.assert_called_once()
        self.assertIn("EMPTY_EVIDENCE", logs.output[0])

    def _run_flow(self, *, missing_item):
        source = DocumentBlock(locator="표 7 2행", text="기술제안서를 제출해야 합니다.")
        documents = InitialChecklistDocuments(
            noticeVersionId="157",
            current=Snapshot(
                notice_number="DEMO", revision="000",
                documents=[Document(document_id="body", name="공고문.pdf", blocks=[source])],
            ),
            attachments={"body": None},
            duplicate_attachment_ids={"body": ["79"]},
        )

        turns = []

        def generate(model, messages, **kwargs):
            last = messages[-1]
            turns.append(last.name or last.type)
            if last.type == "human":
                message = AIMessage(content="", tool_calls=[{"name": "list_documents", "args": {}, "id": "list"}])
            elif last.name == "list_documents":
                (doc,) = json.loads(last.content)
                args = {"source": doc["source"], "document_id": doc["document_id"]}
                message = AIMessage(content="", tool_calls=[{"name": "read_document", "args": args, "id": "read"}])
            else:
                self.assertEqual(last.name, "read_document")
                (block,) = json.loads(last.content)["blocks"]
                self.assertTrue(block["blockId"])
                payload = model._get_request_payload(messages, **kwargs)
                self.assertNotIn("delete", [tool["name"] for tool in payload["tools"]])
                schema = payload["text"]["format"]["schema"]
                for field in ("checklistItems", "submissionUnits"):
                    row = schema["properties"][field]["items"]["$ref"].split("/")[-1]
                    evidence = schema["$defs"][row]["properties"]["evidence"]
                    self.assertEqual(evidence["minItems"], 1)
                refs = [{"blockId": block["blockId"], "excerpt": block["text"]}]
                message = AIMessage(content=json.dumps({
                    "noticeVersionId": "157",
                    "checklistItems": [{
                        "title": "기술제안서 제출", "applicability": None, "requiredDocuments": ["기술제안서"],
                        "criteria": None, "dueAt": None, "submissionMethod": None,
                        "evidence": [] if missing_item else refs,
                        "position": 1, "previousItemId": None,
                    }],
                    "submissionUnits": [{
                        "unitCode": "PROPOSAL", "label": "기술제안서", "applicability": None, "evidence": refs,
                    }],
                }))
            return ChatResult(generations=[ChatGeneration(message=message)])

        def fix(_model_name, prompt):
            request = json.loads(prompt)
            (issue,) = request["issues"]
            self.assertEqual(issue["target"], "checklistItems[0].evidence[0]")
            self.assertEqual(issue["reason"], "EMPTY_EVIDENCE")
            (block_id,) = issue["candidates"]
            citation = {"blockId": block_id, "excerpt": request["blocks"][block_id]["text"]}
            return {"fixes": [{"target": issue["target"], "citation": citation}]}

        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "offline"}, clear=True),
            patch("socket.socket.connect", side_effect=AssertionError("offline test")),
            patch.object(ChatOpenAI, "_generate", new=generate),
            patch("agent.evidence.request_repair", side_effect=fix) as repair,
        ):
            result = analyze_initial_checklist(documents)

        self.assertEqual(turns, ["human", "list_documents", "read_document"])
        for row in (result.checklistItems[0], result.submissionUnits[0]):
            self.assertEqual(row.model_dump()["evidence"], [{
                "noticeVersionId": "157", "attachmentId": None, "location": source.locator, "excerpt": source.text,
            }])
        return repair
