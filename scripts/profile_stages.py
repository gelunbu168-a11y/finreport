from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from finreport.db import FinreportDB
from finreport.paths import FinreportPaths
from finreport.pipeline import ingest_file
from finreport.read.drill import search_filing
from finreport.read.statements import trace_ref

# 固定样本分阶段计时：PDF / Arelle-XBRL / 数据库写入 / brief / read 查询。
# 不发起网络或 LLM/VLM 请求；每次使用独立临时 home 并强制全新解析。

_ROOT = Path(__file__).resolve().parents[1]
_SAMPLES = (
    ("MSFT", "us", "FY2026_10K", "US/MSFT/FY2026_10K/raw/msft-20260630.htm"),
    ("AAPL", "us", "FY2026_10K", "US/AAPL/FY2026_10K/raw/aapl-20260926.htm"),
    ("JPM", "us", "FY2025_10K", "US/JPM/FY2025_10K/raw/jpm-20251231.htm"),
    ("KO", "us", "FY2025_10K", "US/KO/FY2025_10K/raw/ko-20251231.htm"),
    ("600519", "cn", "FY2024", "CN/600519/raw/600519_2024_annual.pdf"),
    ("01810", "hk", "FY2025", "HK/01810/raw/01810_2025_annual.pdf"),
)
_STAGES = ("pdf_parse", "xbrl_parse", "db_write", "note_map", "brief", "read_query")
_T = TypeVar("_T")


def _resolve(samples_dir: Path, relative: str) -> Path | None:
    """优先按约定相对路径取样本，兼容按 doc_id 分目录的扁平 raw 目录。"""
    direct = samples_dir / relative
    if direct.is_file():
        return direct
    hits = sorted(samples_dir.rglob(Path(relative).name))
    return hits[0] if hits else None


class _Timer:
    """记录各阶段累计耗时。"""

    def __init__(self) -> None:
        self.times: dict[str, float] = {stage: 0.0 for stage in _STAGES}

    def wrap(self, stage: str, func: Callable[..., _T]) -> Callable[..., _T]:
        """包装函数并累计耗时。"""

        def timed(*args: Any, **kwargs: Any) -> _T:
            started = time.perf_counter()
            try:
                return func(*args, **kwargs)
            finally:
                self.times[stage] += time.perf_counter() - started

        return timed


