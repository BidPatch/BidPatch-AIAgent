"""Read-only Deep Agents analysis of a versioned notice pair."""

from __future__ import annotations

import json
import os
from collections.abc import KeysView
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from .citations import number_boundary
from .prompts import SYSTEM_PROMPT, build_request_prompt
from .validation import ValidationIssue


Source = Literal["previous", "current", "submission"]
DEFAULT_MODEL = "gpt-6.2-astra"
MAX_BLOCK_CHARS = 4_000
# Keep each tool response below Deep Agents' large-result offload threshold.
MAX_PAGE_BLOCKS_JSON_CHARS = 32_000
MAX_BLOCKS_PER_PAGE = 30


def configured_page_blocks(value: int | None = None) -> int:
    """Freeze the selection on reader construction, including for local replay."""
    if value is None:
        if "CP9_HOSPITAL_PAGING" in os.environ:
            raise ValueError("CP9_HOSPITAL_PAGING을 제거하고 대용량 조회에는 BIDPATCH_PAGE_BLOCKS=200을 설정하세요.")
        setting = os.environ.get("BIDPATCH_PAGE_BLOCKS", str(MAX_BLOCKS_PER_PAGE))
        value = {"30": 30, "200": 200}.get(setting)
    if type(value) is not int or value not in (30, 200):
        raise ValueError("BIDPATCH_PAGE_BLOCKS에는 30 또는 200만 사용할 수 있습니다.")
    return value


