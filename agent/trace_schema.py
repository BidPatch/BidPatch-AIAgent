"""Small, closed vocabulary shared by recording and offline trace verification."""

import re
from collections import Counter
from datetime import datetime

from .contracts import RESULT_MODELS
from .validation import READ_POLICY, REASON_CODES, requires_full_read

JOB_ID = re.compile(r"ana_[a-f0-9]{32}")
KNOWN_MODELS = frozenset({
    "gpt-6.2-astra", "gpt-5.6-luna", "gpt-5.5-turbo", "gpt-4.1", "gpt-4.1-mini",
    "gpt-4o", "gpt-4o-mini", "gpt-5", "gpt-5-mini", "gpt-5-nano",
})
SPAN = re.compile(r"(?:job|model-[1-9]\d*|tool-[1-9]\d*)")
BLOCK = re.compile(r"[BP][1-9]\d*\.[1-9]\d*")
ITEM = re.compile(r"Q\d+")
PATH = re.compile(
    r"(?:checklistItems|submissionUnits|changes|items)\[\d+\]\."
    r"(?:evidence|beforeEvidence|afterEvidence|documentEvidence|noticeEvidence)\[\d+\]"
)
STATUSES = {"SATISFIED", "NEEDS_UPDATE", "NEEDS_CONFIRMATION", "MISSING"}
TYPES = set(RESULT_MODELS) | {"UNKNOWN"}
MODES = {"real", "scripted", "unknown"}
EVENTS = set("""
    request.accepted job.resumed job.claimed input.selected input.loaded document.coverage analysis.failed
    model.started model.finished model.failed tool.started tool.finished tool.failed
    evidence.linked evidence.invalid repair.requested repair.checked validation.finished
    decision.adjusted decision.reviewed decision.changed decision.carried calculation.closed storage.retry job.finalized
""".split())
ERRORS = set("""
    UNKNOWN CLAIM_FAILED WORKER_BUSY ANALYSIS_FAILED ANALYSIS_INTERRUPTED ANALYSIS_TIMEOUT
    RESULT_PERSISTENCE_FAILED MODEL_NOT_CONFIGURED MODEL_UNAVAILABLE INPUT_SOURCE_NOT_CONFIGURED
    DATABASE_INPUT_READ_FAILED DATABASE_INPUT_UNAVAILABLE INVALID_ANALYSIS_INPUT INVALID_DATABASE_INPUT
    INVALID_DOCUMENT_STORAGE_KEY INVALID_NOTICE_MANIFEST INVALID_PREVIOUS_CHECKLIST INVALID_REVIEW_INPUT
    INVALID_REVIEW_MANIFEST NOTICE_MANIFEST_NOT_FOUND NOTICE_MANIFEST_READ_FAILED NOTICE_VERSION_NOT_FOUND
    NON_CONSECUTIVE_NOTICE_VERSIONS REVIEW_CHECKLIST_EMPTY REVIEW_CHECKLIST_NOT_READY REVIEW_DOCUMENTS_MISSING
    REVIEW_MANIFEST_NOT_FOUND REVIEW_MANIFEST_READ_FAILED REVIEW_NOT_FOUND DOCUMENT_HASH_MISMATCH
    DOCUMENT_NOT_FOUND DOCUMENT_PARSER_UNAVAILABLE DOCUMENT_READ_FAILED
""".split())
TOKENS = ("inputTokens", "outputTokens", "totalTokens", "cacheReadTokens", "reasoningTokens")
COUNTS = set(TOKENS) | set("""
    documentCount totalBlocks readBlocks duplicateCount partialCount checklistCount count
    nextBlock nextItem attempt index documentEvidenceCount position
""".split())
FLAGS = {"partial", "metadata", "passed", "repaired", "retryable", "incomplete"}
ENUMS = {
    "sourceMode": {"manifest", "mysql", "fixture", "unknown"},
    "executionMode": MODES,
    "jobStatus": {"SUCCEEDED", "FAILED"},
    "phase": {"analysis", "repair"},
    "tool": {"list_documents", "read_document", "list_checklist_items", "read_previous_checklist", "internal"},
    "source": {"previous", "current", "submission", "stored"},
    "stage": {"draft", "result", "response"},
    "category": {"job_input", "notice_coverage", "model_unavailable", "model_error", "validation", "unexpected"},
    "final": STATUSES, "proposed": STATUSES,
    "kind": {"ADDED", "UPDATED", "REMOVED"},
    "code": ERRORS,
    "reasonCode": REASON_CODES,
    "readPolicy": {READ_POLICY},
}
PATTERNS = {"blockId": BLOCK, "document": re.compile(r"D\d+"), "item": ITEM, "path": PATH}


def natural(value):
    return type(value) is int and 0 <= value < 2**53