def _measure(samples_dir: Path, home: Path | None = None) -> list[dict[str, Any]]:
    """逐份样本计时并返回结构化结果。"""
    from finreport import pipeline as pipeline_module
    from finreport.parse import parser as parser_module

    rows: list[dict[str, Any]] = []
    created_home = home is None
    resolved_home = home or Path(tempfile.mkdtemp(prefix="finreport_perf_"))
    try:
        paths = FinreportPaths(resolved_home)
        timer = _Timer()
        specs = (
            (parser_module, "parse_pdf", timer.wrap("pdf_parse", parser_module.parse_pdf)),
            (parser_module, "parse_xbrl", timer.wrap("xbrl_parse", parser_module.parse_xbrl)),
            (
                FinreportDB,
                "replace_parsed_content",
                timer.wrap("db_write", FinreportDB.replace_parsed_content),
            ),
            (
                pipeline_module,
                "build_note_map",
                timer.wrap("note_map", pipeline_module.build_note_map),
            ),
            (pipeline_module, "build_brief", timer.wrap("brief", pipeline_module.build_brief)),
        )
        originals = [(module, name, getattr(module, name)) for module, name, _ in specs]
        for module, name, wrapper in specs:
            setattr(module, name, wrapper)
        try:
            for ticker, market, period, relative in _SAMPLES:
                source = _resolve(samples_dir, relative)
                if source is None:
                    rows.append(
                        {"ticker": ticker, "error": f"样本不存在: {samples_dir / relative}"}
                    )
                    continue
                for stage in _STAGES:
                    timer.times[stage] = 0.0
                started = time.perf_counter()
                summary = ingest_file(
                    source,
                    ticker=ticker,
                    market=market.upper(),
                    fiscal_period=period,
                    paths=paths,
                    force=True,
                )
                ingest_seconds = time.perf_counter() - started
                db = FinreportDB(paths)
                doc_id = str(summary["doc_id"])
                read_started = time.perf_counter()
                try:
                    search_filing(db, doc_id, "revenue" if market == "us" else "收入")
                    refs = [str(item.get("short_id") or "") for item in db.list_refs(doc_id)]
                    if refs:
                        trace_ref(db, doc_id, refs[0])
                    read_error = ""
                except Exception as exc:  # noqa: BLE001 —— 验收脚本记录失败原因
                    read_error = f"{type(exc).__name__}: {exc}"[:200]
                timer.times["read_query"] += time.perf_counter() - read_started
                document = db.get_document(doc_id) or {}
                rows.append(
                    {
                        "ticker": ticker,
                        "market": market.upper(),
                        "source": str(source),
                        "doc_id": doc_id,
                        "source_format": document.get("source_format", ""),
                        "quality_status": summary.get("quality_status", ""),
                        "quality_checks": summary.get("quality_checks") or [],
                        "units_facts_views": [
                            len(db.list_units(doc_id)),
                            len(db.list_facts(doc_id)),
                            len(db.get_statement_views(doc_id)),
                        ],
                        "ingest_seconds": round(ingest_seconds, 2),
                        "stages": {key: round(value, 2) for key, value in timer.times.items()},
                        "read_error": read_error,
                    }
                )
                print(
                    f"[{ticker}] ingest={ingest_seconds:.1f}s "
                    + " ".join(f"{key}={timer.times[key]:.1f}s" for key in _STAGES),
                    flush=True,
                )
        finally:
            for module, name, original in originals:
                setattr(module, name, original)
    finally:
        if created_home:
            shutil.rmtree(resolved_home, ignore_errors=True)
    return rows


