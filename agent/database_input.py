"""Resolve Spring analysis IDs through read-only MySQL views and shared originals."""

import json
import os
import re
from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .contracts import DocumentReviewRequest, InitialChecklistRequest, RevisionRequest, StoredChecklist, StoredChecklistItem
from .notice_loader import (
    InitialChecklistDocuments,
    NoticeFile,
    NoticeInputError,
    NoticeVersion,
    RevisionDocuments,
    load_initial_version,
    load_revision_versions,
)
from .review_loader import ReviewInput, ReviewInputError, ReviewSource, load_pinned_review


VERSION = """
    SELECT notice_version_id, notice_number, version_number, official_revision, body_storage_key, body_source_url,
           bid_deadline_at
    FROM ai_notice_versions_v1 WHERE notice_version_id = %s
"""
ATTACHMENTS = """
    SELECT attachment_id, file_name, storage_key, content_sha256, source_url
    FROM ai_notice_attachments_v1 WHERE notice_version_id = %s ORDER BY attachment_id
"""
READY_CHECKLIST_FOR_VERSION = """
    SELECT checklist_id, notice_version_id, status
    FROM ai_checklists_v1 WHERE notice_version_id = %s AND status = 'READY'
"""
CHECKLIST = """
    SELECT checklist_id, notice_version_id, status
    FROM ai_checklists_v1 WHERE checklist_id = %s
"""
CHECKLIST_ITEMS = """
    SELECT checklist_item_id, title, applicability, required_documents, criteria, due_at,
           submission_method, evidence, `position`, previous_item_id
    FROM ai_checklist_items_v1 WHERE checklist_id = %s ORDER BY `position`, checklist_item_id
"""
REVIEW = "SELECT review_id, checklist_id FROM ai_reviews_v1 WHERE review_id = %s"
REVIEW_DOCUMENTS = """
    SELECT document_id, file_name, storage_key
    FROM ai_review_documents_v1 WHERE review_id = %s ORDER BY document_id
"""
PREVIOUS_NOTICE_SOURCES = """
    SELECT prev.notice_version_id, a.attachment_id
    FROM ai_notice_versions_v1 pinned
    JOIN ai_notice_versions_v1 prev
      ON prev.notice_number = pinned.notice_number AND prev.version_number = pinned.version_number - 1
    LEFT JOIN ai_notice_attachments_v1 a ON a.notice_version_id = prev.notice_version_id
    WHERE pinned.notice_version_id = %s
"""
BIGINT_MAX = 9_223_372_036_854_775_807
TRANSIENT_MYSQL_ERRORS = {1040, 1053, 1205, 1213, 2002, 2003, 2006, 2013, 2055}


class DatabaseInputError(ValueError):
    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def _database_id(value: object) -> int:
    if type(value) is int:
        identity = value
    elif isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        identity = int(value)
    else:
        raise ValueError("Expected a decimal database ID.")
    if not 0 < identity <= BIGINT_MAX:
        raise ValueError("Database ID is outside the BIGINT range.")
    return identity


def _request_id(value: str) -> int:
    try:
        return _database_id(value)
    except ValueError as exc:
        raise DatabaseInputError("INVALID_ANALYSIS_INPUT", "분석 대상 ID는 양의 BIGINT 문자열이어야 합니다.") from exc


def _wire_id(value: object) -> str:
    return str(_database_id(value))


def _optional_id(value: object) -> str | None:
    return _wire_id(value) if value is not None else None


def _json_list(value: object) -> list:
    if isinstance(value, (str, bytes, bytearray)):
        value = json.loads(value)
    if not isinstance(value, list):
        raise ValueError("Expected a DB JSON array.")
    return value


