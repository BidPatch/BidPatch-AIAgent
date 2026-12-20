"""Inspect local Agent jobs, prepare an offline evidence bundle, or send a reviewed projection."""

import argparse
import html
import json
import re
import sqlite3
import tempfile
from collections import Counter
from pathlib import Path

from .tracing import inspect_record, read_record, write_json, write_private

MODES = {"real": "실제 모델", "scripted": "모의 모델", "unknown": "실행 방식 미확인"}
TITLES = {"INITIAL_CHECKLIST": "최초 체크리스트", "REVISION": "정정 전후 비교", "DOCUMENT_REVIEW": "서류 검토"}
OUTCOMES = {
    "ADDED": "추가", "UPDATED": "변경", "REMOVED": "철회", "SATISFIED": "충족",
    "NEEDS_UPDATE": "보완 필요", "NEEDS_CONFIRMATION": "직접 확인", "MISSING": "근거 미확인",
}
SOURCES = {"previous": "이전 공고", "current": "현재 공고", "submission": "제출 서류", "stored": "이전 요건"}


def _verdict(s):
    if s["jobStatus"] == "FAILED":
        return "실패 · " + s["code"]
    if s["type"] == "INITIAL_CHECKLIST":
        return f"요건 {s['checklistCount']}개 · 제출 단위 {s['submissionUnitCount']}개"
    counts = s["changes"] or s["decisions"]
    return " · ".join(f"{OUTCOMES[k]} {v}건" for k, v in counts.items()) or "0건"


def _versions(result, aliases):
    """Share anonymous version labels within a bundle, including carried citations."""
    def alias(key):
        return aliases.setdefault(key, f"V{len(aliases) + 1:02d}")

    result = result or {}
    versions = {k: alias(result[k]) for k in ("noticeVersionId", "fromVersionId", "toVersionId") if k in result}
    cited = {alias(ref["noticeVersionId"])
             for group in ("items", "checklistItems", "submissionUnits", "changes")
             for row in result.get(group, [])
             for field in ("noticeEvidence", "evidence", "beforeEvidence", "afterEvidence")
             for ref in row.get(field, [])}
    return {**versions, "cited": sorted(cited)}


def _reviewed_example(job, case_id):
    """Local human-readable evidence. Never included in the machine transport."""
    data = job["result"] or {}
    if case_id == "A" and data.get("noticeVersionId") == "v1":
        rows = data["checklistItems"]
        fields = [("요건", "title"), ("기준", "criteria")]
        sources = [("공고", "evidence")]
    elif case_id == "B" and (data.get("fromVersionId"), data.get("toVersionId")) == ("v1", "v2"):
        rows = data["changes"]
        fields = [("변경", "summary")]
        sources = [("변경 전", "beforeEvidence"), ("변경 후", "afterEvidence")]
    elif case_id in {"C", "D", "E"} and data.get("reviewId") == case_id:
        rows = data["items"]
        fields = [("판정", "status"), ("이유", "reason"), ("다음 조치", "nextAction")]
        sources = [("체크리스트의 공고 근거", "noticeEvidence"), ("제출 서류", "documentEvidence")]
    else:
        raise ValueError("예제 설명은 사전 검토한 체크포인트 8 가상 사례에만 사용할 수 있습니다.")
    if not rows:
        return []
    def quoted(text):
        # Render model text literally, including Markdown links and image syntax.
        return "    " + html.escape(" ".join(str(text).split()))
    lines = ["## 검토한 가상 사례의 대표 항목", ""]
    for title, key in fields:
        if rows[0].get(key):
            lines.extend([f"**{title}**", "", quoted(rows[0][key]), ""])
    for title, key in sources:
        for ref in rows[0][key]:
            lines.extend([f"**{title}**", "", quoted(ref["location"] + " · " + ref["excerpt"]), ""])
    return lines