def allowed(key, value):
    if key in COUNTS:
        return natural(value)
    if key in FLAGS:
        return type(value) is bool
    if key in ENUMS:
        return isinstance(value, str) and value in ENUMS[key]
    if key in PATTERNS:
        return isinstance(value, str) and PATTERNS[key].fullmatch(value)
    if key == "model":
        return isinstance(value, str) and (value == "unknown" or value in KNOWN_MODELS)
    if key == "positions":
        return isinstance(value, list) and all(natural(v) for v in value)
    if key in {"blocks", "previousItems"}:
        pattern = BLOCK if key == "blocks" else ITEM
        return isinstance(value, list) and all(isinstance(v, str) and pattern.fullmatch(v) for v in value)
    return False


def clean_data(data):
    return {k: v for k, v in data.items() if v is not None and allowed(k, v)}


def failure_fields(failure):
    if not failure:
        return {}
    code = failure["code"]
    return {"code": code if code in ERRORS else "UNKNOWN", "retryable": failure["retryable"]}


def checked_event(event, job, seq):
    """Validate again on disk. Never propagate arbitrary extra keys to an export."""
    if (set(event) != {"schemaVersion", "analysisId", "type", "seq", "at", "elapsedMs", "event",
                       "spanId", "parentSpanId", "data"}
            or event["schemaVersion"] != 1 or event["analysisId"] != job["analysisId"]
            or event["type"] != job["type"] or event["seq"] != seq or not natural(event["seq"])
            or event["event"] not in EVENTS or not natural(event["elapsedMs"])
            or not SPAN.fullmatch(event["spanId"]) or event["parentSpanId"] != "job"
            or event["data"] != clean_data(event["data"])):
        raise ValueError("실행 기록의 형식이나 순서가 올바르지 않습니다.")
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", event["at"]):
        raise ValueError("UTC 기록이 필요합니다.")
    datetime.fromisoformat(event["at"])
    return event


def _calls(events, name):
    by_id = {}
    invalid = False
    for e in events:
        if not e["event"].startswith(name + "."):
            continue
        state = e["event"].split(".")[1]
        span = e["spanId"]
        if (not span.startswith(name + "-") or
                (span in by_id if state == "started" else by_id.get(span) != "started")):
            invalid = True
        by_id[span] = state
    counts = Counter(by_id.values())
    return {"calls": len(by_id), "completed": counts["finished"], "failed": counts["failed"],
            "unclosed": counts["started"]}, invalid or bool(counts["started"])


def _reads_match(events, coverage, result, loaded):
    pages = [e["data"] for e in events if e["event"] == "tool.finished"]
    tools = {d.get("tool") for d in pages}
    review = "items" in result
    if (not coverage or len(coverage) != loaded.get("documentCount") or "read_document" not in tools
            or review and "list_checklist_items" not in tools
            or not review and loaded.get("checklistCount") and "read_previous_checklist" not in tools):
        return False
    by_doc = {d.get("document"): set() for d in coverage}
    if len(by_doc) != len(coverage) or None in by_doc:
        return False
    for page in pages:
        if page.get("tool") == "read_document":
            key = page.get("document")
            if key not in by_doc or not page.get("blocks"):
                return False
            by_doc[key].update(page["blocks"])
    require_all = True
    if review:
        statuses = [item["status"] for item in result["items"]]
        if loaded.get("readPolicy") == READ_POLICY:
            statuses.extend(e["data"].get("proposed") for e in events if e["event"] == "decision.adjusted")
            require_all = requires_full_read(statuses)
        elif "readPolicy" not in loaded:
            # v1 allowed a positive decision after reading only its cited evidence.
            require_all = any(status in {"MISSING", "NEEDS_UPDATE"} for status in statuses)
        else:
            return False
    for d in coverage:
        blocks = by_doc[d["document"]]
        total = d.get("totalBlocks", 0)
        if (not total or d.get("readBlocks") != len(blocks) or (require_all and len(blocks) != total)
                or any(not b.startswith(f"B{int(d['document'][1:])}.") or int(b.split(".")[1]) > total
                       for b in blocks)):
            return False
    return sum(d["totalBlocks"] for d in coverage) == loaded.get("totalBlocks")


