"""CP9 replay and evidence cross-check. No implicit LLM calls or remote exports."""
import argparse
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import uuid
from contextlib import closing
from pathlib import Path

from .trace_export import bundle
from .tracing import write_json, write_private


REAL_TYPES = {"C01": "INITIAL_CHECKLIST", "C02": "DOCUMENT_REVIEW", "C03": "REVISION",
              "C04": "DOCUMENT_REVIEW", "C05": "DOCUMENT_REVIEW"}
REQUEST_IDS = {"INITIAL_CHECKLIST": ("noticeVersionId",), "REVISION": ("fromVersionId", "toVersionId"),
               "DOCUMENT_REVIEW": ("reviewId",)}
S08_LEGACY = ("APPROVE", "REJECT", "CANCEL", "CONFLICT")
S08_AUTO = {
    "AUTO_SENT": {"approvalRequests": 0, "m2": 1, "senderCalls": 1, "status": "SENT"},
    "OPT_OUT": {"senderCalls": 0, "reason": "NOTIFICATIONS_DISABLED"},
    "STALE_REVIEW": {"senderCalls": 0, "reason": "REVIEW_NO_LONGER_APPLICABLE"},
    "DEDUPLICATED": {"notifications": 1, "m2": 1, "senderCalls": 1},
}


def read(path: Path):
    return json.loads(path.read_bytes())


def require(ok, message):
    if not ok:
        raise ValueError(message)


