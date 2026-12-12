"""Run an amendment analysis from a JSON request."""

import argparse
import os
import sys
from pathlib import Path

from .analysis import DEFAULT_MODEL, AnalysisRequest, analyze
from .prompts import SYSTEM_PROMPT, build_request_prompt


def main() -> int:
    parser = argparse.ArgumentParser(description="BidPatch 정정공고 분석")
    parser.add_argument("request", type=Path, help="이전·정정 공고와 선택적 제출본을 담은 JSON")
    parser.add_argument("--model", default=os.environ.get("BIDPATCH_MODEL", DEFAULT_MODEL), help="OpenAI API 모델 ID")
    parser.add_argument("--show-prompt", action="store_true", help="시스템 지침과 분석 요청을 출력")
    args = parser.parse_args()
    try:
        request = AnalysisRequest.model_validate_json(args.request.read_bytes())
        if args.show_prompt:
            print(SYSTEM_PROMPT)
            print(build_request_prompt(request))
        else:
            print(analyze(request, model_name=args.model).model_dump_json(indent=2))
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
