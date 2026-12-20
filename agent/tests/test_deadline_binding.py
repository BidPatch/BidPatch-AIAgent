"""Synthetic controls for filing identity, independent schedules and calendar revisions."""

import unittest
from datetime import datetime
from unittest.mock import patch

from agent.analysis import Document, DocumentBlock, Snapshot
from agent.contracts import (
    ChecklistItem, NoticeEvidence, RevisionChange, RevisionResult, StoredChecklist, StoredChecklistItem,
)
from agent.deadline_binding import DeadlineBinding
from agent.deadline_text import filing_dates
from agent.notice_loader import BID_DEADLINE_LOCATION, InitialChecklistDocuments, RevisionDocuments
from agent.revision_deadlines import validate_initial_deadlines, validate_notice_deadline_changes
from agent.validation import ValidationIssue


def _snapshot(version, entries):
    return Snapshot(notice_number="test", revision=version, documents=[
        Document(document_id=version, name="공고문", blocks=[
            DocumentBlock(locator=loc, text=text) for loc, text in entries.items()
        ])
    ])


def _ref(version, location, excerpt):
    return NoticeEvidence(noticeVersionId=version, attachmentId=None, location=location, excerpt=excerpt)


def _item(title, due, refs, **kwargs):
    return ChecklistItem(**{
        "title": title, "requiredDocuments": [], "criteria": None, "applicability": None,
        "submissionMethod": None, "evidence": refs, "dueAt": due, "previousItemId": None,
        "position": 1, **kwargs,
    })


def _initial(entries, title="제안서 제출", due="2028-07-21T14:00:00+09:00", *, refs=None, binding=None,
             gaps=(), method=None):
    docs = InitialChecklistDocuments(noticeVersionId="current", current=_snapshot("current", entries),
                                     attachments={"current": None})
    excerpts = {("current", None, key): value for key, value in entries.items() if key not in gaps}
    item = _item(title, due, [_ref("current", k, v) for k, v in (entries if refs is None else refs).items()],
                 submissionMethod=method)
    validate_initial_deadlines([item], docs, excerpts, bindings={1: binding} if binding else None)


