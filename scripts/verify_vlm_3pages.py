from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

# 手工三页 VLM 验收工具：默认不联网；仅显式 --lazy-vlm 且配置密钥才补读。


def main(argv: list[str] | None = None) -> int:
    """读取指定页，可选按需 VLM。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target")
    parser.add_argument("pages", help="例如 270-272")
    parser.add_argument("--home")
    parser.add_argument("--period")
    parser.add_argument("--vlm-base-url")
    parser.add_argument("--vlm-model")
    parser.add_argument("--vlm-reasoning-effort", default="none")
    parser.add_argument("--lazy-vlm", action="store_true")
    args = parser.parse_args(argv)
    if args.lazy_vlm and not os.environ.get("DOCPARSE_VLM_API_KEY"):
        print(
            json.dumps(
                {
                    "error": "MISSING_API_KEY",
                    "message": "未设置 DOCPARSE_VLM_API_KEY，未发起 VLM 请求",
                }
            ),
            file=sys.stderr,
        )
        return 2

    command = [sys.executable, "-m", "finreport"]
    if args.home:
        command += ["--home", args.home]
    command += ["read", "pages", args.target, args.pages]
    for flag, value in (
        ("--period", args.period),
        ("--vlm-base-url", args.vlm_base_url),
        ("--vlm-model", args.vlm_model),
        ("--vlm-reasoning-effort", args.vlm_reasoning_effort),
    ):
        if value:
            command += [flag, value]
    if args.lazy_vlm:
        command += ["--lazy-vlm"]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        print(result.stderr, file=sys.stderr)
        return result.returncode
    print(json.dumps(json.loads(result.stdout), ensure_ascii=False, indent=2))
    return 0


__all__: list[str] = []


if __name__ == "__main__":
    raise SystemExit(main())
