"""Synthetic source documents and deterministic offline model for the CP8 CLI."""

import base64
import json
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.shared import Inches
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult


def _file(label: str) -> dict:
    return {"id": label, "file_name": f"{label}.docx", "storage_key": f"{label}.docx"}


def make_inputs(root: Path) -> dict:
    versions = []
    for index, term in enumerate(("", "무상으로 "), start=1):
        doc = Document()
        doc.add_paragraph(
            f"웹 접근성 미준수 항목을 하자보수 기간 내에 {term}시정하는 계획을 기술제안서 5.1항에 명시하여 제출해야 한다."
        )
        body = _file(f"notice-{index}")
        doc.save(root / body["storage_key"])
        versions.append({
            "id": f"v{index}", "notice_number": "SYNTHETIC-CP8", "version_number": index,
            "official_revision": f"{index - 1:03d}", "body": body,
            # One original also registered as an attachment to exercise alias handling.
            "attachments": [{**body, "id": f"copy-{index}"}],
        })
    for label in "CDE":
        doc = Document()
        paragraph = doc.add_paragraph("기술제안서 5.1 · 웹 접근성 미준수 항목을 하자보수 기간 내에 ")
        if label == "D":
            paragraph.add_run("무상으로 ")
        elif label == "E":
            # The price condition is obscured by a bitmap in the same paragraph.
            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+cY2QAAAAASUVORK5CYII="
            )
            paragraph.add_run().add_picture(BytesIO(png), width=Inches(0.6), height=Inches(0.13))
        paragraph.add_run("시정합니다.")
        doc.save(root / upload(label)["storage_key"])
    return {"versions": versions}


def upload(label: str) -> dict:
    return _file(f"proposal-{label}")


def pin_checklist(label: str, result: dict) -> dict:
    """Assign the IDs a database would add. Keep every generated item intact."""
    if not result["checklistItems"]:
        raise ValueError(f"{label}에서 요건을 생성하지 못해 후속 QA를 중단했습니다.")
    return {
        "id": f"list-{label}", "noticeVersionId": result.get("noticeVersionId") or result["toVersionId"],
        "status": "READY",
        "items": [{**row, "id": f"{label}-{row['position']}"} for row in result["checklistItems"]],
    }


def _draft(reads: list[dict], checklists: list) -> dict:
    """Use real tool responses for the IDs and original quotes, with scripted verdicts."""
    def quote(page):
        block = page["blocks"][0]
        return [{"blockId": block["blockId"], "excerpt": block["text"]}]

    current = reads[-1]
    refs = quote(current)
    if "source" not in current:
        verdicts = {
            "C": ("NEEDS_UPDATE", "시정 기한은 있으나 비용 부담이 불명확합니다.", "5.1항에 무상 시정을 명시하세요."),
            "D": ("SATISFIED", "기한과 무상 시정이 명시되었습니다.", None),
            # Intentionally trigger the existing validator's partial-quote safeguard.
            "E": ("NEEDS_UPDATE", "무상 조건을 확인하기 어렵습니다.", "원문의 비용 조건을 확인하세요."),
        }
        label = current["document_id"].removeprefix("proposal-")
        status, reason, action = verdicts[label]
        return {"reviewId": label, "items": [{
            "checklistItemId": checklists[0]["id"], "status": status, "reason": reason, "nextAction": action,
            "documentEvidence": refs,
        }]}

    previous_id = checklists[0]["id"] if checklists else None
    result = {
        "checklistItems": [{
            "title": "웹 접근성 시정 계획", "applicability": None, "requiredDocuments": ["기술제안서"],
            "criteria": refs[0]["excerpt"], "dueAt": None, "submissionMethod": None, "evidence": refs,
            "position": 1, "previousItemId": previous_id,
        }],
        "submissionUnits": [{"unitCode": "PROPOSAL", "label": "기술제안서", "applicability": None, "evidence": refs}],
    }
    if previous_id:
        result.update(fromVersionId="v1", toVersionId="v2", changes=[{
            "category": "REQUIREMENT", "kind": "UPDATED", "summary": "무상 시정 조건 추가",
            "beforeEvidence": quote(reads[0]), "afterEvidence": refs,
            "previousItemIds": [previous_id], "newItemPositions": [1],
        }])
    else:
        result["noticeVersionId"] = "v1"
    return result


def scripted_response(model, messages, **kwargs) -> ChatResult:
    """Use the real graph, tool calls, validators and worker with no network."""
    def call(name: str, **args):
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call-{len(messages)}"}])

    responses = [(msg.name, json.loads(msg.content)) for msg in messages if msg.type == "tool"]
    if not responses:
        message = call("list_documents")
    else:
        docs = responses[0][1]
        reads = [page for tool, page in responses if tool == "read_document"]
        if len(reads) < len(docs):
            source = docs[len(reads)]
            message = call("read_document", **{key: source[key] for key in ("source", "document_id") if key in source})
        elif responses[-1][0] == "read_document" and len(docs) == 2:
            message = call("read_previous_checklist")
        elif responses[-1][0] == "read_document" and "source" not in docs[0]:
            message = call("list_checklist_items")
        else:
            previous = dict(responses).get("read_previous_checklist", {}).get("items", [])
            checklist = dict(responses).get("list_checklist_items", previous)
            message = AIMessage(content=json.dumps(_draft(reads, checklist), ensure_ascii=False))
    return ChatResult(generations=[ChatGeneration(message=message)])