class DocumentBlock(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    locator: str = Field(min_length=1)
    text: str = Field(min_length=1)
    # Internal extraction warning. Do not present it as evidence in tool text.
    has_unreadable_content: bool = Field(default=False, exclude=True)
    _has_inline_gap: bool = PrivateAttr(default=False)
    _origin: tuple[str, str, int] | None = PrivateAttr(default=None)
    _previous_locator: str | None = PrivateAttr(default=None)

    @property
    def previous_locator(self) -> str | None:
        """Old parser coordinate for an explicit migration, never an alias."""
        return self._previous_locator

    def record_previous_locator(self, location: str) -> None:
        self._previous_locator = location

    @property
    def original_locator(self) -> str:
        return self._origin[0] if self._origin else self.locator

    @property
    def original_text(self) -> str:
        return self._origin[1] if self._origin else self.text

    @property
    def start_offset(self) -> int:
        return self._origin[2] if self._origin else 0

    @property
    def end_offset(self) -> int:
        return self.start_offset + len(self.text)

    def slice(self, locator: str, start: int, end: int) -> Self:
        block = self.model_copy(update={"locator": locator, "text": self.text[start:end]})
        block._origin = (self.original_locator, self.original_text, self.start_offset + start)
        return block

    @property
    def has_inline_gap(self) -> bool:
        return self._has_inline_gap

    def mark_inline_gap(self) -> None:
        self.has_unreadable_content = True
        self._has_inline_gap = True

    def tool_payload(self) -> dict:
        """Warn about interrupted text separately from the quotable source and public API."""
        payload = self.model_dump()
        if self.has_inline_gap:
            payload["partial"] = True
        return payload


class Document(BaseModel):
    document_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    source_url: str | None = None
    blocks: list[DocumentBlock] = Field(min_length=1)
    _storage_key: str | None = PrivateAttr(default=None)
    _content_sha256: str | None = PrivateAttr(default=None)

    def pin_source(self, storage_key: str, content_sha256: str) -> Self:
        self._storage_key = storage_key
        self._content_sha256 = content_sha256
        return self

    @property
    def storage_key(self) -> str | None:
        return self._storage_key

    @property
    def content_sha256(self) -> str | None:
        return self._content_sha256

    @property
    def has_unreadable_content(self) -> bool:
        return any(block.has_unreadable_content for block in self.blocks)

    @model_validator(mode="after")
    def unique_locations(self) -> Self:
        if len({block.locator for block in self.blocks}) != len(self.blocks):
            raise ValueError("한 문서 안에서 원문 위치는 고유해야 합니다.")
        return self


def prepare_document_for_reading(document: Document) -> Document:
    reserved_locators = {block.locator for block in document.blocks}
    blocks = []
    for block in document.blocks:
        if len(block.text) <= MAX_BLOCK_CHARS:
            blocks.append(block)
            continue

        start = 0
        part = 1
        while start < len(block.text):
            end = min(start + MAX_BLOCK_CHARS, len(block.text))
            if end < len(block.text):
                boundary_start = start + MAX_BLOCK_CHARS // 2
                word_boundary = max(
                    block.text.rfind(" ", boundary_start, end),
                    block.text.rfind("\n", boundary_start, end),
                )
                if word_boundary != -1:
                    end = word_boundary + 1
                else:
                    # Avoid clipping quantities, times and versions even when
                    # the preceding paragraph has no whitespace.
                    for cut in range(end, boundary_start - 1, -1):
                        if number_boundary(block.text, cut):
                            end = cut
                            break
            if not block.text[start:end].strip():
                start = end
                continue

            locator = f"{block.locator} · 구간 {part}"
            while locator in reserved_locators:
                locator += " · 분할"
            reserved_locators.add(locator)
            blocks.append(block.slice(locator, start, end))
            start = end
            part += 1

    return document.model_copy(update={"blocks": blocks})


def read_document_page(
    blocks: list[DocumentBlock], start_block: int, document_number: int,
    *, page_blocks: int | None = None, metadata: dict | None = None,
) -> tuple[list[dict], int | None]:
    """Number prepared blocks, independently of tool call order or page boundaries."""
    page_blocks = configured_page_blocks(page_blocks)
    if type(start_block) is not int or not 1 <= start_block <= len(blocks):
        raise ValueError("문서의 읽기 시작 위치를 확인해 주세요.")
    page = []
    # Reserve the complete response envelope, including the longest possible cursor.
    json_chars = len(json.dumps({**(metadata or {}), "blocks": [], "next_block": None}, ensure_ascii=False))
    json_chars += max(0, len(str(len(blocks))) - len("null"))
    start = start_block - 1
    for index, block in enumerate(blocks[start : start + page_blocks], start_block):
        payload = {"blockId": f"B{document_number}.{index}", **block.tool_payload()}
        block_chars = len(json.dumps(payload, ensure_ascii=False)) + (2 if page else 0)
        if json_chars + block_chars > MAX_PAGE_BLOCKS_JSON_CHARS:
            break
        page.append(payload)
        json_chars += block_chars

    if not page:
        raise ValidationIssue("CONTEXT_LIMIT", "문서 위치와 본문을 도구 응답에 담을 수 없습니다.",
                              position=start_block)
    stop = start + len(page)
    return page, stop + 1 if stop < len(blocks) else None


def page_starts(document: Document, number: int, page_blocks: int, metadata: dict) -> list[int]:
    starts = []
    cursor = 1
    while cursor is not None:
        starts.append(cursor)
        _, cursor = read_document_page(document.blocks, cursor, number, page_blocks=page_blocks, metadata=metadata)
    return starts


class Snapshot(BaseModel):
    notice_number: str = Field(min_length=1)
    revision: str | None = Field(min_length=1)
    documents: list[Document] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_document_ids(self) -> Self:
        if len({document.document_id for document in self.documents}) != len(self.documents):
            raise ValueError("한 차수 안에서 문서 ID는 고유해야 합니다.")
        return self


class AnalysisRequest(BaseModel):
    previous: Snapshot
    current: Snapshot
    submission: Snapshot | None = None


class Evidence(BaseModel):
    source: Source
    document_id: str
    locator: str


class Change(BaseModel):
    category: Literal["deadline", "technical_requirement", "submission", "other"]
    title: str
    before: str | None
    after: str | None
    action: str
    status: Literal["inform", "check_required", "revision_required", "already_included"]
    notice_evidence: list[Evidence] = Field(min_length=1)
    submission_evidence: list[Evidence]


class AnalysisResult(BaseModel):
    summary: str
    changes: list[Change]
    pending_checks: list[str]


class DocumentReader:
    def __init__(self, request: AnalysisRequest | dict[Source, Snapshot | None], *, page_blocks: int | None = None) -> None:
        self.page_blocks = configured_page_blocks(page_blocks)
        self.documents: dict[tuple[Source, str], Document] = {}
        snapshots: dict[Source, Snapshot | None] = request if isinstance(request, dict) else {
            "previous": request.previous,
            "current": request.current,
            "submission": request.submission,
        }
        for source, snapshot in snapshots.items():
            if snapshot is not None:
                for document in snapshot.documents:
                    self.documents[source, document.document_id] = prepare_document_for_reading(document)
        self._numbers = {key: number for number, key in enumerate(self.documents, 1)}
        self.read_text: dict[tuple[Source, str, str], str] = {}
        self.read_details: dict[tuple[Source, str, str], DocumentBlock] = {}
        self.read_blocks: dict[str, tuple[Source, str, str]] = {}

    @classmethod
    def for_current(cls, snapshot: Snapshot, *, page_blocks: int | None = None) -> Self:
        return cls({"current": snapshot}, page_blocks=page_blocks)

    @property
    def read_locations(self) -> KeysView[tuple[Source, str, str]]:
        return self.read_text.keys()

    @property
    def all_blocks_read(self) -> bool:
        return len(self.read_text) == sum(len(document.blocks) for document in self.documents.values())

    def list_documents(self) -> list[dict]:
        """문서 목록을 확인한다. page_starts의 각 위치부터 읽는다. partial이면 증빙 부재를 단정하지 않는다."""
        return [
            {
                "source": source,
                "document_id": document_id,
                "name": document.name,
                "block_count": len(document.blocks),
                "page_starts": page_starts(document, self._numbers[source, document_id], self.page_blocks,
                                          self._metadata(source, document)),
                **({"partial": True} if document.has_unreadable_content else {}),
            }
            for (source, document_id), document in self.documents.items()
        ]

    @staticmethod
    def _metadata(source: Source, document: Document) -> dict:
        return {"source": source, "document_id": document.document_id, "name": document.name,
                "source_url": document.source_url}

    def read_document(self, source: Source, document_id: str, start_block: int = 1) -> dict:
        """본문과 근거 위치를 읽는다. start_block은 1부터 시작한다. partial 구간은 연결해 인용하지 않는다."""
        document = self.documents.get((source, document_id))
        if document is None or type(start_block) is not int or not 1 <= start_block <= len(document.blocks):
            return {"error": "문서 목록에서 문서 ID와 읽기 시작 위치를 확인해 주세요."}
        metadata = self._metadata(source, document)
        blocks, next_block = read_document_page(
            document.blocks, start_block, self._numbers[source, document_id],
            page_blocks=self.page_blocks, metadata=metadata,
        )
        for index, block in enumerate(blocks, start_block - 1):
            key = (source, document_id, block["locator"])
            self.read_blocks[block["blockId"]] = key
            self.read_text[key] = block["text"]
            self.read_details[key] = document.blocks[index]
        return {**metadata, "blocks": blocks, "next_block": next_block}

    def validate_evidence(self, result: AnalysisResult) -> None:
        if not {"previous", "current"} <= {source for source, _, _ in self.read_locations}:
            raise ValueError("이전 공고와 정정 공고의 원문을 모두 읽어야 합니다.")
        for change in result.changes:
            if any(ref.source == "submission" for ref in change.notice_evidence):
                raise ValueError("공고 변경 근거에는 이전 공고 또는 정정 공고를 인용해야 합니다.")
            if any(ref.source != "submission" for ref in change.submission_evidence):
                raise ValueError("제출본 근거는 실제 연결된 제출본에서 인용해야 합니다.")
            if change.status in {"revision_required", "already_included"} and not change.submission_evidence:
                raise ValueError("제출본 반영 상태를 판단하려면 제출본의 근거가 필요합니다.")
            for ref in change.notice_evidence + change.submission_evidence:
                if (ref.source, ref.document_id, ref.locator) not in self.read_locations:
                    raise ValueError(f"에이전트가 읽지 않은 근거입니다. {ref.document_id} {ref.locator}")


def analyze(request: AnalysisRequest, model_name: str = DEFAULT_MODEL) -> AnalysisResult:
    """Run one analysis using the OpenAI key from the process environment."""
    if not os.environ.get("OPENAI_API_KEY"):
        raise ValueError("OPENAI_API_KEY 환경변수를 설정해 주세요.")

    from deepagents import GeneralPurposeSubagentProfile, HarnessProfile, create_deep_agent, register_harness_profile
    from langchain_openai import ChatOpenAI

    register_harness_profile(
        f"openai:{model_name}",
        HarnessProfile(
            general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
            excluded_tools=frozenset({"ls", "glob", "grep", "read_file", "write_file", "edit_file", "execute"}),
        ),
    )
    reader = DocumentReader(request)
    agent = create_deep_agent(
        model=ChatOpenAI(model=model_name, use_responses_api=True, store=False),
        tools=[reader.list_documents, reader.read_document],
        system_prompt=SYSTEM_PROMPT,
        response_format=AnalysisResult,
    )
    result = agent.invoke({"messages": [{"role": "user", "content": build_request_prompt(request)}]})
    structured = result.get("structured_response")
    if structured is None:
        raise ValueError("에이전트의 체크리스트 응답을 받을 수 없습니다.")
    analysis = AnalysisResult.model_validate(structured)
    reader.validate_evidence(analysis)
    return analysis
