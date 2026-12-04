from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from finreport.db import FinreportDB
from finreport.paths import FinreportPaths
from finreport.text_norm import estimate_tokens

# 本机多行业真实财报验收：ingest → read brief → read search → read trace。
# 样本根目录由 --samples-dir / FINREPORT_SAMPLES_DIR 指定，需包含 _SAMPLES 列出的六个文件；
# 也接受按文件名递归的扁平 raw 目录。home 为独立临时目录，绝不清理用户固定的验收目录。

_ROOT = Path(__file__).resolve().parents[1]
_DATA = Path(os.environ.get("FINREPORT_SAMPLES_DIR", str(_ROOT.parent / "data")))
_HOME: Path | None = None
_EPS_ZERO = re.compile(r"\|[^|]*(?:EPS|每股|per\s*share|/sh)[^|]*\|\s*0(?:\s*\||$)", re.I)
_CROSS_TABLE = re.compile(r"权益变动|權益變動|綜合收益表|综合收益表|全面收益表")
_NUMERIC_CELL = re.compile(r"^\d[\d,.]*$")


def _section(text: str, start: str, end: str) -> str:
    """截取两个标题之间的正文。"""
    if start not in text:
        return ""
    body = text.split(start, 1)[1]
    return body.split(end, 1)[0] if end in body else body


def _table_block(section: str, marker: str) -> str:
    """截取单张报表 Markdown 块。"""
    if marker not in section:
        return ""
    body = section.split(marker, 1)[1]
    return body.split("\n### ", 1)[0]


def _table_header(block: str) -> list[str]:
    """取 GFM 表头单元格。"""
    for line in block.splitlines():
        if line.startswith("| "):
            return [cell.strip() for cell in line.strip("|").split("|")]
    return []


def _rows_of(view: dict[str, Any]) -> list[dict[str, Any]]:
    """兼容 rows / rows_json。"""
    rows = view.get("rows") or view.get("rows_json") or []
    return json.loads(rows) if isinstance(rows, str) else rows


def _period_type(rows: list[dict[str, Any]]) -> str:
    """按时点事实占比判定视图期间语义。"""
    values = [value for row in rows for value in row.get("values") or []]
    if not values:
        return "unknown"
    instant = sum(1 for value in values if (value.get("period") or {}).get("instant"))
    return "instant" if instant / len(values) >= 0.5 else "duration"


_SAMPLES = (
    ("MSFT", "us", "软件", "FY2026_10K", "US/MSFT/FY2026_10K/raw/msft-20260630.htm"),
    ("AAPL", "us", "硬件", "FY2026_10K", "US/AAPL/FY2026_10K/raw/aapl-20260926.htm"),
    ("JPM", "us", "银行", "FY2025_10K", "US/JPM/FY2025_10K/raw/jpm-20251231.htm"),
    ("KO", "us", "消费", "FY2025_10K", "US/KO/FY2025_10K/raw/ko-20251231.htm"),
    ("600519", "cn", "白酒", "FY2024", "CN/600519/raw/600519_2024_annual.pdf"),
    ("01810", "hk", "港股科技", "FY2025", "HK/01810/raw/01810_2025_annual.pdf"),
)


def _resolve(data_dir: Path, relative: str) -> Path | None:
    """按约定路径取样本，兼容扁平 raw 目录按文件名递归查找。"""
    direct = data_dir / relative
    if direct.is_file():
        return direct
    hits = sorted(data_dir.rglob(Path(relative).name))
    return hits[0] if hits else None


def _cli(argv: list[str], home: Path) -> tuple[int, str, str]:
    """调用统一 CLI；验收期间不启用 VLM。"""
    env = os.environ.copy()
    env.pop("DOCPARSE_VLM_API_KEY", None)
    result = subprocess.run(
        [sys.executable, "-m", "finreport", "--home", str(home), *argv],
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
        env=env,
    )
    return result.returncode, result.stdout, result.stderr


