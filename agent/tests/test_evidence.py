import json
import os
import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import ChatOpenAI

from agent.analysis import Document, DocumentBlock, DocumentReader, Snapshot
from agent.analysis_service import execute_job
from agent.contracts import (
    AnalysisFailure, DocumentEvidence, InitialChecklistResult, NoticeEvidence, RevisionResult, StoredChecklistItem,
)
from agent.evidence import (
    InitialDraft, ReadBlock, ReviewDraft, RevisionDraft, notice_blocks, request_repair, resolve_evidence,
)


TEXT = "제안서는 17:00:59까지 제출합니다."
ITEM = {
    "title": "제안서 제출", "applicability": None, "requiredDocuments": ["제안서"],
    "criteria": None, "submissionMethod": None, "dueAt": None, "position": 1, "previousItemId": None,
}
REF = {"blockId": "B1.1", "excerpt": TEXT}
PATH = "checklistItems[0].evidence[0]"


def original(version="157", source="current", text=TEXT, owner=None):
    return ReadBlock(source, NoticeEvidence(
        noticeVersionId=version, attachmentId=None, location="3쪽", excerpt=text,
    ), owner)


def initial(refs):
    return InitialDraft(noticeVersionId="157", checklistItems=[dict(ITEM, evidence=refs)], submissionUnits=[])


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.blocks = {"B1.1": original()}
        self.repair = self.enterContext(patch("agent.evidence.request_repair"))

    def test_read_ids_are_stable_across_paging_and_different_for_equal_locations(self):
        rows = [DocumentBlock(locator=f"{i}쪽", text=TEXT) for i in range(1, 32)]
        reader = DocumentReader.for_current(Snapshot(notice_number="N", revision="000", documents=[
            Document(document_id=key, name=key, blocks=rows) for key in ("body", "hwp")
        ]))
        first = reader.read_document("current", "hwp", 31)["blocks"][0]
        again = reader.read_document("current", "hwp", 30)["blocks"][1]
        body = reader.read_document("current", "body", 31)["blocks"][0]
        self.assertEqual(first["blockId"], again["blockId"])
        self.assertNotEqual(body["blockId"], first["blockId"])
        blocks = notice_blocks(reader, {"current": "157"}, {"body": None, "hwp": "80"})
        self.assertEqual(len(blocks), 3)
        self.assertNotIn("B1.1", blocks)
        refs = [dict(REF, blockId=b["blockId"]) for b in (first, body)]
        result = InitialChecklistResult.model_validate(resolve_evidence(initial(refs), blocks, "offline"))
        self.assertEqual([(r.attachmentId, r.location) for r in result.checklistItems[0].evidence],
                         [("80", "31쪽"), (None, "31쪽")])
        self.repair.assert_not_called()

    def test_one_batch_preserves_other_fields_and_good_quotes_even_in_the_same_row(self):
        good = dict(REF, excerpt="17:00:59")
        draft = initial([good, dict(REF, excerpt="17:00")])
        unit = {"unitCode": "PROPOSAL", "label": "제안서", "applicability": None, "evidence": []}
        draft = InitialDraft.model_validate({**draft.model_dump(), "submissionUnits": [unit]})
        old = draft.model_dump()
        first, second = "checklistItems[0].evidence[1]", "submissionUnits[0].evidence[0]"
        self.repair.return_value = {"fixes": [{"target": k, "citation": REF} for k in (second, first)]}
        with self.assertLogs("agent.evidence", level="WARNING"):
            result = InitialChecklistResult.model_validate(resolve_evidence(draft, self.blocks, "chosen-model"))
        self.repair.assert_called_once()
        model, prompt = self.repair.call_args.args
        self.assertEqual(model, "chosen-model")
        self.assertEqual([(i["target"], i["reason"]) for i in json.loads(prompt)["issues"]],
                         [(first, "QUOTE_MISMATCH"), (second, "EMPTY_EVIDENCE")])
        self.assertEqual(draft.model_dump(), old)
        self.assertEqual(result.checklistItems[0].title, ITEM["title"])
        self.assertEqual([r.excerpt for r in result.checklistItems[0].evidence], ["17:00:59", TEXT])
        self.assertEqual(result.submissionUnits[0].evidence[0].location, "3쪽")
        self.assertNotIn("blockId", result.model_dump_json())

    def test_bad_repair_fails_closed_without_saving_partial_results_or_private_data(self):
        ok = {"target": PATH, "citation": REF}
        for fixes in ([], [ok, ok], [dict(ok, target="other")], [dict(ok, citation=None)],
                      [dict(ok, title="rewrite")], [dict(ok, citation=dict(REF, blockId="unread"))],
                      [dict(ok, citation=dict(REF, excerpt="17:00"))],
                      [dict(ok, citation=dict(REF, excerpt="제안서는 ... 제출합니다."))]):
            self.repair.reset_mock()
            self.repair.return_value = {"fixes": fixes}
            draft = initial([dict(REF, blockId="private-id")])
            with self.subTest(fixes=fixes), self.assertLogs("agent", level="WARNING") as logs:
                failure = execute_job("job-157", {"type": "INITIAL_CHECKLIST", "noticeVersionId": "157"},
                                      run_job=lambda _: resolve_evidence(draft, self.blocks, "offline"))
            self.assertIsInstance(failure, AnalysisFailure)
            self.assertFalse(failure.retryable)
            self.assertIn(f"analysis_id=job-157 path={PATH} reason=UNKNOWN_BLOCK", logs.output[0])
            self.assertNotIn("private-id", str(logs.output))
            self.assertNotIn(TEXT, str(logs.output))
            self.repair.assert_called_once()

    def test_repair_may_only_reference_the_candidates_offered_for_that_slot(self):
        blocks = {f"B1.{i}": original() for i in range(1, 9)}
        def fix(model, prompt):
            unseen = set(blocks) - set(json.loads(prompt)["blocks"])
            return {"fixes": [{"target": PATH, "citation": dict(REF, blockId=unseen.pop())}]}
        self.repair.side_effect = fix
        with self.assertLogs("agent.evidence", level="WARNING") as logs, self.assertRaises(ValueError):
            resolve_evidence(initial([]), blocks, "offline")
        self.assertIn("OUTSIDE_CANDIDATES", logs.output[-1])
        self.repair.assert_called_once()

    def test_revision_preserves_optional_before_but_rejects_cross_version_and_unlinked_history(self):
        blocks = {**self.blocks, "B2.1": original("156", "previous"), "P1.1": original("155", "stored", owner="old")}
        change = dict(category="GENERAL", kind="ADDED", summary="공고에 조건 추가", beforeEvidence=[],
                      afterEvidence=[REF], previousItemIds=[], newItemPositions=[])
        data = dict(fromVersionId="156", toVersionId="157", changes=[change], checklistItems=[], submissionUnits=[])
        result = RevisionResult.model_validate(resolve_evidence(RevisionDraft(**data), blocks, "offline"))
        self.assertEqual(result.changes[0].beforeEvidence, [])
        self.repair.assert_not_called()
        change.update(kind="UPDATED", beforeEvidence=[REF], afterEvidence=[dict(REF, blockId="B2.1")])
        with self.assertLogs("agent.evidence", level="WARNING"), self.assertRaises(ValueError):
            self.repair.return_value = {"fixes": []}
            resolve_evidence(RevisionDraft(**data), blocks, "offline")
        issues = json.loads(self.repair.call_args.args[1])["issues"]
        self.assertEqual([(i["reason"], i["candidates"]) for i in issues],
                         [("WRONG_SOURCE", ["B2.1"]), ("WRONG_SOURCE", ["B1.1"])])

    def test_stored_quote_cannot_be_shortened_or_moved_to_another_item(self):
        blocks = {"P1.1": original("155", "stored", owner="old")}
        for owner, text in (("other", TEXT), ("old", "제안서")):
            ref = {"blockId": "P1.1", "excerpt": text}
            item = dict(ITEM, previousItemId=owner, evidence=[ref])
            draft = RevisionDraft(fromVersionId="156", toVersionId="157", changes=[],
                                  checklistItems=[item], submissionUnits=[])
            self.repair.return_value = {"fixes": [{"target": PATH, "citation": ref}]}
            with self.subTest(owner=owner), self.assertLogs("agent.evidence"), self.assertRaises(ValueError):
                resolve_evidence(draft, blocks, "offline")

    def test_review_can_report_missing_without_inventing_an_upload_citation(self):
        for status in ("MISSING", "NEEDS_CONFIRMATION"):
            draft = ReviewDraft(reviewId="12", items=[dict(checklistItemId="1", status=status, reason="확인 필요",
                                                           nextAction="확인해 주세요.", documentEvidence=[])])
            result = resolve_evidence(draft, {}, "offline")
            self.assertEqual(result["items"][0]["documentEvidence"], [])
        self.repair.assert_not_called()

    def test_review_repair_cannot_count_one_document_passage_twice(self):
        proof = "유사 사업 구축 실적 1건"
        requirement = StoredChecklistItem(**dict(ITEM, id="1", title="실적", criteria="구축 실적 2건 이상",
                                                evidence=[original().original]))
        blocks = {"B1.1": ReadBlock("submission", DocumentEvidence(
            documentId="d1", location="1쪽", excerpt=proof,
        ))}
        draft = ReviewDraft(reviewId="12", items=[dict(
            checklistItemId="1", status="SATISFIED", reason="두 가지 실적", nextAction=None,
            documentEvidence=[dict(REF, excerpt=proof), dict(REF, blockId="unknown", excerpt=proof)],
        )])
        self.repair.return_value = {"fixes": [{
            "target": "items[0].documentEvidence[1]", "citation": dict(REF, excerpt=proof.replace(" ", "\n")),
        }]}
        with self.assertLogs("agent.evidence", level="WARNING") as logs, self.assertRaises(ValueError):
            resolve_evidence(draft, blocks, "offline", review_items={"1": requirement})
        self.assertIn("DUPLICATE_QUOTE", logs.output[-1])
        issue, = json.loads(self.repair.call_args.args[1])["issues"]
        self.assertEqual(issue["row"]["requirement"]["criteria"], requirement.criteria)
        self.assertEqual(issue["alreadyCited"], [proof])

    def test_candidate_limit_keeps_whole_blocks_and_stops_before_an_oversized_request(self):
        blocks = {f"B1.{i}": original(text=TEXT + "가" * 2000) for i in range(1, 7)}
        self.repair.return_value = {"fixes": [{"target": PATH, "citation": REF}]}
        with patch("agent.evidence.MAX_REPAIR_CHARS", 3000), self.assertLogs("agent.evidence"):
            resolve_evidence(initial([]), blocks, "offline")
        request = json.loads(self.repair.call_args.args[1])
        self.assertEqual(list(request["blocks"]), ["B1.1"])
        self.assertEqual(request["blocks"]["B1.1"]["text"], blocks["B1.1"].original.excerpt)
        with patch("agent.evidence.MAX_REPAIR_CHARS", 100), self.assertLogs("agent.evidence"):
            with self.assertRaisesRegex(ValueError, "크기"):
                resolve_evidence(initial([]), blocks, "offline")
        self.repair.assert_called_once()


class RepairRequestTests(unittest.TestCase):
    def test_repair_uses_the_selected_model_without_tools_storage_or_transport_retries(self):
        def generate(model, messages, **kwargs):
            self.assertEqual(model.model_name, "gpt-6.2-astra")
            self.assertEqual(model.max_retries, 0)
            self.assertFalse(model.store)
            self.assertNotIn("tools", kwargs)
            data = {"fixes": [{"target": PATH, "citation": None}]}
            msg = AIMessage(content="", additional_kwargs={"parsed": data})
            return ChatResult(generations=[ChatGeneration(message=msg)])
        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "offline"}, clear=True),
            patch("socket.socket.connect", side_effect=AssertionError("offline")),
            patch.object(ChatOpenAI, "_generate", new=generate),
        ):
            response = request_repair("gpt-6.2-astra", "{}")
        self.assertIsNone(response.fixes[0].citation)