def _utc_due(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(parsed, datetime):
        raise ValueError("Expected a DB datetime.")
    return parsed.replace(tzinfo=timezone.utc) if parsed.utcoffset() is None else parsed


def _rows(cursor, statement: str, identity: int) -> list[dict]:
    cursor.execute(statement, (identity,))
    return list(cursor.fetchall())


def _row(cursor, statement: str, identity: int) -> dict | None:
    rows = _rows(cursor, statement, identity)
    if len(rows) > 1:
        raise DatabaseInputError("INVALID_DATABASE_INPUT", "분석 입력 뷰에 같은 ID의 행이 중복되어 있습니다.")
    return rows[0] if rows else None


def _stored_item(row: dict) -> StoredChecklistItem:
    evidence = [
        {**ref, "noticeVersionId": _wire_id(ref["noticeVersionId"]), "attachmentId": _optional_id(ref["attachmentId"])}
        for ref in _json_list(row["evidence"])
    ]
    return StoredChecklistItem(
        id=_wire_id(row["checklist_item_id"]), title=row["title"], applicability=row["applicability"],
        requiredDocuments=_json_list(row["required_documents"]), criteria=row["criteria"],
        dueAt=_utc_due(row["due_at"]), submissionMethod=row["submission_method"], evidence=evidence,
        position=row["position"], previousItemId=_optional_id(row["previous_item_id"]),
    )


def _stored_checklist(cursor, row: dict) -> StoredChecklist:
    identity = _database_id(row["checklist_id"])
    items = _rows(cursor, CHECKLIST_ITEMS, identity) if row["status"] == "READY" else []
    return StoredChecklist(
        id=str(identity), noticeVersionId=_wire_id(row["notice_version_id"]), status=row["status"],
        items=[_stored_item(item) for item in items],
    )


def _previous_notice_sources(cursor, checklist: StoredChecklist) -> frozenset[tuple[str, str | None]]:
    """Verify sources omitted from a partial amendment against the pinned version's predecessor."""
    if not any(
        ref.noticeVersionId != checklist.noticeVersionId
        for item in checklist.items if item.previousItemId is None for ref in item.evidence
    ):
        return frozenset()
    rows = _rows(cursor, PREVIOUS_NOTICE_SOURCES, _database_id(checklist.noticeVersionId))
    versions = {_wire_id(row["notice_version_id"]) for row in rows}
    if len(versions) != 1:
        return frozenset()
    version, = versions
    attachments = {None, *(_optional_id(row["attachment_id"]) for row in rows)}
    return frozenset((version, attachment) for attachment in attachments)


def _file(row: dict, identity_column: str) -> NoticeFile:
    return NoticeFile(
        id=_wire_id(row[identity_column]), file_name=row["file_name"], storage_key=row["storage_key"],
        source_url=row.get("source_url"), content_sha256=row.get("content_sha256"),
    )


def _notice_version(cursor, identity: int) -> NoticeVersion:
    row = _row(cursor, VERSION, identity)
    if row is None:
        raise NoticeInputError("NOTICE_VERSION_NOT_FOUND", "요청한 공고 버전을 찾을 수 없습니다.")
    storage_key = row["body_storage_key"]
    return NoticeVersion(
        id=_wire_id(row["notice_version_id"]), notice_number=row["notice_number"], version_number=row["version_number"],
        official_revision=row["official_revision"],
        bid_deadline_at=_utc_due(row["bid_deadline_at"]),
        body=NoticeFile(id="body", file_name=PurePosixPath(storage_key).name or "공고 본문",
                        storage_key=storage_key, source_url=row["body_source_url"]),
        attachments=[_file(item, "attachment_id") for item in _rows(cursor, ATTACHMENTS, identity)],
    )


class MySQLInputSource:
    def __init__(
        self, connect: Callable, *, document_root: str | Path, database_errors: tuple[type[Exception], ...] = (OSError,)
    ) -> None:
        self.connect = connect
        self.document_root = Path(document_root)
        self.database_errors = database_errors

    @contextmanager
    def _read(self):
        try:
            with closing(self.connect()) as connection, closing(connection.cursor()) as cursor:
                yield cursor
        except self.database_errors as exc:
            mysql_code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
            retryable = isinstance(exc, OSError) or mysql_code in TRANSIENT_MYSQL_ERRORS
            raise DatabaseInputError(
                "DATABASE_INPUT_UNAVAILABLE" if retryable else "DATABASE_INPUT_READ_FAILED",
                "공유 DB에서 분석 입력을 읽을 수 없습니다.", retryable=retryable,
            ) from exc
        except (NoticeInputError, ReviewInputError, DatabaseInputError):
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise DatabaseInputError("INVALID_DATABASE_INPUT", "공유 DB의 분석 입력 형식이 올바르지 않습니다.") from exc

    def load_initial_checklist(self, request: InitialChecklistRequest) -> InitialChecklistDocuments:
        identity = _request_id(request.noticeVersionId)
        with self._read() as cursor:
            version = _notice_version(cursor, identity)
        return load_initial_version(version, self.document_root, infer_body_format=True)

    def load_revision(self, request: RevisionRequest) -> RevisionDocuments:
        previous_id = _request_id(request.fromVersionId)
        current_id = _request_id(request.toVersionId)
        with self._read() as cursor:
            previous = _notice_version(cursor, previous_id)
            current = _notice_version(cursor, current_id)
            ready = _row(cursor, READY_CHECKLIST_FOR_VERSION, previous_id)
            if ready is not None:
                previous = previous.model_copy(update={"checklist": _stored_checklist(cursor, ready)})
        return load_revision_versions(previous, current, self.document_root, infer_body_format=True)

    def load_review(self, request: DocumentReviewRequest) -> ReviewInput:
        identity = _request_id(request.reviewId)
        with self._read() as cursor:
            review = _row(cursor, REVIEW, identity)
            if review is None:
                raise ReviewInputError("REVIEW_NOT_FOUND", "요청한 검토를 찾을 수 없습니다.")
            checklist = _row(cursor, CHECKLIST, _database_id(review["checklist_id"]))
            if checklist is None or checklist["status"] != "READY":
                raise ReviewInputError("REVIEW_CHECKLIST_NOT_READY", "기준 체크리스트가 아직 준비되지 않았습니다.")
            source = ReviewSource(
                id=_wire_id(review["review_id"]), checklist=_stored_checklist(cursor, checklist),
                documents=[_file(item, "document_id") for item in _rows(cursor, REVIEW_DOCUMENTS, identity)],
            )
            previous_sources = _previous_notice_sources(cursor, source.checklist)
        return load_pinned_review(source, self.document_root, verified_previous_sources=previous_sources)


def configured_mysql_source() -> MySQLInputSource:
    names = ("BIDPATCH_MYSQL_HOST", "BIDPATCH_MYSQL_DATABASE", "BIDPATCH_MYSQL_USER", "BIDPATCH_DOCUMENT_ROOT")
    values = {name: os.environ.get(name) for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise DatabaseInputError("INPUT_SOURCE_NOT_CONFIGURED", f"MySQL 분석 입력에 필요한 설정이 없습니다 ({', '.join(missing)}).")
    try:
        port = int(os.environ.get("BIDPATCH_MYSQL_PORT", "3306"))
        if not 0 < port <= 65_535:
            raise ValueError("Invalid port.")
    except ValueError as exc:
        raise DatabaseInputError("INPUT_SOURCE_NOT_CONFIGURED", "BIDPATCH_MYSQL_PORT가 올바르지 않습니다.") from exc
    try:
        import pymysql
        from pymysql.cursors import DictCursor
    except ImportError as exc:
        raise DatabaseInputError("INPUT_SOURCE_NOT_CONFIGURED", "MySQL 분석 입력을 사용하려면 Agent 의존성을 설치해 주세요.") from exc

    def connect():
        return pymysql.connect(
            host=values["BIDPATCH_MYSQL_HOST"], port=port, database=values["BIDPATCH_MYSQL_DATABASE"],
            user=values["BIDPATCH_MYSQL_USER"], password=os.environ.get("BIDPATCH_MYSQL_PASSWORD", ""),
            charset="utf8mb4", cursorclass=DictCursor, autocommit=False,
            init_command="SET SESSION time_zone = '+00:00', transaction_isolation = 'REPEATABLE-READ'",
            connect_timeout=5, read_timeout=10, write_timeout=10,
        )

    return MySQLInputSource(connect, document_root=values["BIDPATCH_DOCUMENT_ROOT"], database_errors=(pymysql.MySQLError, OSError))
