"""Load the original files for stored notice versions."""

import hashlib
from datetime import timedelta, timezone
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Annotated, Self
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile, is_zipfile

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from .analysis import Document, DocumentBlock, Snapshot
from .contracts import Identifier, InitialChecklistRequest, RevisionRequest, StoredChecklist
from .document_parser import DocumentParseError, parse_document


Sha256 = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
BID_DEADLINE_LOCATION = "공고 기본정보 · bid_deadline_at"
SEOUL_TIME = timezone(timedelta(hours=9))


class NoticeInputError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class NoticeFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Identifier
    file_name: Identifier
    storage_key: Identifier
    source_url: str | None = None
    content_sha256: Sha256 | None = None


class NoticeVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Identifier
    notice_number: Identifier
    version_number: int = Field(ge=1, strict=True)
    official_revision: Identifier | None
    bid_deadline_at: AwareDatetime | None = None
    body: NoticeFile
    attachments: list[NoticeFile]
    checklist: StoredChecklist | None = None

    @model_validator(mode="after")
    def unique_document_ids(self) -> Self:
        document_ids = {self.body.id, *(file.id for file in self.attachments)}
        if len(document_ids) != 1 + len(self.attachments):
            raise ValueError("한 공고 버전 안에 같은 문서 ID가 두 번 이상 등록되어 있습니다.")
        return self


class NoticeManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    versions: list[NoticeVersion]

    @model_validator(mode="after")
    def unique_version_ids(self) -> Self:
        ids = {version.id for version in self.versions}
        keys = {(version.notice_number, version.version_number) for version in self.versions}
        if len(ids) != len(self.versions) or len(keys) != len(self.versions):
            raise ValueError("공고 버전 ID 또는 공고별 저장 순번이 중복되어 있습니다.")
        return self


class InitialChecklistDocuments(BaseModel):
    noticeVersionId: Identifier
    current: Snapshot
    attachments: dict[str, str | None]
    duplicate_attachment_ids: dict[str, list[str]] = Field(default_factory=dict)


class RevisionDocuments(BaseModel):
    fromVersionId: Identifier
    toVersionId: Identifier
    previous: Snapshot
    current: Snapshot
    attachments: dict[str, str | None]
    duplicate_attachment_ids: dict[str, list[str]] = Field(default_factory=dict)
    previousChecklist: StoredChecklist | None = None

    @model_validator(mode="after")
    def match_previous_checklist(self) -> Self:
        checklist = self.previousChecklist
        if checklist is None:
            return self
        if checklist.noticeVersionId != self.fromVersionId:
            raise ValueError("이전 체크리스트는 비교 시작 버전의 체크리스트여야 합니다.")
        if len({item.id for item in checklist.items}) != len(checklist.items):
            raise ValueError("이전 체크리스트의 항목 ID가 중복되어 있습니다.")
        return self


def read_original(document_root: Path, file: NoticeFile) -> bytes:
    """Read a stored file within the configured root and verify its hash when present."""
    key = PurePosixPath(file.storage_key)
    if key.is_absolute() or not key.parts or ".." in key.parts or "\\" in file.storage_key or "\0" in file.storage_key:
        raise NoticeInputError("INVALID_DOCUMENT_STORAGE_KEY", f"{file.file_name}의 저장 키가 올바르지 않습니다.")

    try:
        root = document_root.resolve(strict=True)
        original = root.joinpath(*key.parts).resolve(strict=True)
        if not original.is_relative_to(root) or not original.is_file():
            raise NoticeInputError("INVALID_DOCUMENT_STORAGE_KEY", f"{file.file_name}의 저장 키가 올바르지 않습니다.")
        data = original.read_bytes()
    except FileNotFoundError as exc:
        raise NoticeInputError("DOCUMENT_NOT_FOUND", f"{file.file_name} 원문을 찾을 수 없습니다.") from exc
    except (OSError, RuntimeError) as exc:
        raise NoticeInputError("DOCUMENT_READ_FAILED", f"{file.file_name} 원문을 읽을 수 없습니다.") from exc

    if file.content_sha256 is not None and hashlib.sha256(data).hexdigest() != file.content_sha256.lower():
        raise NoticeInputError("DOCUMENT_HASH_MISMATCH", f"{file.file_name} 원문 해시가 등록된 값과 일치하지 않습니다.")
    return data


class OriginalFiles:
    """Remember only IDs and digests, scoped to one version or upload review."""

    def __init__(self, root: Path):
        self.root = root
        self.verified: dict[PurePosixPath, tuple[str, str]] = {}

    def digest(self, file: NoticeFile) -> str:
        return self.verified[PurePosixPath(file.storage_key)][1]

    def read(self, file: NoticeFile, document_id: str) -> tuple[str, bytes | None]:
        key = PurePosixPath(file.storage_key)
        if key in self.verified:
            primary_id, digest = self.verified[key]
            if file.content_sha256 and file.content_sha256.lower() != digest:
                raise NoticeInputError("DOCUMENT_HASH_MISMATCH", f"{file.file_name} 원문 해시가 등록된 값과 일치하지 않습니다.")
            return primary_id, None
        data = read_original(self.root, file)
        digest = file.content_sha256.lower() if file.content_sha256 else hashlib.sha256(data).hexdigest()
        self.verified[key] = (document_id, digest)
        return document_id, data


def inferred_file_name(file_name: str, data: bytes) -> str:
    """Use a recognized file signature for an opaque key or extensionless attachment."""
    if Path(file_name).suffix.lower() in {".docx", ".pdf"}:
        return file_name
    if data.startswith(b"%PDF-"):
        return f"{file_name}.pdf"
    if is_zipfile(BytesIO(data)):
        try:
            with ZipFile(BytesIO(data)) as archive:
                if "word/document.xml" in archive.namelist():
                    return f"{file_name}.docx"
        except BadZipFile:
            pass
    return file_name