def clean_commit():
    repo = Path(__file__).resolve().parents[1]
    if not (repo / ".git").exists():
        return None
    git = ["git", "-C", str(repo)]
    try:
        if subprocess.check_output(git + ["status", "--porcelain"], stderr=subprocess.DEVNULL):
            return None
        return subprocess.check_output(git + ["rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def verify_bundle(root: Path, types: dict, mode: str):
    require((root / "index.md").is_file(), "Agent 색인이 없습니다.")
    for label, kind in types.items():
        folder = root / f"case-{label}"
        summary = read(folder / "summary.json")
        require((folder / "summary.md").is_file() and f"case-{label}/summary.md" in
                (root / "index.md").read_text(encoding="utf-8"), f"{label} 근거 링크가 없습니다.")
        require(summary["traceStatus"] == "COMPLETE" and summary["jobStatus"] == "SUCCEEDED"
                and summary["executionMode"] == mode and summary["caseId"] == label
                and summary["sourceMode"] == ("mysql" if mode == "real" else "manifest")
                and summary["type"] == kind and summary["tools"]["calls"] > 0
                and summary["models"]["calls"] > 0, f"{label} 실행이 불완전합니다.")


def replay(root: Path):
    from .trace_demo import EXPECTED, REQUESTS, run
    run(root, check_conflict=True)
    rows = read(root / "observations.json")
    for label, expected in EXPECTED.items():
        observed = rows[label]["observed"]
        values = list(observed.values()) if isinstance(observed, dict) else observed
        require(values == [expected], f"{label} 판정 불일치")
    require(rows["C-duplicate"] == {"sameAnalysisId": True, "differentBodyStatus": 409}, "중복 검증 실패")
    records = root / "execution-records"
    db = root / "jobs.sqlite3"
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        require(conn.execute("SELECT COUNT(*) FROM analysis_jobs").fetchone() == (5,), "분석 건수 불일치")
    bundle(db, root / "cases.json", records / "agent", include_demo_evidence=True, source_commit=clean_commit())
    verify_bundle(records / "agent", {k: v["type"] for k, v in REQUESTS.items()}, "scripted")
    c = read(records / "agent/case-C/summary.json")
    e = read(records / "agent/case-E/summary.json")
    require(c["reusedRequests"] == 1 and e["decisionAdjustments"] == 1, "재사용 또는 판독 보류 근거 누락")
    write_json(records / "index.json", {
        "schemaVersion": 1, "runId": "offline-" + uuid.uuid4().hex, "mode": "scripted",
        "model": "scripted", "remoteVerified": False,
        "cases": [{"caseId": label, "expected": expected, "observed": rows[label]["observed"],
                   "path": f"agent/case-{label}/summary.md"} for label, expected in EXPECTED.items()],
        "S04": {**rows["C-duplicate"], "totalAnalyses": 5, "reusedRequests": c["reusedRequests"]},
        "S05": {"caseId": "E", "adjustments": e["decisionAdjustments"], "decisions": e["decisions"]},
    })
    write_private(records / "index.md", """# CP9 · 1A 모의 모델 재생

[공고·서류 A~E](agent/index.md) · [관측값](index.json)

- S04 · [C](agent/case-C/summary.md) 재접수에서 같은 분석 ID를 받았습니다. 본문을 바꾸면 409로 거절됐습니다. 전체 분석은 5건입니다.
- S05 · [E](agent/case-E/summary.md)에서 금액 조건이 이미지로 가려져 직접 확인으로 바뀌었습니다.
- [기존 제안서](agent/case-C/summary.md)와 [보완본](agent/case-D/summary.md)의 무상 조건을 비교할 수 있습니다.

도구·파서·후검증은 실제 코드로 실행했습니다. 응답은 고정되어 있습니다. Spring 자동 예약 및 실모델 관측은 별도입니다.
""")
    return records / "index.md"


def serve(port: int, directory: Path):
    """Only launched by the opt-in, isolated Spring integration test."""
    env = os.environ
    require(env.get("CP9_PAID") == "once" and env.get("OPENAI_API_KEY") and env.get("BIDPATCH_MODEL")
            and env.get("BIDPATCH_AGENT_SERVICE_TOKEN") and env.get("BIDPATCH_MYSQL_PASSWORD")
            and env.get("BIDPATCH_INPUT_SOURCE") == "mysql" and env.get("BIDPATCH_MYSQL_DATABASE") == "cp9"
            and env.get("BIDPATCH_MYSQL_USER") == "cp9_reader"
            and env.get("BIDPATCH_MYSQL_HOST") in {"localhost", "127.0.0.1"}
            and env.get("BIDPATCH_MYSQL_PORT") and env.get("BIDPATCH_DOCUMENT_ROOT")
            and 1024 <= port <= 65535, "격리된 유료 실행 환경이 필요합니다.")
    require(not any(name.startswith(("LANGSMITH_", "LANGCHAIN_")) or name in {
        "OPENAI_BASE_URL", "BIDPATCH_NOTICE_MANIFEST", "BIDPATCH_REVIEW_MANIFEST", "BIDPATCH_REVISION_FIXTURE"
    } for name in env), "QA 경로에 외부 추적 또는 별도 입력 설정이 있습니다.")
    import uvicorn
    from .api import create_app
    directory.mkdir(mode=0o700, exist_ok=False)
    write_json(directory / "source.json", {"runId": directory.parent.name, "commit": clean_commit()})
    app = create_app(job_db=directory / "jobs.sqlite3", trace_mode="real")
    uvicorn.run(app, host="127.0.0.1", port=port, access_log=False, log_level="warning")


def spring_version(summary):
    # Legacy Spring emitted a version on each event only.
    if "schemaVersion" not in summary:
        return 1
    version = summary["schemaVersion"]
    require(type(version) is int and version == 2, "지원하지 않는 Spring 요약 버전")
    return version


def matches(expected, observed):
    # Spring compares JSON values. Python equality alone would treat true, 1 and 1.0 as equal.
    return all(value is not None and json.dumps(observed.get(key), sort_keys=True) == json.dumps(value, sort_keys=True)
               for key, value in expected.items())


def validate_events(root: Path):
    summary = read(root / "summary.json")
    require(isinstance(summary, dict), "Spring 요약 형식 오류")
    version = spring_version(summary)
    run_id = summary.get("runId")
    mode = summary.get("mode")
    require(root.name == run_id and re.fullmatch(r"[0-9a-f-]{36}", run_id) and (root / "index.md").is_file()
            and (root / "COMPLETE").is_file() and (root / "COMPLETE").read_text().strip() == run_id,
            "통과한 Spring 실행만 연결할 수 있습니다.")
    events = [json.loads(line) for line in (root / "decisions.jsonl").read_bytes().splitlines()]
    require(all(isinstance(e, dict) and type(e.get("schemaVersion")) is int and e["schemaVersion"] == version
                for e in events), "Spring 요약과 사건의 기록 버전 불일치")
    require(all(isinstance(e.get(k), str) and e[k].strip() for e in events
                for k in ("eventId", "scenarioId", "variant", "reason")), "사건 식별자 또는 사유 누락")
    counts = {"events": len(events), "PASS": len(events)}
    counts.update({key: 0 for key in ("FAIL", "INCOMPLETE") if key in summary})
    require(len(events) == len({e["eventId"] for e in events}) > 0 and mode in ("spring-fixture", "full-real")
            and matches(counts, summary), "실행 건수 또는 사건 식별자 불일치")

    links = {"V1": ["C01"], "MANUAL": ["C02"], "AUTO": ["C03", "C04"], "REPLACEMENT": ["C05"]}
    required = {"S01": links, "S02": ("REPEAT",), "S03": ("DOWNLOAD",), "F01": ("OUTAGE",)}
    if mode == "spring-fixture":
        required.update(S06=("SATISFIED", "NEEDS_CONFIRMATION"), S07=(*"ABCDE", "REPLACED"),
                        S08=S08_LEGACY if version == 1 else S08_AUTO)
    require(sorted((e["scenarioId"], e["variant"]) for e in events) ==
            sorted((key, variant) for key, values in required.items() for variant in values),
            "필수 사건 누락 또는 중복")
    for event in events:
        scenario, variant = event["scenarioId"], event["variant"]
        expected, observed = event.get("expected"), event.get("observed")
        require(event.get("runId") == run_id and event.get("mode") == mode and event.get("result") == "PASS"
                and isinstance(expected, dict) and expected and isinstance(observed, dict)
                and matches(expected, observed), "실행 또는 관측값 불일치")
        if version == 2 and scenario == "S08":
            require(matches(S08_AUTO[variant], expected), f"S08/{variant} 자동 발송 기대값 불일치")
        refs = links[variant] if scenario == "S01" and mode == "full-real" else []
        require(event.get("agentCases") == refs, "Spring과 Agent의 참조 관계 불일치")
    return summary, events


def index(root: Path):
    summary, events = validate_events(root)
    dest = root / "execution-records"
    if dest.exists() or dest.is_symlink():
        raise FileExistsError("기존 실행 색인은 덮어쓰지 않습니다.")
    with tempfile.TemporaryDirectory(dir=root) as staging:
        records = Path(staging) / "execution-records"
        records.mkdir(mode=0o700)
        build_index(root, records, summary, events)
        records.rename(dest)
    return dest / "index.md"


def positive_id(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) is not None and int(value) < 2**63


def verify_review(case, items, v1, *, target_item_id=None):
    """Check one identified objective; another item's success is never a substitute."""
    label = case["caseId"]
    version = case["noticeVersionId"]
    expected = "NEEDS_UPDATE" if case["triggerSource"] == "AUTO_REVISION" else "SATISFIED"
    ids = [item.get("checklistItemId") for item in items]
    require(all(ids) and len(ids) == len(set(ids)), f"{label} 검토 요건 ID 누락 또는 중복")
    if target_item_id is None:
        require(len(ids) == 1, f"{label} 검토 대상 요건을 하나로 확인할 수 없습니다.")
        target_item_id = ids[0]
    matched = False
    for item in items:
        documents = {ref["documentId"] for ref in item["documentEvidence"]}
        versions = {ref["noticeVersionId"] for ref in item["noticeEvidence"]}
        require(documents <= {case["documentId"]} and versions <= {v1, version}, f"{label} 검토 근거 불일치")
        if item["checklistItemId"] == target_item_id:
            matched = item["status"] == expected and bool(documents) and version in versions
    require(matched, f"{label} 검토 대상의 판정 또는 근거 불일치")


def _verify_transition(cases, results, v1):
    """Spring assigns item IDs after each checklist. Pin the new ID by its exact saved evidence."""
    revision = results["C03"]
    edges = {(old, pos) for change in revision.get("changes", [])
             if change["kind"] == "UPDATED" and change["category"] == "REQUIREMENT"
             and len(change["previousItemIds"]) == len(change["newItemPositions"]) == 1
             for old in change["previousItemIds"] for pos in change["newItemPositions"]}
    require(len(edges) == 1, "C03 변경된 검토 대상 요건을 하나로 특정할 수 없습니다.")
    old_id, position = edges.pop()
    revised = [item for item in revision.get("checklistItems", [])
               if item["position"] == position and item["previousItemId"] == old_id]
    require(len(revised) == 1, "C03 이전 요건과 새 위치 연결 불일치")
    manual = results["C02"].get("items", [])
    verify_review(cases[1], manual, v1, target_item_id=old_id)
    before = next(item["noticeEvidence"] for item in manual if item["checklistItemId"] == old_id)
    require(sum(item["evidence"] == before for item in results["C01"].get("checklistItems", [])) == 1,
            "C01 기준과 첫 검토의 요건 근거 불일치")
    target = revised[0]["evidence"]
    require(sum(item["evidence"] == target for item in revision["checklistItems"]) == 1,
            "C03 중복 근거로 검토 대상을 구별할 수 없습니다.")
    auto = results["C04"].get("items", [])
    matches = [item["checklistItemId"] for item in auto if item.get("noticeEvidence") == target]
    require(len(matches) == 1, "C04 자동 검토 대상과 정정 근거 불일치")
    new_id = matches[0]
    for case in cases[3:]:
        findings = results[case["caseId"]].get("items", [])
        verify_review(case, findings, v1, target_item_id=new_id)
        require(any(item["checklistItemId"] == new_id and item["noticeEvidence"] == target for item in findings),
                "C04와 C05의 검토 대상 또는 기준 근거가 다릅니다.")


def verify_jobs(db: Path, cases: list):
    """Check Spring's sequence and match every Agent job by ID, independent of SQLite storage order."""
    require([case.get("caseId") for case in cases] == list(REAL_TYPES), "분석 연결 순서 불일치")
    attempts = [case.get("springAttemptId") for case in cases]
    require(all(map(positive_id, attempts)) and all(int(a) < int(b) for a, b in zip(attempts, attempts[1:])),
            "Spring 분석 시도 연결이 누락되거나 순서가 다릅니다.")
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        jobs = conn.execute("SELECT id,idempotency_key,analysis_type,request_json,status,result_json,failure_json "
                            "FROM analysis_jobs").fetchall()
    require(len(jobs) == len(REAL_TYPES), "Agent 분석 건수 불일치")
    by_id = {job[0]: job for job in jobs}
    require(len(by_id) == len(jobs) and set(by_id) == {case.get("analysisId") for case in cases},
            "Agent 분석 연결 누락 또는 중복")
    initial, manual, revision, automatic, replacement = cases
    v1, v2 = initial.get("noticeVersionId"), revision.get("toVersionId")
    require(v1 == manual.get("noticeVersionId") == revision.get("fromVersionId") and v1 != v2
            and v2 == automatic.get("noticeVersionId") == replacement.get("noticeVersionId"),
            "정정 전후 공고 버전 연결 불일치")
    reviews = (manual, automatic, replacement)
    require([case.get("triggerSource") for case in reviews] == ["MANUAL", "AUTO_REVISION", "MANUAL"]
            and len({case.get("reviewId") for case in reviews}) == 3
            and all(positive_id(case.get("documentId")) for case in reviews)
            and manual["documentId"] == automatic["documentId"] != replacement["documentId"],
            "검토 요청 또는 교체 서류 연결 불일치")
    results = {}
    for case in cases:
        label = case["caseId"]
        _, key, kind, request, status, result, failure = by_id[case["analysisId"]]
        require(case.get("executionMode") == "real"
                and kind == case.get("type") == REAL_TYPES[label] and key == case.get("idempotencyKey")
                and status == "SUCCEEDED" and result and failure is None, f"{label} 분석 연결 불일치")
        ids = {field: case.get(field) for field in REQUEST_IDS[kind]}
        result = json.loads(result)
        require(all(map(positive_id, ids.values())) and json.loads(request) == {"type": kind, **ids}
                and isinstance(result, dict) and all(result.get(k) == v for k, v in ids.items()),
                f"{label} 분석 대상 불일치")
        results[label] = result
    _verify_transition(cases, results, v1)


def build_index(root: Path, records: Path, summary: dict, events: list):
    if summary["mode"] == "full-real":
        private = root.parents[2] / "cp9-private" / root.name
        mapping = read(private / "cases.json")
        source = read(private / "agent/source.json")
        require(mapping.get("runId") == source.get("runId") == root.name
                and [c.get("caseId") for c in mapping["cases"]] == list(REAL_TYPES)
                and [c for e in events for c in e["agentCases"]] == list(REAL_TYPES), "연결할 실행 또는 분석 불일치")
        db = private / "agent/jobs.sqlite3"
        verify_jobs(db, mapping["cases"])
        bundle(db, private / "cases.json", records / "agent", source_commit=source["commit"])
        verify_bundle(records / "agent", REAL_TYPES, "real")
    entries = []
    version = spring_version(summary)
    lines = [f"# CP9 · {summary['mode']} · Spring 기록 v{version}", "", "[Spring 관측값](../index.md)", ""]
    for event in events:
        refs = [f"agent/case-{label}/summary.md" for label in event["agentCases"]]
        title = event["scenarioId"] + "/" + event["variant"]
        entries.append({"eventId": event["eventId"], "scenario": title, "agent": refs})
        lines.append(f"- {title}" + "".join(f" · [Agent]({ref})" for ref in refs))
    write_json(records / "index.json", {"schemaVersion": 1, "springSchemaVersion": version,
               "runId": root.name, "mode": summary["mode"], "remoteVerified": False, "events": entries})
    write_private(records / "index.md", "\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("replay").add_argument("--out", type=Path)
    commands.add_parser("index").add_argument("--spring", type=Path, required=True)
    server = commands.add_parser("serve")
    server.add_argument("--port", type=int, required=True)
    server.add_argument("--private", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "replay":
        print(replay(args.out or Path("agent/.local") / ("cp9-" + uuid.uuid4().hex)))
    elif args.command == "index":
        print(index(args.spring.resolve()))
    else:
        serve(args.port, args.private)


if __name__ == "__main__":
    main()