def _markdown(s, events, example):
    models = s["models"]["calls"]
    usage = s["tokens"]["totalTokens"]
    token_label = f"{usage}개" if s["usageComplete"] else "미확인"
    versions = s["versions"]
    version_line = "공고 근거 버전 · " + (", ".join(versions["cited"]) or "확인된 근거 없음")
    if "fromVersionId" in versions:
        version_line = f"비교 대상 · {versions['fromVersionId']} → {versions['toVersionId']} · " + version_line
    lines = [
        f"# 사례 {s['caseId']} · {TITLES[s['type']]}", "",
        f"**{MODES[s['executionMode']]}** · {s['sourceMode']} · {s['jobStatus']} · {_verdict(s)}", "",
        f"모델 호출 {models}회 (보정 {s['repairCalls']}회 포함) · 도구 호출 {s['tools']['calls']}회 · 토큰 {token_label}", "",
        version_line, "",
        "인용 경로와 개수는 실행 기록으로 확인합니다. 실제 발췌와 원문 위치의 일치는 비공개 재생에서 확인하세요.", "",
        *example, "## 입력과 읽기 범위", "",
        "| 문서 | 출처 | 읽은 블록 / 전체 | 판독 상태 |", "|---|---|---|---|",
    ]
    for d in s["coverage"]:
        lines.append(f"| {d['document']} | {SOURCES[d['source']]} | {d['readBlocks']} / {d['totalBlocks']} "
                     f"| {'일부 판독 불가' if d['partial'] else '정상'} |")
    lines += ["", "## 도구와 판단 기록", "", "| 순번 | 동작 | 확인 내용 |", "|---|---|---|"]
    for e in events:
        name, d = e["event"], e["data"]
        if name == "tool.finished":
            info = ", ".join(d["blocks"]) if "blocks" in d else f"{d.get('count', 0)}개"
            action = d["tool"]
        elif name == "evidence.linked":
            info = f"{SOURCES[d['source']]} · {d['blockId']} → {d.get('item', '')} {d['path']}"
            action = "보정 후 인용" if d["repaired"] else "인용"
        elif name == "decision.adjusted":
            info = f"{d['item']} · {OUTCOMES[d['proposed']]} → {OUTCOMES[d['final']]} · {d['reasonCode']}"
            action = "검증 후 조정"
        elif name == "decision.reviewed":
            action, info = "최종 판정", f"{d['item']} · {OUTCOMES[d['final']]}"
        elif name == "decision.changed":
            action, info = "요건 변경", f"{OUTCOMES[d['kind']]} · 이전 {d['previousItems']} → 최신 {d['positions']}"
        elif name == "decision.carried":
            action, info = "요건 유지", f"{d['item']} → 최신 {d['position']}번"
        elif name == "analysis.failed":
            action, info = "분석 실패", d["category"]
            if "reasonCode" in d:
                info += f" · {d['reasonCode']}"
            if "position" in d:
                info += f" · 요건 {d['position']}번"
            if "index" in d:
                info += f" · 변경 인덱스 {d['index']}"
        elif name == "job.finalized":
            action, info = "저장 확인", d["jobStatus"]
        else:
            continue
        lines.append(f"| {e['seq']} | {action} | {info} |")
    lines += ["", "[시간순 기록](events.jsonl) · [집계 결과](summary.json)", ""]
    return "\n".join(lines)


def _reuse_counts(db):
    counts = Counter()
    path = db.resolve().parent / "traces" / "requests.jsonl"
    if path.is_symlink():
        return None
    if path.is_file():
        try:
            with path.open("rb") as source:
                for line in source:
                    record = json.loads(line)
                    if record["event"] == "request.reused":
                        counts[record["analysisId"]] += 1
        except (OSError, ValueError, KeyError, TypeError):
            return None
    return counts