def _load_version(
    version: NoticeVersion, document_root: Path, *, infer_body_format: bool = False
) -> tuple[Snapshot, dict[str, str | None], dict[str, list[str]]]:
    documents: list[Document] = []
    attachment_ids: dict[str, str | None] = {}
    # A single version can list its body again as an attachment. Keep its ID
    # for provenance, but never feed the same original to the model twice.
    originals = OriginalFiles(document_root)
    duplicates: dict[str, list[str]] = {}
    for file in (version.body, *version.attachments):
        document_id = f"{quote(version.id, safe='')}/{quote(file.id, safe='')}"
        attachment_ids[document_id] = None if file is version.body else file.id
        primary_id, data = originals.read(file, document_id)
        if data is None:
            duplicates.setdefault(primary_id, []).append(file.id)
            continue
        file_name = file.file_name
        if (infer_body_format and file is version.body) or not Path(file_name).suffix:
            file_name = inferred_file_name(file_name, data)
        try:
            blocks = parse_document(data, file_name, require_pdf_text_on_content_pages=True)
        except DocumentParseError as exc:
            raise NoticeInputError(exc.code, f"{file.file_name} 원문을 분석할 수 없습니다. {exc}") from exc
        if file is version.body and version.bid_deadline_at is not None:
            local = version.bid_deadline_at.astimezone(SEOUL_TIME)
            value = local.strftime("%Y-%m-%d %H:%M:%S" if local.second else "%Y-%m-%d %H:%M")
            blocks.append(DocumentBlock(locator=BID_DEADLINE_LOCATION, text=f"입찰 마감일시 {value} (한국시간)"))
        documents.append(Document(document_id=document_id, name=file_name, source_url=file.source_url, blocks=blocks))
    snapshot = Snapshot(notice_number=version.notice_number, revision=version.official_revision, documents=documents)
    return snapshot, attachment_ids, duplicates


def _read_manifest(manifest_file: Path) -> dict[str, NoticeVersion]:
    try:
        manifest = NoticeManifest.model_validate_json(manifest_file.read_bytes())
    except FileNotFoundError as exc:
        raise NoticeInputError("NOTICE_MANIFEST_NOT_FOUND", "로컬 공고 목록을 찾을 수 없습니다.") from exc
    except OSError as exc:
        raise NoticeInputError("NOTICE_MANIFEST_READ_FAILED", "로컬 공고 목록을 읽을 수 없습니다.") from exc
    except ValidationError as exc:
        raise NoticeInputError("INVALID_NOTICE_MANIFEST", "로컬 공고 목록의 형식 또는 식별자가 올바르지 않습니다.") from exc

    return {version.id: version for version in manifest.versions}


def load_initial_checklist_documents(
    request: InitialChecklistRequest, *, manifest_path: str | Path, document_root: str | Path | None = None
) -> InitialChecklistDocuments:
    manifest_file = Path(manifest_path)
    version = _read_manifest(manifest_file).get(request.noticeVersionId)
    if version is None:
        raise NoticeInputError("NOTICE_VERSION_NOT_FOUND", "요청한 공고 버전을 찾을 수 없습니다.")

    root = Path(document_root) if document_root is not None else manifest_file.parent
    return load_initial_version(version, root)


def load_initial_version(
    version: NoticeVersion, document_root: Path, *, infer_body_format: bool = False
) -> InitialChecklistDocuments:
    snapshot, attachment_ids, duplicates = _load_version(version, document_root, infer_body_format=infer_body_format)
    return InitialChecklistDocuments(
        noticeVersionId=version.id, current=snapshot, attachments=attachment_ids, duplicate_attachment_ids=duplicates,
    )


def load_revision_documents(
    request: RevisionRequest, *, manifest_path: str | Path, document_root: str | Path | None = None
) -> RevisionDocuments:
    manifest_file = Path(manifest_path)
    by_id = _read_manifest(manifest_file)
    previous = by_id.get(request.fromVersionId)
    current = by_id.get(request.toVersionId)
    if previous is None or current is None:
        raise NoticeInputError("NOTICE_VERSION_NOT_FOUND", "요청한 공고 버전을 찾을 수 없습니다.")

    root = Path(document_root) if document_root is not None else manifest_file.parent
    return load_revision_versions(previous, current, root)


def load_revision_versions(
    previous: NoticeVersion, current: NoticeVersion, document_root: Path, *, infer_body_format: bool = False
) -> RevisionDocuments:
    if previous.notice_number != current.notice_number or previous.version_number + 1 != current.version_number:
        raise NoticeInputError("NON_CONSECUTIVE_NOTICE_VERSIONS", "동일한 공고의 연속된 두 저장 버전이 필요합니다.")

    previous_snapshot, previous_attachments, previous_duplicates = _load_version(
        previous, document_root, infer_body_format=infer_body_format,
    )
    current_snapshot, current_attachments, current_duplicates = _load_version(
        current, document_root, infer_body_format=infer_body_format,
    )
    prior = previous.checklist
    try:
        return RevisionDocuments(
            fromVersionId=previous.id,
            toVersionId=current.id,
            previous=previous_snapshot,
            current=current_snapshot,
            attachments=previous_attachments | current_attachments,
            duplicate_attachment_ids=previous_duplicates | current_duplicates,
            previousChecklist=prior if prior is not None and prior.status == "READY" else None,
        )
    except ValidationError as exc:
        raise NoticeInputError("INVALID_PREVIOUS_CHECKLIST", "이전 기준 체크리스트의 버전 또는 항목 ID가 올바르지 않습니다.") from exc