class BindingTests(unittest.TestCase):
    def rejection(self, code, callback, *args, **kwargs):
        with self.assertRaises(ValidationIssue) as caught:
            callback(*args, **kwargs)
        self.assertEqual(caught.exception.reason_code, "DEADLINE_" + code)
        return caught.exception

    def test_non_filing_dates_and_missing_or_undated_evidence(self):
        for text in ("제안서를 직접 제출한다.", "제안서 마감 2028.7.21.",
                     "제안서 접수 시작 2028.7.21. 14:00", "제안서 개찰 2028.7.21. 14:00",
                     "제안서 평가 2028.7.21. 14:00", "제안서 접수 2028.7.21. 14:00부터"):
            with self.subTest(text=text):
                self.rejection("EVIDENCE_MISSING", _initial, {"1": text})
                _initial({"1": text}, due=None)
        self.rejection("SCOPE_UNRESOLVED", _initial, {"1": "제출 마감 2028.7.21. 14:00"})

    def test_heading_and_period_are_checked_against_one_based_evidence(self):
        entries = {"문단 1": "전자입찰", "문단 2": "일 시 : 2028. 7. 16. 09:00 ~ 7. 21. 14:00",
                   BID_DEADLINE_LOCATION: "입찰 마감일시 2028-07-21 14:00 (한국시간)"}
        hint = DeadlineBinding(task="price", channel="electronic", role="end", scopeRefs=[1], timeRefs=[2, 3])
        _initial(entries, "가격투찰", binding=hint)
        for update in ({"scopeRefs": [2]}, {"timeRefs": [3]}, {"timeRefs": [2, 3, 4]}, {"timeRefs": [2, 2, 3]},
                       {"channel": "visit"}, {"task": "joint"}):
            with self.subTest(update=update):
                self.rejection("SCOPE_UNRESOLVED", _initial, entries, "가격투찰", binding=hint.model_copy(update=update))
        self.rejection("EVIDENCE_MISSING", _initial, entries, "가격투찰",
                       refs={k: v for k, v in entries.items() if k != BID_DEADLINE_LOCATION})
        self.rejection("SCOPE_UNRESOLVED", _initial, entries, "가격투찰", gaps={"문단 1"})

    def test_heading_context_does_not_cross_another_section_table_or_intervening_block(self):
        for entries in (
            {"1구역 본문 문단 1": "제안서 접수", "2구역 본문 문단 2": "일시 2028-07-21 14:00"},
            {"표 1 1행": "제안서 접수", "표 2 1행": "일시 2028-07-21 14:00"},
            {"문단 1": "제안서 접수", "문단 2": "개찰 일정", "문단 3": "일시 2028-07-21 14:00"},
        ):
            with self.subTest(entries=entries):
                self.rejection("EVIDENCE_MISSING", _initial, entries)

    def test_table_headers_and_multiple_deadlines_on_the_same_row(self):
        entries = {"표 3 1행": "제안서 제출 마감 | 입찰참가자격 등록 기한",
                   "표 3 2행": "2028-07-21 14:00 | 2028-07-19 15:00"}
        _initial(entries)
        _initial(entries, "자격 등록", "2028-07-19T15:00:00+09:00")
        self.rejection("VALUE_MISMATCH", _initial, entries, "자격 등록")
        entries = {"표 3 1행": "업무 | 시작 | 마감",
                   "표 3 2행": "제안서 접수 | 2028-07-21 09:00 | 2028-07-21 14:00"}
        _initial(entries)
        self.rejection("VALUE_MISMATCH", _initial, entries, due="2028-07-21T09:00:00+09:00")
        inline = {"1": "제안서 접수 시작 2028-07-21 09:00, 마감 2028-07-21 14:00"}
        _initial(inline)
        for source in (entries, inline):
            field, = filing_dates(source.items())
            self.assertEqual(field.start_at.isoformat(), "2028-07-21T09:00:00+09:00")

    def test_same_instant_different_channels_cannot_be_substituted_even_on_one_page(self):
        visit = "가격입찰서 방문 제출 마감 2028-07-21 14:00"
        electronic = "전자입찰 마감 2028-07-21 14:00"
        entries = {"1쪽": visit + "\n" + electronic}
        _initial(entries, "전자투찰", refs={"1쪽": electronic})
        self.rejection("SCOPE_UNRESOLVED", _initial, entries, "전자투찰", refs={"1쪽": visit})
        self.rejection("SCOPE_UNRESOLVED", _initial, entries, "수기 가격입찰서", refs={"1쪽": electronic})
        self.rejection("SCOPE_UNRESOLVED", _initial, entries, "수기 가격입찰서",
                       refs={"1쪽": "14:00\n" + electronic})

    def test_manual_copy_must_explicitly_reference_the_proposal(self):
        entries = {"1": "제안서 제출 시 공동수급협정서를 수기로도 제출하여야 함",
                   "2": "제안서 방문 제출 마감 2028-07-21 14:00",
                   "3": "전자 공동수급협정서 제출기한 2028-07-20 13:00"}
        title = "공동수급협정서 수기본"
        hint = DeadlineBinding(task="joint", channel="manual", role="end", scopeRefs=[1], timeRefs=[2])
        _initial(entries, title, binding=hint)
        _initial(entries, title)
        self.rejection("SCOPE_UNRESOLVED", _initial, entries, title, gaps={"1"})
        self.rejection("SCOPE_UNRESOLVED", _initial, entries, title, refs={"2": entries["2"]})
        self.rejection("SCOPE_UNRESOLVED", _initial, entries, "전자협정서 제출", refs={"2": entries["2"]})
        entries["1"] = "제안서와 협정서의 금액은 동일해야 한다."
        self.rejection("SCOPE_UNRESOLVED", _initial, entries, title)

    def test_one_hint_cannot_merge_two_different_obligations(self):
        entries = {"1": "제안서 제출 마감 2028-07-21 14:00", "2": "공동수급협정서 제출기한 2028-07-20 13:00"}
        hint = DeadlineBinding(task="proposal", channel="unspecified", role="end", scopeRefs=[1], timeRefs=[1])
        for binding in (hint, None):
            self.rejection("SCOPE_UNRESOLVED", _initial, entries, "제안서 및 협정서 제출", binding=binding)

    def test_explicit_times_conflict_but_distinct_channels_are_independent(self):
        e = {"1": "전자입찰 마감 2028-07-21 14:00",
             BID_DEADLINE_LOCATION: "입찰 마감일시 2028-07-21 14:00:01 (한국시간)"}
        self.rejection("SOURCE_CONFLICT", _initial, e, "전자투찰")
        e["1"] = "수기 가격입찰서 제출 마감 2028-07-21 14:00"
        _initial(e, "수기 가격입찰서")
        self.rejection("VALUE_MISMATCH", _initial, e, "수기 가격입찰서", "2028-07-21T14:00:01+09:00")

    def test_precision_start_and_timezone_are_preserved(self):
        field, = filing_dates([("1", "전자입찰 기간 2028-07-20T08:00:00Z ~ 2028-07-21T05:00:27Z")])
        self.assertEqual(field.precision, "second")
        self.assertEqual(field.start_at.isoformat(), "2028-07-20T17:00:00+09:00")
        self.assertEqual(field.value.isoformat(), "2028-07-21T14:00:27+09:00")
        day, = filing_dates([("1", "등록 서류 안내. 제안서 기한 2028년 7월 21일")])
        self.assertEqual(day.precision, "date")
        self.assertNotIsInstance(day.value, datetime)