def _check(sample: tuple[str, ...], home: Path) -> dict[str, Any]:
    """逐份执行五条硬红线。"""
    ticker, market, industry, period, relative = sample
    started = time.perf_counter()
    row: dict[str, Any] = {
        "公司": ticker,
        "市场": market.upper(),
        "行业/格式": industry,
        "原始Tokens": 0,
        "压缩Tokens": 0,
        "压缩率": "-",
        "全文压缩率": "-",
        "briefTokens": 0,
        "异动条数": 0,
        "耗时(s)": 0.0,
        "质量状态": "-",
        "质量告警": [],
        "校验": "FAIL",
        "失败原因": [],
    }
    reasons: list[str] = []
    source = _resolve(_DATA, relative)
    if source is None:
        row["失败原因"] = [f"样本不存在: {_DATA / relative}"]
        return row

    code, out, err = _cli(
        ["ingest", str(source), "--ticker", ticker, "--market", market, "--period", period],
        home,
    )
    if code != 0:
        row["失败原因"] = [f"ingest: {err.strip()[:160]}"]
        return row
    ingest = json.loads(out)
    row["质量状态"] = str(ingest.get("quality_status") or "-")
    quality_checks = ingest.get("quality_checks") or []
    row["质量告警"] = [
        f"{check.get('code')}={check.get('status')}: {check.get('message', '')[:120]}"
        for check in quality_checks
    ]
    doc_id = str(ingest.get("doc_id") or "")
    compression = ingest.get("compression") or {}
    raw_tokens = int(compression.get("statements_raw_tokens") or 0)
    compact_tokens = int(compression.get("statements_compact_tokens") or 0)
    row["原始Tokens"], row["压缩Tokens"] = raw_tokens, compact_tokens
    if raw_tokens:
        row["压缩率"] = f"{(1 - compact_tokens / raw_tokens) * 100:.1f}%"

    code, out, err = _cli(["read", "brief", ticker, "--period", period], home)
    if code != 0:
        row["失败原因"] = [f"brief: {err.strip()[:160]}"]
        return row
    if len(out.encode("utf-8")) > 4096:
        reasons.append("brief stdout 超过 4096 字节")
    brief_meta = json.loads(out)
    brief_path = Path(str(brief_meta.get("brief_path") or ""))
    meta_path = brief_path.parent / "brief_meta.json"
    full_meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    full_compression = full_meta.get("compression") or {}
    if full_compression.get("full_saved_pct") is not None:
        row["全文压缩率"] = f"{full_compression['full_saved_pct']}%"
    row["异动条数"] = int(brief_meta.get("alerts_count") or 0)
    brief_text = brief_path.read_text(encoding="utf-8") if brief_path.exists() else ""
    row["briefTokens"] = estimate_tokens(brief_text)
    if row["briefTokens"] > 6000:
        reasons.append("brief.md 超过 6000 tokens")
    if _EPS_ZERO.search(brief_text):
        reasons.append("非零 EPS 被缩放为 0")
    if "bound method" in brief_text:
        reasons.append("brief 出现 bound method")
    section3 = _section(brief_text, "## 3.", "## 4.")
    if _CROSS_TABLE.search(section3):
        reasons.append("压缩三表出现串页")
    if ticker == "MSFT":
        income = _table_block(section3, "### 利润表")
        income_lower = income.lower()
        if not any(
            token in income_lower
            for token in ("cost of product and service sold", "cost of goods and services sold")
        ):
            reasons.append("MSFT 利润表缺少原件披露的销售成本行")
        if "retainedearnings" in income_lower or "derived_cost" in income_lower:
            reasons.append("MSFT 利润表混入非原生行")
    if ticker == "600519":
        income = _table_block(section3, "### 利润表")
        balance = _table_block(section3, "### 资产负债表")
        if "营业利润" not in income and "净利润" not in income:
            reasons.append("600519 利润表缺少营业利润/净利润")
        rows = [line for line in balance.splitlines() if line.startswith("| ")]
        if len(rows) - 2 < 20:
            reasons.append("600519 资产负债表行数不足 20")
        header = _table_header(balance)
        if any(_NUMERIC_CELL.fullmatch(cell) for cell in header[1:-1]):
            reasons.append("600519 资产负债表头含纯数字")
        if any(re.search(r"附注|附註|note", cell, re.I) for cell in header):
            reasons.append("600519 资产负债表头含附注列")
    db = FinreportDB(FinreportPaths(home))
    if market == "us":
        views = db.get_statement_views(doc_id)
        if len(views) < 3:
            reasons.append("美股 statement_views 不足三表")
        for view in views.values():
            role = str(view.get("role") or "")
            if not role or role.startswith("fallback:"):
                reasons.append("美股未命中官方 Presentation Linkbase")
                break
        income_view = views.get("income") or views.get("income_statement") or {}
        view_rows = income_view.get("rows") or income_view.get("rows_json") or []
        if isinstance(view_rows, str):
            view_rows = json.loads(view_rows)
        if len(view_rows) > 40:
            reasons.append("美股利润表行数超过 40")
        refs = db.list_refs(doc_id)
        short_ids = [str(item.get("short_id") or "") for item in refs]
        if len(short_ids) != len(set(short_ids)):
            reasons.append("短引用 short_id 重复")
        facts = db.list_facts(doc_id)
        derived = [
            item
            for item in facts
            if "derived_cost_" in str(item.get("fact_id") or "")
            or str(item.get("data_source") or "") == "xbrl_derived"
        ]
        if derived or "derived_cost" in brief_text:
            reasons.append("出现 derived_cost 伪造事实")
        if any("xbrl_derived" in str(item.get("data_source") or "") for item in refs):
            reasons.append("refs 出现 xbrl_derived")
        balance = views.get("balance") or views.get("balance_sheet") or {}
        role = str(balance.get("role") or "")
        if ticker == "KO" and (
            "balancesheet" not in role.lower() and "financialposition" not in role.lower()
        ):
            reasons.append("KO 资产负债表命中股东权益表")
        if "shareownersequity" in role.lower() or "equity" in role.lower():
            reasons.append("资产负债表 role 含 equity")
        for key in (
            "income",
            "income_statement",
            "cashflow",
            "cash_flow_statement",
            "balance",
            "balance_sheet",
        ):
            view = views.get(key)
            if not view:
                continue
            expected = "instant" if key.startswith("balance") else "duration"
            actual = _period_type(_rows_of(view))
            if actual not in ("unknown", expected):
                reasons.append(f"{key} 期间类型 {actual} 不符合 {expected}")
    radar_path = brief_path.parent / "radar.json"
    if radar_path.exists():
        radar = json.loads(radar_path.read_text(encoding="utf-8"))
        if radar.get("ratios"):
            reasons.append("radar.json 含脆弱比率字段")

    code, _out, err = _cli(
        ["read", "search", ticker, "revenue" if market == "us" else "收入", "--period", period],
        home,
    )
    if code != 0:
        reasons.append(f"search: {err.strip()[:120]}")

    refs = [str(item.get("short_id") or "") for item in db.list_refs(doc_id)]
    refs = [ref for ref in refs if ref]
    for ref in random.Random(ticker).sample(refs, min(3, len(refs))):
        code, _out, err = _cli(
            ["read", "trace", ticker, ref, "--period", period], home
        )
        if code != 0:
            reasons.append(f"trace {ref}: {err.strip()[:80]}")

    row["耗时(s)"] = round(time.perf_counter() - started, 2)
    row["校验"] = "PASS" if not reasons else "FAIL"
    row["失败原因"] = reasons
    return row


