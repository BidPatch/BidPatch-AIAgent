"""Read-only Deep Agents analysis of a versioned notice pair."""

from __future__ import annotations

import os
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .prompts import SYSTEM_PROMPT, build_request_prompt


Source = Literal["previous", "current", "submission"]
DEFAULT_MODEL = "gpt-6.2-astra"


class DocumentBlock(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    locator: str = Field(min_length=1)
    text: str = Field(min_length=1)


class Document(BaseModel):
    document_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    source_url: str | None = None
    blocks: list[DocumentBlock] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_locations(self) -> Self:
        if len({block.locator for block in self.blocks}) != len(self.blocks):
            raise ValueError("한 문서 안에서 원문 위치는 고유해야 합니다.")
        return self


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
    def __init__(self, request: AnalysisRequest) -> None:
        self.documents: dict[tuple[Source, str], Document] = {}
        snapshots: dict[Source, Snapshot | None] = {
            "previous": request.previous,
            "current": request.current,
            "submission": request.submission,
        }
        for source, snapshot in snapshots.items():
            if snapshot is not None:
                for document in snapshot.documents:
                    self.documents[source, document.document_id] = document
        self.read_locations: set[tuple[Source, str, str]] = set()

    def list_documents(self) -> list[dict]:
        """이 분석에 포함된 이전 공고, 정정 공고, 제출본의 문서 목록을 확인한다."""
        return [
            {
                "source": source,
                "document_id": document_id,
                "name": document.name,
                "block_count": len(document.blocks),
            }
            for (source, document_id), document in self.documents.items()
        ]

    def read_document(self, source: Source, document_id: str, start_block: int = 1) -> dict:
        """지정한 문서의 본문과 근거 위치를 읽는다. start_block은 1부터 시작한다."""
        document = self.documents.get((source, document_id))
        if document is None or not 1 <= start_block <= len(document.blocks):
            return {"error": "문서 목록에서 문서 ID와 읽기 시작 위치를 확인해 주세요."}
        stop = min(start_block + 29, len(document.blocks))
        blocks = document.blocks[start_block - 1 : stop]
        self.read_locations.update((source, document_id, block.locator) for block in blocks)
        return {
            "source": source,
            "document_id": document_id,
            "name": document.name,
            "source_url": document.source_url,
            "blocks": [block.model_dump() for block in blocks],
            "next_block": stop + 1 if stop < len(document.blocks) else None,
        }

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
