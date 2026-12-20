"""Validation diagnostics shared by the analyzers and the offline QA runner."""

from collections.abc import Iterable

from pydantic import ValidationError


REASON_CODES = frozenset("""
    PARTIAL_DOCUMENT INLINE_GAP EVIDENCE_CONFLICT EMPTY_EVIDENCE UNKNOWN_BLOCK WRONG_SOURCE
    STORED_QUOTE_CHANGED QUOTE_MISMATCH DUPLICATE_QUOTE CONTEXT_LIMIT INVALID_RESPONSE
    TARGET_MISMATCH OUTSIDE_CANDIDATES SOURCE_MISMATCH READ_INCOMPLETE PREVIOUS_ITEM_UNREAD
    DEADLINE_SCOPE_UNRESOLVED DEADLINE_VALUE_MISMATCH DEADLINE_VALUE_MISSING
    DEADLINE_LINK_MISSING DEADLINE_EVIDENCE_MISSING DEADLINE_SOURCE_CONFLICT
    PREVIOUS_ITEM_OMITTED DUPLICATE_DISPOSITION CARRIED_EVIDENCE_CHANGED CHANGE_LINK_MISSING
    NOTICE_COVERAGE VALIDATION_FAILED
""".split())

READ_POLICY = "ALL_DECISIVE_V2"


def requires_full_read(statuses: Iterable[str]) -> bool:
    return any(status in {"MISSING", "NEEDS_UPDATE", "SATISFIED"} for status in statuses)


class NoticeCoverageError(ValueError):
    """A link, explicit version or deadline conflicts with the supplied evidence."""


class ValidationIssue(NoticeCoverageError):
    """Keep the validator's message private. Only bounded metadata is public."""

    def __init__(self, reason_code: str, korean_message: str, *, position: int | None = None,
                 index: int | None = None, checks: dict | None = None) -> None:
        super().__init__(korean_message)
        self.reason_code = reason_code
        self.position = position
        self.index = index
        self.checks = checks


def diagnostics(exc: BaseException) -> dict:
    """Never emit exception text, model values, source IDs or per-item checks."""
    if isinstance(exc, ValidationIssue):
        reason = exc.reason_code
        if not isinstance(reason, str) or reason not in REASON_CODES:
            reason = "VALIDATION_FAILED"
        fields = {"reasonCode": reason}
        for key, value in (("position", exc.position), ("index", exc.index)):
            if type(value) is int and 0 <= value < 2**53:
                fields[key] = value
        return fields
    if isinstance(exc, NoticeCoverageError):
        return {"reasonCode": "NOTICE_COVERAGE"}
    if isinstance(exc, ValidationError):
        return {"reasonCode": "INVALID_RESPONSE"}
    if isinstance(exc, ValueError):
        return {"reasonCode": "VALIDATION_FAILED"}
    return {}


def public_detail(exc: NoticeCoverageError) -> str:
    """Render only curated explanations, never interpolating a draft or exception."""
    reason = diagnostics(exc)["reasonCode"]
    return {
        "CHANGE_LINK_MISSING": "변경과 연결할 체크리스트 항목이 누락되었거나 잘못 연결되어 재검토가 필요합니다.",
        "DEADLINE_LINK_MISSING": "변경된 마감이 이전 요건과 연결되지 않아 최신 체크리스트를 확정하지 못했습니다.",
        "DEADLINE_VALUE_MISMATCH": "제출 기한이 공고의 마감 일시와 일치하지 않습니다.",
        "DEADLINE_VALUE_MISSING": "확인된 변경 기한이 최신 체크리스트에서 누락되었습니다.",
        "DEADLINE_SCOPE_UNRESOLVED": "제출 기한이 적용되는 업무를 확인하지 못했습니다.",
        "DEADLINE_EVIDENCE_MISSING": "제출 기한을 뒷받침하는 공고 근거가 부족합니다.",
        "DEADLINE_SOURCE_CONFLICT": "동일한 업무의 제출 기한이 자료마다 다릅니다.",
        "READ_INCOMPLETE": "지정된 자료를 모두 읽지 않아 분석을 확정하지 못했습니다.",
        "PREVIOUS_ITEM_UNREAD": "이전 체크리스트에 확인하지 않은 요건이 있습니다.",
        "QUOTE_MISMATCH": "인용한 근거가 원문과 일치하지 않습니다.",
        "SOURCE_MISMATCH": "분석 결과가 요청한 자료와 일치하지 않습니다.",
    }.get(reason, "분석 결과의 요건과 근거를 다시 확인해야 합니다.")