def _matches_result(events, result):
    """Check the saved decisions and every citation slot, without accessing quote text."""
    delivered = {b for e in events if e["event"] == "tool.finished" for b in e["data"].get("blocks", [])}
    links = [e["data"] for e in events if e["event"] == "evidence.linked"]
    if any(d.get("blockId") not in delivered for d in links):
        return False
    expected = set()
    for group, fields in (("checklistItems", ("evidence",)), ("submissionUnits", ("evidence",)),
                          ("changes", ("beforeEvidence", "afterEvidence"))):
        for index, row in enumerate(result.get(group, [])):
            expected.update(f"{group}[{index}].{field}[{i}]" for field in fields for i in range(len(row[field])))
    if "items" in result:
        # The validated rows have checklist order. Draft array indices may differ.
        reviewed = [e["data"] for e in events if e["event"] == "decision.reviewed"]
        actual = [(d.get("item"), d.get("final"), d.get("count"), d.get("documentEvidenceCount")) for d in reviewed]
        wanted = [(f"Q{i:02d}", row["status"], len(row["noticeEvidence"]), len(row["documentEvidence"]))
                  for i, row in enumerate(result["items"], 1)]
        return (actual == wanted and all(d.get("source") == "submission" for d in links)
                and Counter(d.get("item") for d in links) ==
                Counter({item: n for item, _, _, n in wanted}))
    changes = [e["data"] for e in events if e["event"] == "decision.changed"]
    return (len(links) == len(expected) and {d.get("path") for d in links} == expected
            and [(d.get("kind"), d.get("positions")) for d in changes] ==
            [(c["kind"], c["newItemPositions"]) for c in result.get("changes", [])])


def summarize(job, events, *, damaged=False):
    """Derive totals only from observed events and the persisted job."""
    names = Counter(e["event"] for e in events)
    first = {e["event"]: e for e in reversed(events)}
    model, bad_model = _calls(events, "model")
    tool, bad_tool = _calls(events, "tool")
    completed = [e["data"] for e in events if e["event"] == "model.finished"]
    tokens = {key: sum(d[key] for d in completed if key in d) if any(key in d for d in completed)
              else None for key in TOKENS}
    usage_missing = max(0, model["calls"] - sum(all(key in d for key in TOKENS[:3]) for d in completed))
    source = first.get("input.selected", {}).get("data", {})
    result = job.get("result") or {}
    final = events[-1] if events else {}
    missing = (damaged or bad_model or bad_tool or not events or final.get("event") != "job.finalized"
               or any(a["elapsedMs"] > b["elapsedMs"] for a, b in zip(events, events[1:]))
               or any(final.get("data", {}).get(k) != v for k, v in failure_fields(job.get("failure")).items())
               or final.get("data", {}).get("jobStatus") != job["status"]
               or final.get("data", {}).get("incomplete", False)
               or names["job.finalized"] != 1 or names["calculation.closed"] != 1
               or names["request.accepted"] + names["job.resumed"] != 1)
    coverage = [e["data"] for e in events if e["event"] == "document.coverage"]
    if job["status"] == "SUCCEEDED":
        validated = {e["data"].get("stage") for e in events
                     if e["event"] == "validation.finished" and e["data"].get("passed")}
        loaded = first.get("input.loaded", {}).get("data", {})
        missing |= (names["job.claimed"] != 1 or names["input.selected"] != 1 or not model["completed"]
                    or names["analysis.failed"] > 0 or job.get("result") is None
                    or not tool["completed"] or not _reads_match(events, coverage, result, loaded)
                    or not {"draft", "result", "response"} <= validated or not _matches_result(events, result))
    times = {k: v["elapsedMs"] for k, v in first.items()}
    def duration(start, end):
        if start in times and end in times:
            return times[end] - times[start]
        return None
    return {
        "schemaVersion": 1, "analysisId": job["analysisId"], "type": job["type"],
        "jobStatus": job["status"], **failure_fields(job.get("failure")),
        "traceStatus": ("PARTIAL" if missing else "COMPLETE") if events else "UNAVAILABLE",
        # The public trace proves paths and delivered IDs only. Exact quotes need the private replay.
        "citationTextStatus": "UNVERIFIED",
        "sourceMode": source.get("sourceMode", "unknown"),
        "executionMode": source.get("executionMode", "unknown"),
        "eventCount": len(events), "models": model, "tools": tool,
        "repairCalls": sum(e["event"] == "model.started" and e["data"].get("phase") == "repair" for e in events),
        "tokens": tokens, "usageMissing": usage_missing,
        "usageComplete": not usage_missing and not bad_model and bool(model["calls"]),
        "timingMs": {"queue": duration("request.accepted", "job.claimed"),
                     "calculation": duration("job.claimed", "calculation.closed"),
                     "storage": duration("calculation.closed", "job.finalized")},
        "storageRetries": names["storage.retry"], "coverage": coverage,
        "checklistCount": len(result.get("checklistItems", [])),
        "submissionUnitCount": len(result.get("submissionUnits", [])),
        "changes": dict(Counter(c["kind"] for c in result.get("changes", []) if c["kind"] in ENUMS["kind"])),
        "decisions": dict(Counter(i["status"] for i in result.get("items", []) if i["status"] in STATUSES)),
        "decisionAdjustments": names["decision.adjusted"], "evidenceLinks": names["evidence.linked"],
    }