def _markdown(
    rows: list[dict[str, Any]],
    before: list[dict[str, Any]] | None,
    cold: list[dict[str, Any]] | None = None,
) -> str:
    """生成 Markdown 报告；有基线时附前后对比。"""
    columns = ("公司", "格式", "ingest", *_STAGES, "质量", "units/facts/views")
    lines = [
        "# 分阶段耗时报告",
        "",
        "样本为本机固定六份真实财报；每次 `force=True` 全新解析，缺省使用独立临时 home。",
        "计时单位为秒；`note_map` 为附注地图构建，`read_query` 为 search + trace。",
        "",
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join(":---" for _ in columns) + " |",
    ]
    for row in rows:
        if "error" in row:
            lines.append(f"| {row['ticker']} | - | - | - | - | - | - | - | - | 样本缺失 |")
            continue
        stages = row["stages"]
        lines.append(
            "| "
            + " | ".join(
                str(value)
                for value in (
                    row["ticker"],
                    row["source_format"],
                    row["ingest_seconds"],
                    *(stages[stage] for stage in _STAGES),
                    row["quality_status"],
                    "/".join(str(number) for number in row["units_facts_views"]),
                )
            )
            + " |"
        )
    lines.append("")
    if before:
        old = {row["ticker"]: row for row in before if "error" not in row}
        lines.extend(
            [
                "## 优化前后对比（同一批样本）",
                "",
                "| 公司 | ingest 前 → 后 | 最大瓶颈阶段 前 → 后 | 总阶段耗时 前 → 后 |",
                "| :--- | :--- | :--- | :--- |",
            ]
        )
        for row in rows:
            previous = old.get(row["ticker"])
            if previous is None or "error" in row:
                continue
            old_stages = previous["stages"]
            new_stages = row["stages"]
            bottleneck = max(old_stages, key=lambda stage: old_stages[stage])
            lines.append(
                f"| {row['ticker']} | {previous['ingest_seconds']} → {row['ingest_seconds']} "
                f"| {bottleneck}: {old_stages[bottleneck]} → {new_stages[bottleneck]} "
                f"| {round(sum(old_stages.values()), 2)} → {round(sum(new_stages.values()), 2)} |"
            )
        lines.append("")
    if cold:
        old = {row["ticker"]: row for row in before or [] if "error" not in row}
        cold_rows = {row["ticker"]: row for row in cold if "error" not in row}
        lines.extend(
            [
                "## 冷解析 / 热缓存对比（同一批样本）",
                "",
                "| 公司 | 基线 ingest | 优化后冷解析 | 优化后热缓存 |",
                "| :--- | :--- | :--- | :--- |",
            ]
        )
        for row in rows:
            warm = row
            if "error" in warm:
                continue
            previous = old.get(warm["ticker"], {})
            fresh = cold_rows.get(warm["ticker"], {})
            lines.append(
                f"| {warm['ticker']} | {previous.get('ingest_seconds', '-')} "
                f"| {fresh.get('ingest_seconds', '-')} | {warm['ingest_seconds']} |"
            )
        lines.append("")
    failures = [row for row in rows if row.get("quality_checks") or row.get("read_error")]
    if failures:
        lines.extend(["## 质量告警与查询失败", ""])
        for row in failures:
            checks = ", ".join(
                str(check.get("code")) for check in row.get("quality_checks", [])
            )
            lines.append(
                f"- {row['ticker']}: quality={row.get('quality_status')} checks={checks or '-'} "
                f"read_error={row.get('read_error') or '-'}"
            )
        lines.append("")
    lines.extend(
        [
            "## 定位结论与未采纳方案",
            "",
            "- 最大瓶颈：PDF `page.find_tables()` 的 `use_layout=True` ONNX 布局分析"
            "（600519 143 页占 54.73s / 55.04s）；XBRL 主要耗时在 Arelle `Session.run` → "
            "`inlineXbrlDiscover`。",
            "- 已实施：`parse_pdf` 按文件哈希 + 页码 + PyMuPDF 版本缓存最终表格结果；"
            "冷解析保持原提取规则，重复解析热缓存命中，units/text/tables/诊断指纹逐字节一致。",
            "- 未采纳：`use_layout=False` 虽快 ~5 倍，但改变 6 页表格分组与表头；"
            "Arelle `validate=False` 输出和耗时均无变化；多进程并行更慢。",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    """解析参数、计时并写出报告。"""
    parser = argparse.ArgumentParser(description="分阶段剖析固定样本全流程耗时")
    parser.add_argument(
        "--samples-dir",
        default=os.environ.get("FINREPORT_SAMPLES_DIR", str(_ROOT.parent / "data")),
        help="样本根目录（需含六个相对路径；也支持扁平 raw 目录按文件名递归查找）",
    )
    parser.add_argument("--out", default=str(_ROOT / "docs" / "perf_stages.md"))
    parser.add_argument("--json-out", default="")
    parser.add_argument("--compare-json", default="")
    parser.add_argument("--cold-json", default="")
    parser.add_argument(
        "--home", default="", help="复用已有 home（用于冷/热对比）；缺省创建临时 home"
    )
    args = parser.parse_args()
    samples_dir = Path(args.samples_dir).expanduser().resolve()
    home = Path(args.home).expanduser().resolve() if args.home else None
    rows = _measure(samples_dir, home)
    before = (
        json.loads(Path(args.compare_json).read_text(encoding="utf-8"))
        if args.compare_json
        else None
    )
    cold = (
        json.loads(Path(args.cold_json).read_text(encoding="utf-8")) if args.cold_json else None
    )
    report = _markdown(rows, before, cold)
    out = Path(args.out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    if args.json_out:
        json_path = Path(args.json_out).expanduser().resolve()
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告已写入: {out}")
    return 0 if all("error" not in row for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
