"""Run the five synthetic QA cases through the in-process analysis API."""

import argparse
import json
import os
import secrets
import sqlite3
import time
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from .api import ANALYSES_PATH, create_app
from .examples.cp8.scenario import make_inputs, pin_checklist, scripted_response, upload
from .tracing import inspect_record, read_record, write_json


REQUESTS = {
    "A": {"type": "INITIAL_CHECKLIST", "noticeVersionId": "v1"},
    "B": {"type": "REVISION", "fromVersionId": "v1", "toVersionId": "v2"},
    **{label: {"type": "DOCUMENT_REVIEW", "reviewId": label} for label in "CDE"},
}
EXPECTED = {"A": "PROPOSAL", "B": "UPDATED", "C": "NEEDS_UPDATE", "D": "SATISFIED", "E": "NEEDS_CONFIRMATION"}


def _submit(client: TestClient, label: str) -> str:
    response = client.post(ANALYSES_PATH, json=REQUESTS[label], headers={"Idempotency-Key": f"demo-{label}"})
    response.raise_for_status()
    return response.json()["analysisId"]


def _result(client: TestClient, analysis_id: str) -> dict:
    deadline = time.monotonic() + 930
    while time.monotonic() < deadline:
        response = client.get(f"{ANALYSES_PATH}/{analysis_id}")
        response.raise_for_status()
        job = response.json()
        if job["status"] == "SUCCEEDED":
            return job["result"]
        if job["status"] == "FAILED":
            raise RuntimeError(f"{analysis_id} 분석 실패 ({job['failure']['code']})")
        time.sleep(0.1)
    raise RuntimeError(f"{analysis_id} 상태 조회 시간 초과")


def _resume_first(root: Path, mode: str) -> tuple[list, dict]:
    """Reuse just the smoke test's result. Never start a worker on an existing queue."""
    cases = json.loads((root / "cases.json").read_text(encoding="utf-8"))["cases"]
    if len(cases) != 1 or cases[0]["caseId"] != "A" or cases[0]["executionMode"] != mode:
        raise ValueError("같은 실행 방식으로 A만 마친 폴더에서 이어서 실행해 주세요.")
    db = root / "jobs.sqlite3"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        if conn.execute("SELECT COUNT(*) FROM analysis_jobs").fetchone() != (1,):
            raise ValueError("A 외의 분석이 있는 작업 DB를 열 수 없습니다.")
    first = read_record(db, cases[0]["analysisId"])
    if first["type"] != "INITIAL_CHECKLIST" or first["status"] != "SUCCEEDED":
        raise ValueError("완료된 A와 작업 DB를 확인해 주세요.")
    summary, _ = inspect_record(db, first["analysisId"], job=first)
    if summary["executionMode"] != mode or summary["traceStatus"] != "COMPLETE":
        raise ValueError("A 실행 기록의 모드와 완전성을 확인해 주세요.")
    return cases, first["result"]


