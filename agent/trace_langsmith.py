"""Offline-first projection of selected Agent observations into LangSmith runs.

Only this CLI helper constructs a client. Never pass an event, DB row, model
message or tool result through to the SDK, even if a bundle has been edited.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from langsmith import Client, DefaultHttpxClient, Langsmith, NotFoundError, RateLimitError, agent_address
from langsmith.utils import LangSmithNotFoundError, LangSmithRateLimitError
from urllib3.util import Retry

from .trace_schema import ENUMS, EVENTS, MODES, TOKENS, clean_data, natural
from .tracing import write_json

HOST = "https://api.smith.langchain.com"
BATCH_SIZE = 100
SELECTS = ["ID", "TRACE_ID", "NAME", "RUN_TYPE", "PROJECT_ID", "PARENT_RUN_IDS",
           "INPUTS", "OUTPUTS", "EXTRA", "METADATA"]
READ_BACK_DELAYS = (0, 0.3, 1, 2, 4, 8, 12)
Progress = Callable[[int, int], None]
CALLS = {"model": "llm", "tool": "tool"}
STAGES = {"input.loaded", "repair.requested", "repair.checked", "validation.finished"}
USAGE_KEYS = {"inputTokens": "input_tokens", "outputTokens": "output_tokens", "totalTokens": "total_tokens"}


def _target() -> dict:
    env = os.environ
    host = env.get("LANGSMITH_ENDPOINT", HOST).rstrip("/")
    if host not in {HOST, "https://eu.api.smith.langchain.com"} or any(
        env.get(prefix + name)
        for prefix in ("LANGSMITH_", "LANGCHAIN_") for name in ("RUNS_ENDPOINTS", "USE_PYO3_CLIENT")
    ):
        raise ValueError("LangSmith 공식 단일 전송 대상만 지원합니다.")
    if env.get("LANGCHAIN_CUSTOM_HEADERS") or env.get("LANGSMITH_TENANT_ID"):
        raise ValueError("추가 요청 헤더를 해제하고 LANGSMITH_WORKSPACE_ID로 대상만 설정하세요.")
    project = env.get("LANGSMITH_PROJECT", "").strip()
    agent = env.get("LANGSMITH_AGENT_ID", "").strip()
    environment = env.get("LANGSMITH_AGENT_ENVIRONMENT", "").strip()
    workspace = env.get("LANGSMITH_WORKSPACE_ID", "").strip()
    try:
        target = {"endpoint": host, "workspace": str(UUID(workspace)) if workspace else ""}
        if project and not (agent or environment) and re.fullmatch(r"[\w. -]{1,128}", project):
            return {**target, "project_name": project}
        if agent and environment and not project:
            return {**target, "address": agent_address(agent, environment)}
    except Exception:
        pass
    raise ValueError("LANGSMITH_PROJECT 또는 Agent ID와 환경 한 쌍을 지정하고 워크스페이스를 확인하세요.")


def _usage(data: dict) -> dict:
    usage = {name: data[k] for k, name in USAGE_KEYS.items() if natural(data.get(k))}
    if natural(data.get("cacheReadTokens")):
        usage["input_token_details"] = {"cache_read": data["cacheReadTokens"]}
    if natural(data.get("reasoningTokens")):
        usage["output_token_details"] = {"reasoning": data["reasoningTokens"]}
    return usage


def _fields(data: dict, event: str = "") -> dict:
    allowed = clean_data(data)
    if event in {"validation.finished", "analysis.failed"}:
        return {key: allowed[key] for key in ("stage", "passed", "category", "reasonCode", "item", "position", "index")
                if key in allowed}
    return {k: v for k, v in allowed.items() if k not in TOKENS}


def _timestamp(event: dict) -> datetime:
    at = datetime.fromisoformat(event["at"].replace("Z", "+00:00"))
    if not at.tzinfo:
        raise ValueError
    return at.astimezone(timezone.utc)


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _keys(value):
    if isinstance(value, dict):
        for key, nested in value.items():
            yield key
            yield from _keys(nested)
    elif isinstance(value, list):
        for element in value:
            yield from _keys(element)


def _project_case(case: dict, target: dict) -> list[dict]:
    label, kind, status, mode = (case[k] for k in ("caseId", "type", "jobStatus", "executionMode"))
    if (not re.fullmatch(r"[A-Z]|C(?:0[1-9]|[1-9][0-9])", label)
            or kind not in {"INITIAL_CHECKLIST", "REVISION", "DOCUMENT_REVIEW"}
            or status not in {"SUCCEEDED", "FAILED"} or mode not in MODES):
        raise ValueError
    events = case["events"]
    if (not events or events[-1]["event"] != "job.finalized"
            or events[-1].get("data", {}).get("jobStatus", status) != status
            or events[-1].get("data", {}).get("incomplete")):
        raise ValueError
    # Stable opaque UUIDs make a lost acknowledgement safe to retry.
    root = uuid5(NAMESPACE_URL, "bidpatch/v1/" + _digest([target, case]))
    runs = []

    def add(name, run_type, first, last, inputs, outputs, *, failed=False):
        start, end = _timestamp(first), _timestamp(last)
        if end < start:
            raise ValueError
        run_id = uuid5(root, str(first["seq"])) if runs else root
        order = start.strftime("%Y%m%dT%H%M%S%fZ") + str(run_id)
        run = dict(id=str(run_id), trace_id=str(root), name=name, run_type=run_type,
                   start_time=start.isoformat(), end_time=end.isoformat(), inputs=inputs, outputs=outputs,
                   dotted_order=order, extra={"metadata": {"exportMode": "post_run", "executionMode": mode}})
        if runs:
            run.update(parent_run_id=str(root), dotted_order=runs[0]["dotted_order"] + "." + order)
        if failed:
            run["error"] = "FAILED"
        runs.append(run)
        return run

    # Keep per-item links together. Hundreds of citations do not each need
    # their own remote trace request.
    observations = []
    add("BidPatch." + kind, "chain", events[0], events[-1], {"caseId": label},
        {"jobStatus": status, "observations": observations}, failed=status == "FAILED")
    pending, closed = {}, set()
    previous = 0
    for event in events:
        seq, name, data = event["seq"], event["event"], event.get("data", {})
        if not natural(seq) or seq != previous + 1 or name not in EVENTS or data.get("executionMode", mode) != mode:
            raise ValueError
        previous = seq
        family, _, action = name.partition(".")
        if family in CALLS:
            key = family, event["spanId"]
            if not key[1] or key in closed:
                raise ValueError
            if action == "started":
                if key in pending:
                    raise ValueError
                pending[key] = event
                continue
            if action not in {"finished", "failed"}:
                raise ValueError
            start = pending.pop(key)
            closed.add(key)
            inputs, outputs = _fields(start.get("data", {})), _fields(data)
            details = {**inputs, **outputs}
            if family == "model" and (usage := _usage(data)):
                outputs["usage_metadata"] = usage
            if family == "tool":
                name = details["tool"] if details.get("tool") in ENUMS["tool"] else "internal_tool"
            else:
                name = "model.repair" if details.get("phase") == "repair" else "model.analysis"
            run = add(name, CALLS[family], start, event, inputs, outputs, failed=action == "failed")
            if family == "model" and details.get("model") not in {None, "unknown"}:
                run["extra"]["metadata"].update(ls_model_name=details["model"], ls_provider="openai")
        elif name in STAGES:
            add(name, "chain", event, event, {}, _fields(data, name), failed=data.get("passed") is False)
        elif name in {"evidence.linked", "evidence.invalid", "decision.adjusted", "decision.reviewed", "analysis.failed",
                      "decision.changed", "decision.carried", "document.coverage", "input.selected", "storage.retry", "job.finalized"}:
            observations.append({"seq": seq, "event": name, **_fields(data, name)})
        elif name == "calculation.closed":
            add("storage", "chain", event, events[-1], {}, {"status": status})
    if pending:
        raise ValueError
    return runs


class VerificationError(ValueError):
    """Local diagnostics only. Never include SDK errors or raw run data."""


def _reader(target: dict, key: str) -> Langsmith:
    return Langsmith(api_key=key, base_url=target["endpoint"], tenant_id=target["workspace"] or None,
                     http_client=DefaultHttpxClient(follow_redirects=False), timeout=20, max_retries=0)


def _retry_seconds(exc: Exception) -> int:
    # The legacy writer wraps HTTPError. V2 carries the response directly.
    response = getattr(exc, "response", None)
    if response is None:
        response = getattr(exc.__context__, "response", None)
    header = getattr(response, "headers", {}).get("retry-after", "")
    try:
        return max(1, math.ceil(float(header)))
    except (ValueError, OverflowError):
        try:
            return max(1, math.ceil(parsedate_to_datetime(header).timestamp() - time.time()))
        except (TypeError, ValueError, OverflowError):
            return 30


def _read(operation):
    # Only a rejected read may be retried automatically, never an uncertain write.
    try:
        return operation()
    except (RateLimitError, LangSmithRateLimitError) as exc:
        seconds = _retry_seconds(exc)
        if seconds > 60:
            raise
        time.sleep(seconds)
    return operation()


def _verify_remote(remote, project_id: str, run: dict) -> None:
    # V2 returns uppercase types and an ordered list of ancestors, root first.
    parents = remote.parent_run_ids or []
    metadata = (remote.extra or {}).get("metadata") or remote.metadata or {}
    actual = dict(id=remote.id, trace_id=remote.trace_id, name=remote.name,
                  run_type=(remote.run_type or "").lower(), parent_run_id=parents[-1] if parents else None,
                  inputs=remote.inputs, outputs=remote.outputs)
    fields = [key for key, value in actual.items() if value != run.get(key)]
    if remote.project_id != project_id:
        fields.append("project_id")
    if any(metadata.get(k) != v for k, v in run["extra"]["metadata"].items()):
        fields.append("metadata")
    if fields:
        raise VerificationError("RUN_MISMATCH 원격 기록 불일치 " + ", ".join(fields))


def _visible(reader, project_id: str, runs: list[dict]) -> set[str]:
    """Query only reviewed IDs, including older traces outside the default 24 hours."""
    expected = {run["id"]: run for run in runs}
    starts = [datetime.fromisoformat(run["start_time"]) for run in runs]
    rows = _read(lambda: list(reader.runs.query(
        project_ids=[project_id], ids=list(expected), selects=SELECTS, page_size=BATCH_SIZE,
        min_start_time=min(starts) - timedelta(seconds=1),
        max_start_time=max(starts) + timedelta(seconds=1),
    )))
    seen = set()
    for remote in rows:
        if remote.id not in expected or remote.id in seen:
            raise VerificationError("RUN_MISMATCH 조회 결과 ID를 확인하세요.")
        _verify_remote(remote, project_id, expected[remote.id])
        seen.add(remote.id)
    return seen


def _send_group(client, reader, project_id: str, runs: list[dict], on_verified) -> int:
    seen = _visible(reader, project_id, runs)
    missing = []
    for run in runs:
        if run["id"] in seen:
            continue
        # An incomplete query alone is never permission to write.
        try:
            remote = _read(lambda: reader.runs.retrieve(
                run["id"], project_id=project_id, start_time=run["start_time"], selects=SELECTS))
        except NotFoundError:
            missing.append(run)
        else:
            _verify_remote(remote, project_id, run)
            seen.add(run["id"])
    if seen:
        on_verified(len(seen))
    if not missing:
        return 0

    # Only the allow-listed projection goes into "post". Never patch an existing run.
    # The SDK's background batch helper can swallow HTTP failures.
    body = {"post": [dict(run, session_id=project_id) for run in missing]}
    client.request_with_retries("POST", "/runs/batch", stop_after_attempt=1,
                                request_kwargs={"data": json.dumps(body, allow_nan=False).encode()})
    pending = missing
    for delay in READ_BACK_DELAYS:
        if delay:
            time.sleep(delay)
        found = _visible(reader, project_id, pending)
        if found:
            seen.update(found)
            on_verified(len(seen))
            pending = [run for run in pending if run["id"] not in found]
        if not pending:
            return len(missing)
    raise VerificationError(f"RUN_NOT_VISIBLE 전송 후 {len(pending)}건의 조회 대기 한도를 넘었습니다.")


def _send(target: dict, runs: list[dict], progress: Progress | None = None) -> int:
    key = os.environ.get("LANGSMITH_API_KEY", "").strip()
    if not key:
        raise ValueError("LANGSMITH_API_KEY가 필요합니다.")
    if any(os.environ.get(prefix + "HIDE_" + field, "").lower() in {"true", "1"}
           for prefix in ("LANGSMITH_", "LANGCHAIN_") for field in ("INPUTS", "OUTPUTS", "METADATA")):
        raise ValueError("기록 숨김 설정으로 원격 검증을 수행할 수 없습니다.")
    try:
        with closing(Client(api_url=target["endpoint"], api_key=key, workspace_id=target["workspace"],
                            omit_traced_runtime_info=True, auto_batch_tracing=False, tracing_mode="langsmith",
                            retry_config=Retry(total=0, raise_on_status=False),
                            tracing_sampling_rate=1.0, disable_prompt_cache=True)) as client, _reader(target, key) as reader:
            client.session.max_redirects = 0
            try:
                if "address" in target:
                    project = asyncio.run(client.sessions.resolve(**target["address"])).session_id
                else:
                    project = _read(lambda: client.read_project(project_name=target["project_name"])).id
            except (LangSmithNotFoundError, NotFoundError):
                raise VerificationError("PROJECT_NOT_FOUND 대상 프로젝트와 워크스페이스를 확인하세요.") from None
            project_id = str(UUID(str(project)))
            created = 0
            for start in range(0, len(runs), BATCH_SIZE):
                def advance(count, offset=start):
                    if progress is not None:
                        progress(offset + count, len(runs))
                created += _send_group(client, reader, project_id, runs[start:start + BATCH_SIZE], advance)
            return created
    except VerificationError:
        raise
    except (LangSmithRateLimitError, RateLimitError) as exc:
        raise VerificationError(f"RATE_LIMITED HTTP 429, {_retry_seconds(exc)}초 후 같은 묶음으로 재시도하세요.") from None
    except Exception:
        raise ValueError("LangSmith 전송 또는 조회를 확인하지 못했습니다. 대상과 권한을 확인한 뒤 같은 자료로 재시도하세요.") from None


def export_langsmith(bundle: Path, *, send: bool = False, progress: Progress | None = None) -> dict:
    """Build an offline preview. Only an identical, explicitly confirmed preview can be sent."""
    target = _target()
    try:
        bundle = bundle.resolve(strict=True)
        document = json.loads((bundle / "transport.json").read_bytes())
        cases = document["cases"]
        if document["schemaVersion"] != 1 or not cases or len({case["caseId"] for case in cases}) != len(cases):
            raise ValueError
        runs = [run for case in cases for run in _project_case(case, target)]
    except (OSError, TypeError, KeyError, ValueError, AttributeError, OverflowError):
        raise ValueError("전송용 자료의 형식, 사례 ID 및 호출 기록을 확인하세요.") from None
    preview = {
        "target": target, "fingerprint": _digest([document, target, runs]), "cases": len(cases),
        "runs": len(runs), "roots": {r["inputs"]["caseId"]: r["id"] for r in runs if "parent_run_id" not in r},
        "executionModes": {case["caseId"]: case["executionMode"] for case in cases},
        "fields": sorted(set(_keys(runs))),
    }
    receipt = bundle.with_name("." + bundle.name + ".langsmith.json")
    try:
        if send:
            if json.loads(receipt.read_bytes()) != preview:
                raise ValueError
        else:
            write_json(receipt, preview)
    except (OSError, ValueError):
        raise ValueError("동일 대상과 자료에 대한 --dry-run 미리보기가 필요합니다.") from None
    if not send:
        return {"status": "PREVIEW", **preview}
    created = _send(target, runs, progress)
    return {"status": "VERIFIED", "created": created, "verified": len(runs), **preview}