def main() -> int:
    """执行验收并打印 Markdown 汇总表。"""
    global _DATA
    cli = argparse.ArgumentParser(description="六份多市场财报验收")
    cli.add_argument(
        "--samples-dir",
        default=str(_DATA),
        help="样本根目录（需含 _SAMPLES 的六个相对路径；也支持按文件名递归的扁平 raw 目录）",
    )
    cli.add_argument("--home", default="", help="独立状态 home；缺省时自动创建临时目录")
    args = cli.parse_args()
    _DATA = Path(args.samples_dir).expanduser().resolve()
    created_home = not args.home
    home = (
        Path(tempfile.mkdtemp(prefix="finreport_accept_"))
        if created_home
        else Path(args.home).expanduser().resolve()
    )
    try:
        rows = [_check(sample, home) for sample in _SAMPLES]
        columns = (
            "公司",
            "市场",
            "行业/格式",
            "原始Tokens",
            "压缩Tokens",
            "压缩率",
            "全文压缩率",
            "briefTokens",
            "异动条数",
            "耗时(s)",
            "质量状态",
            "校验",
        )
        print("| " + " | ".join(columns) + " |")
        print("| " + " | ".join(":---" for _ in columns) + " |")
        for row in rows:
            print("| " + " | ".join(str(row.get(column, "")) for column in columns) + " |")
        for row in rows:
            if row["校验"] == "FAIL":
                print(f"- {row['公司']} 失败原因: " + "；".join(row["失败原因"]))
            if row["质量告警"]:
                print(f"- {row['公司']} 质量告警: " + "；".join(row["质量告警"]))
        return 0 if all(row["校验"] == "PASS" for row in rows) else 1
    finally:
        if created_home:
            shutil.rmtree(home, ignore_errors=True)


__all__: list[str] = []


if __name__ == "__main__":
    raise SystemExit(main())