def bundle(db: Path, cases: Path, out: Path, *, include_demo_evidence=False, source_commit=None):
    selected = json.loads(cases.read_bytes())["cases"]
    if not isinstance(selected, list) or not selected:
        raise ValueError("내보낼 사례를 하나 이상 선택하세요.")
    if source_commit and not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("실행 소스의 전체 커밋 ID를 지정하세요.")
    if out.exists() or out.is_symlink():
        raise ValueError("기존 폴더에 덮어쓰지 않습니다. 새 출력 경로를 지정하세요.")
    reuse = _reuse_counts(db)
    versions = {}
    seen, labels, transport = set(), set(), []
    index = ["# BidPatch · Agent 실행 기록", "",
             f"실행 소스 · {source_commit or '커밋 미확인'}", "",
             "각 행은 하나의 분석입니다. 재접수와 결과 조회는 분석 수에 포함하지 않습니다.", "",
             "| 사례 | 분석 | 모델 | 결과 | 도구 호출 | 동일 ID 재사용 |", "|---|---|---|---|---|---|"]
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as folder:
        root = Path(folder)
        for case in selected:
            label, analysis_id = case["caseId"], case["analysisId"]
            if (not re.fullmatch(r"[A-Z]|C(?:0[1-9]|[1-9][0-9])", label)
                    or label in labels or analysis_id in seen):
                raise ValueError("고유한 사례명과 서로 다른 분석 ID를 지정하세요.")
            labels.add(label)
            seen.add(analysis_id)
            job = read_record(db, analysis_id)
            summary, events = inspect_record(db, analysis_id, job=job)
            if summary["traceStatus"] != "COMPLETE":
                raise ValueError(f"{label}의 기록이 완전하지 않습니다. inspect로 확인하세요.")
            mode = summary["executionMode"]
            if case.get("executionMode", mode) != mode:
                raise ValueError("기록과 사례 목록의 모델 실행 방식이 다릅니다.")
            if include_demo_evidence and (summary["sourceMode"] != "manifest" or mode == "unknown"):
                raise ValueError("검토한 가상 문서만 설명서에 포함할 수 있습니다.")
            example = _reviewed_example(job, label) if include_demo_evidence else []
            summary.pop("analysisId")
            summary.update(caseId=label, reusedRequests=reuse[analysis_id] if reuse is not None else None,
                           sourceCommit=source_commit, versions=_versions(job["result"], versions))
            for event in events:
                del event["analysisId"]
                event["caseId"] = label
            dest = root / ("case-" + label)
            dest.mkdir(mode=0o700)
            write_json(dest / "summary.json", summary)
            write_private(dest / "events.jsonl", "".join(json.dumps(e) + "\n" for e in events))
            write_private(dest / "summary.md", _markdown(summary, events, example))
            index.append(f"| [{label}](case-{label}/summary.md) | {TITLES[summary['type']]} | {MODES[mode]} "
                         f"| {_verdict(summary)} | {summary['tools']['calls']} "
                         f"| {summary['reusedRequests'] if reuse is not None else '미확인'} |")
            transport.append({"caseId": label, "type": job["type"], "jobStatus": job["status"],
                              "executionMode": mode, "events": events})
        real = sum(c["executionMode"] == "real" for c in transport)
        index += ["", f"총 {len(transport)}건 중 실제 모델 {real}건입니다. 모의 모델은 실행 경로를 검증합니다.",
                  "", "V 번호는 이 묶음 안에서 동일한 공고 버전을 가리킵니다. 문서·블록·요건 번호는 사례 안에서만 사용합니다.",
                  "", "실행 범위는 FastAPI 접수부터 Agent 작업 DB의 결과 저장 확인까지입니다. "
                  "공고 감지와 메일 발송은 별도 확인이 필요합니다.", ""]
        if include_demo_evidence:
            index += ["가상 자료는 저장소 루트에서 다음 명령으로 재현할 수 있습니다. 기본값은 오프라인입니다.",
                      "", "```sh", "python -m agent.trace_demo --out agent/.local/replay", "```", ""]
        write_private(root / "index.md", "\n".join(index))
        write_json(root / "transport.json", {"schemaVersion": 1, "cases": transport})
        root.rename(out)
    return {"cases": len(transport), "real": real, "status": "LOCAL"}


def main():
    parser = argparse.ArgumentParser(description="BidPatch 실행 기록 확인 및 선택 전송")
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect")
    inspect.add_argument("--db", type=Path, required=True)
    inspect.add_argument("--analysis-id", required=True)
    make = commands.add_parser("bundle", allow_abbrev=False)
    for name in ("db", "cases", "out"):
        make.add_argument("--" + name, type=Path, required=True)
    make.add_argument("--source-commit")
    make.add_argument("--include-demo-evidence", action="store_true",
                      help="검토한 가상 사례 첫 항목의 인용과 사유를 로컬 Markdown에 포함")
    export = commands.add_parser("langsmith", allow_abbrev=False)
    export.add_argument("--bundle", type=Path, required=True)
    switches = export.add_mutually_exclusive_group()
    switches.add_argument("--dry-run", action="store_true")
    switches.add_argument("--send", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "inspect":
            result, _ = inspect_record(args.db, args.analysis_id)
        elif args.command == "bundle":
            result = bundle(args.db, args.cases, args.out, include_demo_evidence=args.include_demo_evidence,
                            source_commit=args.source_commit)
        else:
            from .trace_langsmith import export_langsmith
            result = export_langsmith(args.bundle, send=args.send)
    except (OSError, sqlite3.Error, TypeError, KeyError, AttributeError, json.JSONDecodeError):
        parser.error("작업 DB, 실행 기록, 선택한 사례와 출력 경로를 확인하세요.")
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
