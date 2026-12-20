"""Real Deep Agents graph with local model responses, no provider or LangSmith network."""

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import ChatOpenAI

from agent.analysis import Document, DocumentBlock, Snapshot
from agent.examples.cp8.scenario import scripted_response
from agent.initial_checklist import analyze_initial_checklist
from agent.notice_loader import InitialChecklistDocuments
from agent.trace_callbacks import TraceCallbacks, revision_decisions
from agent.tracing import Trace, bind_trace


CANARY = "private-never-save-this"
PATH = "checklistItems[0].evidence[0]"


class TraceCallbackTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.trace = Trace("ana_" + "a" * 32, "INITIAL_CHECKLIST", self.events.append)
        self.enterContext(patch.dict(os.environ, {
            "OPENAI_API_KEY": "offline", "LANGSMITH_TRACING": "true", "LANGSMITH_API_KEY": CANARY,
        }, clear=True))
        self.connect = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.documents = InitialChecklistDocuments(
            noticeVersionId="v1",
            current=Snapshot(notice_number=CANARY, revision=None, documents=[
                Document(document_id=CANARY, name=CANARY, source_url=CANARY,
                         blocks=[DocumentBlock(locator="1쪽", text=f"{CANARY} 기술제안서를 제출해야 합니다.")]),
            ]),
            attachments={CANARY: None}, duplicate_attachment_ids={CANARY: [CANARY]},
        )

    def tearDown(self):
        self.connect.assert_not_called()
        self.assertNotIn(CANARY, json.dumps(self.events, ensure_ascii=False))

    def data(self, event):
        return [e["data"] for e in self.events if e["event"] == event]

    def analyze(self, trace, *, reject=False):
        """Force exactly one real structured repair path, scripted at the transport boundary."""
        requests = []

        def generate(model, messages, **kwargs):
            requests.append(model._get_request_payload(messages, **kwargs))
            if model.max_retries == 0:
                block = json.loads(messages[-1].content)["blocks"]["B1.1"]
                citation = {"blockId": "B1.1", "excerpt": block["text"]}
                parsed = {"fixes": [{"target": PATH, "citation": None if reject else citation}]}
                message = AIMessage(content="", additional_kwargs={"parsed": parsed})
            else:
                message = scripted_response(model, messages).generations[0].message
                if not message.tool_calls:
                    draft = json.loads(message.content)
                    draft["checklistItems"][0]["evidence"] = []
                    message.content = json.dumps(draft)
            message.usage_metadata = {
                "input_tokens": 15, "output_tokens": 4, "total_tokens": 19,
                "input_token_details": {"cache_read": 5}, "output_token_details": {"reasoning": 2},
            }
            return ChatResult(generations=[ChatGeneration(message=message)])

        with (bind_trace(trace), patch.object(ChatOpenAI, "_generate", new=generate),
              self.assertLogs("agent.evidence", level="WARNING")):
            result = analyze_initial_checklist(self.documents)
        return requests, result

    def test_graph_and_repair_do_not_change_requests_or_results(self):
        plain, expected = self.analyze(None)
        traced, observed = self.analyze(self.trace)
        self.assertEqual(plain, traced)
        self.assertEqual(expected, observed)
        self.assertEqual(len(plain), 4)
        self.assertEqual([row["phase"] for row in self.data("model.started")], ["analysis"] * 3 + ["repair"])
        self.assertEqual(self.data("model.finished")[-1], {
            "phase": "repair", "model": "gpt-6.2-astra", "inputTokens": 15, "outputTokens": 4,
            "totalTokens": 19, "cacheReadTokens": 5, "reasoningTokens": 2,
        })
        self.assertEqual(self.data("tool.finished"), [
            {"tool": "list_documents", "count": 1},
            {"tool": "read_document", "document": "D01", "blocks": ["B1.1"]},
        ])
        self.assertEqual(self.data("document.coverage")[0]["duplicateCount"], 1)
        self.assertEqual(self.data("evidence.invalid"), [{"path": PATH, "reasonCode": "EMPTY_EVIDENCE", "attempt": 0}])
        self.assertEqual(self.data("evidence.linked")[-1], {
            "path": PATH, "blockId": "B1.1", "source": "current", "repaired": True,
        })
        self.assertEqual(self.data("repair.checked"), [{"passed": True}])
        self.trace.emit("job.finalized")
        self.assertFalse(self.data("job.finalized")[0]["incomplete"])

    def test_failed_repair_retains_failure_without_model_reply(self):
        with self.assertRaises(ValueError):
            self.analyze(self.trace, reject=True)
        self.assertEqual(self.data("repair.checked"), [{"passed": False}])
        self.assertEqual(self.data("validation.finished")[-1], {"stage": "result", "passed": False, "reasonCode": "EMPTY_EVIDENCE"})
        self.assertEqual(len(self.data("model.started")), 4)

    def test_parallel_tool_order_and_error_payloads(self):
        handler = TraceCallbacks(self.trace, CANARY, None)
        first, second, third = uuid4(), uuid4(), uuid4()
        handler.on_tool_start({"name": "read_document"}, CANARY, run_id=first)
        handler.on_tool_start({"name": "read_previous_checklist"}, CANARY, run_id=second)
        handler.on_tool_start({"name": CANARY}, CANARY, run_id=third)
        page = {"items": [{"evidence": [{"blockId": "P1.1", "excerpt": CANARY}]}], "next_item": 2}
        handler.on_tool_end(ToolMessage(content=json.dumps(page), tool_call_id=CANARY), run_id=second)
        handler.on_tool_end({"error": CANARY}, run_id=first)
        handler.on_tool_error(ValueError(CANARY), run_id=third)
        self.assertEqual(self.events[3]["spanId"], self.events[1]["spanId"])
        self.assertEqual(self.data("tool.finished"), [
            {"tool": "read_previous_checklist", "blocks": ["P1.1"], "nextItem": 2, "count": 1},
        ])
        self.assertEqual(self.data("tool.failed"), [{"tool": "read_document"}, {"tool": "internal"}])

        model_run = uuid4()
        for _ in range(2):
            handler.on_chat_model_start({}, [], run_id=model_run)
        handler.on_llm_error(ValueError(CANARY), run_id=model_run)
        self.assertEqual(self.data("model.started"), [{"phase": "analysis", "model": "unknown"}])
        self.assertEqual(self.data("model.failed"), self.data("model.started"))

    def test_previous_item_aliases_survive_reordering_without_counting_updates_as_carried(self):
        old, changed = CANARY + "a", CANARY + "b"
        checklist = SimpleNamespace(items=[SimpleNamespace(id=old), SimpleNamespace(id=changed)])
        self.trace.callbacks = TraceCallbacks(self.trace, CANARY, checklist)
        with bind_trace(self.trace):
            revision_decisions(SimpleNamespace(
                changes=[SimpleNamespace(kind="UPDATED", newItemPositions=[1], previousItemIds=[changed])],
                checklistItems=[
                    SimpleNamespace(previousItemId=changed, position=1),
                    SimpleNamespace(previousItemId=old, position=2),
                ],
            ))
        self.assertEqual(self.data("decision.changed"), [
            {"kind": "UPDATED", "index": 0, "positions": [1], "previousItems": ["Q02"]},
        ])
        self.assertEqual(self.data("decision.carried"), [{"item": "Q01", "position": 2}])

    def test_bad_callback_output_marks_trace_partial_and_does_not_retry(self):
        handler = TraceCallbacks(self.trace, CANARY, None)
        call = uuid4()
        handler.on_tool_start({"name": "read_document"}, "", run_id=call)
        handler.on_tool_end({"blocks": [{"blockId": CANARY}]}, run_id=call)
        self.trace.emit("job.finalized")
        self.assertTrue(self.data("job.finalized")[0]["incomplete"])

        def fail(_):
            raise OSError(CANARY)

        calls, result = self.analyze(Trace("ana_" + "b" * 32, "INITIAL_CHECKLIST", fail))
        self.assertEqual(len(calls), 4)
        self.assertEqual(result.noticeVersionId, "v1")
