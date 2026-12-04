from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# LLM 端点手工联调：仅显式 --llm-route 调用；密钥只从环境变量读取。

_KEY_ENVS = ("FINREPORT_LLM_API_KEY", "DOCPARSE_VLM_API_KEY")
_BASE_ENVS = ("FINREPORT_LLM_BASE_URL", "DOCPARSE_VLM_BASE_URL")


def _env(*names: str) -> str:
    """读取第一个非空环境变量。"""
    return next((str(os.environ.get(name) or "") for name in names if os.environ.get(name)), "")


def _run(argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    """执行 CLI 并捕获输出。"""
    result = subprocess.run(
        argv, capture_output=True, text=True, check=False, timeout=1800, env=env
    )
    return result.returncode, result.stdout, result.stderr


def _payload(stdout: str) -> dict[str, Any]:
    """解析紧凑 JSON。"""
    return json.loads(stdout)


def main(argv: list[str] | None = None) -> int:
    """跑 ingest --llm-route、map --importance high 与 section --category。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("--home", default="/tmp/finreport_llm_verify")
    parser.add_argument("--ticker", default="")
    parser.add_argument("--period", default="")
    parser.add_argument("--market")
    parser.add_argument("--llm-base-url")
    parser.add_argument("--llm-model")
    parser.add_argument("--llm-reasoning-effort", default="none")
    args = parser.parse_args(argv)

    api_key = _env(*_KEY_ENVS)
    base_url = str(args.llm_base_url or _env(*_BASE_ENVS))
    if not api_key or not base_url:
        print(
            json.dumps(
                {
                    "error": "LLM_NOT_AUTHORIZED",
                    "message": "未配置 LLM base_url/api_key，未发起请求",
                }
            ),
            file=sys.stderr,
        )
        return 2
    env = os.environ.copy()
    started = time.perf_counter()
    home = str(Path(args.home).expanduser().resolve())
    common = [sys.executable, "-m", "finreport", "--home", home]
    llm_flags = ["--llm-route", "--llm-base-url", base_url]
    if args.llm_model:
        llm_flags += ["--llm-model", args.llm_model]
    if args.llm_reasoning_effort:
        llm_flags += ["--llm-reasoning-effort", args.llm_reasoning_effort]
    ingest_args = common + ["ingest", args.source, *llm_flags]
    if args.ticker:
        ingest_args += ["--ticker", args.ticker]
    if args.period:
        ingest_args += ["--period", args.period]
    if args.market:
        ingest_args += ["--market", args.market]

    outputs: list[str] = []
    code, out, err = _run(ingest_args, env)
    outputs.extend([out, err])
    if code != 0:
        print(err, file=sys.stderr)
        return code
    target = args.ticker or _payload(out)["doc_id"]
    period_flags = ["--period", args.period] if args.period else []
    checks = [
        common + ["read", "map", target, *period_flags, "--importance", "high"],
        common + ["read", "section", target, *period_flags, "--category", "revenue_segment"],
    ]
    results: list[dict[str, Any]] = []
    for check in checks:
        code, out, err = _run(check, env)
        outputs.extend([out, err])
        if code != 0:
            print(err, file=sys.stderr)
            return code
        results.append(_payload(out))
    joined = "\n".join(outputs)
    leaked = [
        name for name in _KEY_ENVS if os.environ.get(name) and str(os.environ[name]) in joined
    ]
    report = {
        "elapsed_seconds": round(time.perf_counter() - started, 2),
        "map_count": len(results[0].get("notes", [])),
        "section_tokens": results[1].get("est_tokens", 0),
        "section_truncated": results[1].get("truncated", False),
        "secret_leak": leaked,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    failures: list[str] = []
    if leaked:
        failures.append("secret_leak")
    if report["map_count"] == 0:
        failures.append("empty_map")
    if report["section_tokens"] == 0:
        failures.append("empty_section")
    if failures:
        print(
            json.dumps({"status": "FAIL", "failures": failures}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    return 0


__all__: list[str] = []


if __name__ == "__main__":
    raise SystemExit(main())