def run(root: Path, *, live: bool = False, first_only: bool = False, resume: bool = False,
        check_conflict: bool = False) -> None:
    """Designed for a dedicated CLI process. Never use a running service's environment or DB."""
    if check_conflict and (live or first_only or resume):
        raise ValueError("충돌 시험은 독립된 오프라인 재생에서만 가능합니다.")
    if first_only and resume:
        raise ValueError("A 확인과 이어서 실행을 동시에 선택할 수 없습니다.")
    if live and not os.environ.get("OPENAI_API_KEY"):
        raise ValueError("--live 실행에는 OPENAI_API_KEY 환경변수가 필요합니다.")
    mode = "real" if live else "scripted"
    root = root.resolve()
    cases, observations = [], {}
    if resume:
        cases, first = _resume_first(root, mode)
        observations = json.loads((root / "observations.json").read_text(encoding="utf-8"))
        notices = json.loads((root / "notices.json").read_text(encoding="utf-8"))
        if notices["versions"][0]["checklist"] != pin_checklist("A", first):
            raise ValueError("A의 저장 결과와 공고 목록의 요건이 일치하지 않습니다.")
    else:
        root.mkdir(parents=True, mode=0o700, exist_ok=False)
        notices = make_inputs(root)
        write_json(root / "notices.json", notices)

    # Only a synthetic manifest is visible to the worker. Never inherit real
    # storage paths, tracing destinations, database settings or service tokens.
    settings = {
        "BIDPATCH_INPUT_SOURCE": "manifest",
        "BIDPATCH_NOTICE_MANIFEST": str(root / "notices.json"),
        "BIDPATCH_REVIEW_MANIFEST": str(root / "reviews.json"),
        "BIDPATCH_DOCUMENT_ROOT": str(root),
        "OPENAI_API_KEY": os.environ["OPENAI_API_KEY"] if live else "offline",
    }
    if not live:
        for name in ("BIDPATCH_VALIDATION_CAPTURE", "BIDPATCH_VALIDATION_RUN_ID", "BIDPATCH_PAGE_BLOCKS"):
            if name in os.environ:
                settings[name] = os.environ[name]
    if live and os.environ.get("BIDPATCH_MODEL"):
        settings["BIDPATCH_MODEL"] = os.environ["BIDPATCH_MODEL"]
    token = secrets.token_urlsafe()
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, settings, clear=True))
        if not live:
            stack.enter_context(patch("socket.socket.connect", side_effect=AssertionError("offline QA")))
            stack.enter_context(patch("langchain_openai.ChatOpenAI._generate", new=scripted_response))
        app = create_app(job_db=root / "jobs.sqlite3", service_token=token, trace_mode=mode)
        client = stack.enter_context(TestClient(app, headers={"Authorization": f"Bearer {token}"}))
        for label in ("A" if first_only else "BCDE" if resume else "ABCDE"):
            analysis_id = _submit(client, label)
            result = _result(client, analysis_id)
            if label == "A":
                notices["versions"][0]["checklist"] = pin_checklist(label, result)
                write_json(root / "notices.json", notices)
                observed = [unit["unitCode"] for unit in result["submissionUnits"]]
            elif label == "B":
                pinned = pin_checklist(label, result)
                reviews = [{"id": key, "checklist": pinned, "documents": [upload(key)]} for key in "CDE"]
                write_json(root / "reviews.json", {"reviews": reviews})
                observed = [change["kind"] for change in result["changes"]]
            else:
                observed = {item["checklistItemId"]: item["status"] for item in result["items"]}
                if label == "C":
                    if _submit(client, label) != analysis_id:
                        raise RuntimeError("C 중복 접수에서 분석 ID가 달라졌습니다.")
                    observations["C-duplicate"] = {"sameAnalysisId": True}
                    if check_conflict:
                        conflict = client.post(ANALYSES_PATH, json=REQUESTS["D"],
                                               headers={"Idempotency-Key": "demo-C"})
                        observations["C-duplicate"]["differentBodyStatus"] = conflict.status_code
                        if conflict.status_code != 409:
                            raise RuntimeError("C와 다른 요청이 같은 키로 접수되었습니다.")
            observations[label] = {"expected": EXPECTED[label], "observed": observed}
            cases.append({"caseId": label, "analysisId": analysis_id, "executionMode": mode})
            write_json(root / "observations.json", observations)
            write_json(root / "cases.json", {"cases": cases})
            print(f"{mode} {label} · 기대 {EXPECTED[label]} · 관측 {observed}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="체크포인트 8 가상 서류 검증. 기본 실행은 네트워크를 차단합니다.", allow_abbrev=False,
    )
    parser.add_argument("--out", type=Path, required=True, help="새 QA 전용 폴더")
    parser.add_argument("--live", action="store_true", help="실제 OpenAI 호출 허용 (요금 발생)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--first-only", action="store_true", help="A 한 건만 실행")
    group.add_argument("--resume", action="store_true", help="A만 완료한 기존 QA 폴더에서 B~E 실행")
    args = parser.parse_args()
    try:
        run(args.out, live=args.live, first_only=args.first_only, resume=args.resume)
    except FileExistsError:
        parser.error("기존 폴더에 덮어쓸 수 없습니다. 새 경로를 지정해 주세요.")
    except (KeyError, TypeError, IndexError, sqlite3.Error):
        parser.error("전용 QA 실행 폴더에 있는 사례 목록과 작업 DB 형식을 확인해 주세요.")
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