class ChangedScheduleTests(unittest.TestCase):
    def setUp(self):
        before = {"문단 1": "전자입찰", "문단 2": "일시 : 2028년 7월 13일 09:00 ~ 2028년 7월 14일 14:00",
                  BID_DEADLINE_LOCATION: "입찰 마감일시 2028-07-14 14:00 (한국시간)",
                  "문단 4": "참가자격 등록은 2028-07-13 16:00까지",
                  "문단 5": "제안서 방문 접수 기한 2028-07-14 14:00"}
        after = {"문단 1": "전자입찰", "문단 2": "일시 : 2028년 7월 20일 09:00 ~ 2028년 7월 21일 14:00",
                 BID_DEADLINE_LOCATION: "입찰 마감일시 2028-07-21 14:00 (한국시간)",
                 "문단 4": "참가자격 등록은 2028-07-20 16:00까지", "문단 5": before["문단 5"]}
        self.excerpts = {(version, None, k): text for version, entries in (("a", before), ("b", after))
                         for k, text in entries.items()}
        old_refs, new_refs = [[_ref(version, k, text) for k, text in entries.items()]
                              for version, entries in (("a", before), ("b", after))]
        old_items = [_item("나라장터 가격투찰", "2028-07-14T14:00+09:00", old_refs[1:3]),
                     _item("참가자격 등록", "2028-07-13T16:00+09:00", old_refs[3:4], position=2),
                     _item("방문 제안서 제출", "2028-07-14T14:00+09:00", old_refs[4:], position=3)]
        keys = ["e-bid", "qualification", "visit"]
        old = [StoredChecklistItem(id=key, **i.model_dump()) for key, i in zip(keys, old_items)]
        self.docs = RevisionDocuments(fromVersionId="a", toVersionId="b", previous=_snapshot("a", before),
            current=_snapshot("b", after), attachments={"a": None, "b": None},
            previousChecklist=StoredChecklist(id="ready", noticeVersionId="a", status="READY", items=old))
        self.items = [_item("전자투찰", "2028-07-21T05:00Z", new_refs[:3], previousItemId=keys[0]),
                      _item("참가자격 등록", "2028-07-20T16:00+09:00", new_refs[3:4], position=2, previousItemId=keys[1]),
                      old_items[2].model_copy(update={"previousItemId": keys[2]})]
        self.changes = [RevisionChange(category="DEADLINE", kind="UPDATED", summary="기한 변경",
                            beforeEvidence=old_items[n].evidence, afterEvidence=self.items[n].evidence,
                            previousItemIds=[keys[n]], newItemPositions=[n + 1]) for n in range(2)]

    def check(self, reason=None):
        result = RevisionResult(fromVersionId="a", toVersionId="b", changes=self.changes,
                                checklistItems=self.items, submissionUnits=[])
        if reason is None:
            validate_notice_deadline_changes(result, self.docs, self.excerpts)
            return
        with self.assertRaises(ValidationIssue) as caught:
            validate_notice_deadline_changes(result, self.docs, self.excerpts)
        self.assertEqual(caught.exception.reason_code, "DEADLINE_" + reason)
        return caught.exception

    def test_aliases_and_unchanged_independent_visit(self):
        for name in ("전자투찰", "나라장터 가격투찰", "전자 가격입찰서", "제출 확인"):
            self.items[0].title = name
            self.check()
        self.items[2].dueAt = self.items[0].dueAt
        self.check("VALUE_MISMATCH")

    def test_link_missing_does_not_hide_other_impacts(self):
        self.changes[0].previousItemIds = []
        self.changes[0].newItemPositions = []
        self.changes.pop()
        err = self.check("LINK_MISSING")
        problems = {row["previousItemId"] for row in err.checks["items"] if row["reasonCode"]}
        self.assertEqual(problems, {"e-bid", "qualification"})
        self.assertEqual(err.position, 1)

    def test_virtual_new_row_cannot_hide_a_stale_carried_item(self):
        self.items[1].dueAt = self.docs.previousChecklist.items[1].dueAt
        self.items[1].evidence = self.docs.previousChecklist.items[1].evidence
        self.changes.pop()
        failed = self.check("LINK_MISSING")
        checks = {r["previousItemId"]: r for r in failed.checks["items"]}
        self.assertIsNone(checks["e-bid"]["reasonCode"])
        self.assertEqual(checks["qualification"]["checks"]["time"], False)

    def test_wrong_value_missing_value_and_wrong_reference_are_distinct(self):
        self.items[0].dueAt = self.docs.previousChecklist.items[0].dueAt
        self.check("VALUE_MISMATCH")
        self.items[0].dueAt = None
        self.check("VALUE_MISSING")
        self.changes[0].beforeEvidence = [self.changes[0].beforeEvidence[-1]]
        self.check("EVIDENCE_MISSING")

    def test_previous_start_is_rejected_only_in_a_live_schedule(self):
        self.items[0].criteria = "2028년 7월 13일 09:00부터 마감까지 투찰한다."
        self.check("VALUE_MISMATCH")
        self.items[0].criteria = "2028년 7월 20일 09:00부터 투찰한다. 과거 실적은 2028년 7월 13일 09:00부터 계산한다."
        self.check()
        self.items[0].submissionMethod = "7월 13일 09:00~7월 21일 14:00 전자입찰"
        self.check("VALUE_MISMATCH")

    def test_shared_record_for_direct_successors_records_every_pair_once(self):
        a, b = self.changes
        self.changes = [a.model_copy(update={"beforeEvidence": a.beforeEvidence + b.beforeEvidence,
            "afterEvidence": a.afterEvidence + b.afterEvidence, "previousItemIds": a.previousItemIds + b.previousItemIds,
            "newItemPositions": [1, 2]})]
        with patch("agent.revision_deadlines.capture_checks") as capture:
            self.check()
        checks = capture.call_args.args[0]["items"]
        self.assertEqual(sorted((r["previousItemId"], r["position"]) for r in checks),
                         [("e-bid", 1), ("qualification", 2), ("visit", 3)])

    def test_moved_start_with_unchanged_end_requires_explicit_period_citations(self):
        ref = self.items[0].evidence[1]
        ref.excerpt = ref.excerpt.replace("7월 20일", "7월 12일").replace("7월 21일", "7월 14일")
        official = self.items[0].evidence[-1]
        official.excerpt = official.excerpt.replace("-21 ", "-14 ")
        self.excerpts["b", None, "문단 2"] = ref.excerpt
        self.excerpts["b", None, BID_DEADLINE_LOCATION] = official.excerpt
        self.items[0].dueAt = self.docs.previousChecklist.items[0].dueAt
        self.check()
        self.changes[0].afterEvidence = [ref.model_copy(update={"excerpt": "2028년 7월 14일 14:00"}), official]
        self.check("EVIDENCE_MISSING")

    def test_explicit_channel_added_to_a_unique_schedule_still_requires_an_update(self):
        self.excerpts["b", None, "문단 4"] = "전자 참가자격 등록은 2028-07-20 16:00까지"
        self.items[1].evidence = self.docs.previousChecklist.items[1].evidence
        self.items[1].dueAt = self.docs.previousChecklist.items[1].dueAt
        self.changes.pop()
        self.check("LINK_MISSING")
