from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .db import FinreportDB
from .fetch import download_company
from .fetch.ticker import detect_market
from .llm_router import LlmRouteConfig, classify_document_sections
from .parse import parse_document
from .paths import FinreportPaths
from .read.brief import build_brief
from .read.note_map import build_note_map

# 极薄串联管道：只编排 parse → note_map → brief，不承载业务逻辑。


def _summary(brief: Any, parsed: dict[str, Any]) -> dict[str, Any]:
    """生成 ≤4 KB 的入库摘要。"""
    payload = {
        "doc_id": parsed["doc_id"],
        "source_format": parsed["source_format"],
        "success": True,
        "quality_status": parsed.get("quality_status", ""),
        "quality_checks": parsed.get("quality_checks") or [],
        "brief_tokens": brief.est_tokens,
        "alerts_count": len(brief.alerts),
        "compression": brief.compression,
        "brief_path": brief.brief_path,
        "warnings": brief.warnings[:3],
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > 4096:
        payload["warnings"] = ["摘要超限已截断"]
        payload["compression"] = {}
    return payload


def _llm_config(
    base_url: str | None, model: str | None, reasoning_effort: str | None
) -> LlmRouteConfig:
    """按环境变量或显式参数构造 LLM 配置。"""
    return LlmRouteConfig.from_env(base_url, None, model, reasoning_effort)


def _quality_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总逐条质量门禁；不把质量失败伪装成下载失败。"""
    statuses = {
        str(item.get("quality_status") or "PASS")
        for item in items
        if item.get("status") == "ingested"
    }
    status = "FAIL" if "FAIL" in statuses else "WARNING" if "WARNING" in statuses else "PASS"
    checks: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for item in items:
        for check in item.get("quality_checks") or []:
            key = (check.get("code"), check.get("status"), check.get("message"))
            if key in seen:
                continue
            seen.add(key)
            checks.append(check)
            if len(checks) >= 8:
                break
        if len(checks) >= 8:
            break
    return {
        "quality_status": status,
        "quality_failed": status == "FAIL",
        "quality_failure_count": sum(
            1
            for item in items
            if item.get("status") == "ingested" and item.get("quality_status") == "FAIL"
        ),
        "quality_warning_count": sum(
            1
            for item in items
            if item.get("status") == "ingested" and item.get("quality_status") == "WARNING"
        ),
        "quality_checks": checks,
    }


def ingest_file(
    path: str | Path,
    *,
    ticker: str | None = None,
    market: str | None = None,
    fiscal_period: str | None = None,
    report_type: str | None = None,
    source_url: str | None = None,
    paths: FinreportPaths | None = None,
    force: bool = False,
    online: bool = False,
    max_tokens: int = 6000,
    llm_route: bool = False,
    llm_base_url: str | None = None,
    llm_model: str | None = None,
    llm_reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """单文件入库：parse → note_map → 可选 LLM 分类 → brief。"""
    resolved = paths or FinreportPaths()
    resolved.ensure()
    source = Path(path).expanduser().resolve()
    db = FinreportDB(resolved)
    parsed = parse_document(
        source,
        db=db,
        paths=resolved,
        ticker=ticker or "",
        market=market or "",
        fiscal_period=fiscal_period or "",
        report_type=report_type,
        source_url=source_url,
        force=force,
        online=online,
        llm_route=llm_route,
        llm_config=_llm_config(llm_base_url, llm_model, llm_reasoning_effort)
        if llm_route
        else None,
        rebuild_read_cache=False,
    )
    notes = build_note_map(db, parsed["doc_id"])
    if llm_route:
        config = _llm_config(llm_base_url, llm_model, llm_reasoning_effort)
        classification = classify_document_sections(
            db, parsed["doc_id"], config=config, paths=resolved
        )
        parsed["classification"] = classification
        if classification.get("entries"):
            notes = classification["entries"]
    brief = build_brief(db, parsed["doc_id"], max_tokens=max_tokens, paths=resolved, notes=notes)
    return _summary(brief, parsed)


def ingest_manifest(
    manifest_path: str | Path,
    *,
    paths: FinreportPaths | None = None,
    force: bool = False,
    online: bool = False,
    max_tokens: int = 6000,
    llm_route: bool = False,
    llm_base_url: str | None = None,
    llm_model: str | None = None,
    llm_reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """批量入库 fetch 产出的 download_manifest.json。"""
    manifest_file = Path(manifest_path).expanduser().resolve()
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    ticker = str(manifest.get("ticker") or "")
    market = str(manifest.get("market") or "")
    if not market and ticker:
        market = detect_market(ticker)
    items: list[dict[str, Any]] = []
    raw_items = manifest.get("items") or {}
    entries = raw_items.values() if isinstance(raw_items, dict) else raw_items
    for entry in entries:
        item = dict(entry or {})
        filename = str(item.get("file") or "")
        relative = str(item.get("path") or "")
        fetch_status = str(item.get("status") or "")
        if not filename or not relative:
            items.append(
                {
                    "file": filename,
                    "path": relative,
                    "status": "failed",
                    "error": "manifest 条目缺少 file 或 path",
                }
            )
            continue
        source = (manifest_file.parent / relative).resolve()
        try:
            source.relative_to(manifest_file.parent)
        except ValueError:
            items.append(
                {
                    "file": filename,
                    "path": relative,
                    "status": "failed",
                    "error": "path 越出 manifest 目录",
                }
            )
            continue
        if fetch_status in {"failed", "invalid_pdf"}:
            items.append(
                {
                    "file": filename,
                    "path": relative,
                    "status": "failed",
                    "fetch_status": fetch_status,
                }
            )
            continue
        if not source.is_file():
            items.append({"file": filename, "path": relative, "status": "missing"})
            continue
        report_type = str(
            item.get("type")
            or ("quarterly" if str(item.get("form") or "").upper() == "10-Q" else "annual")
        )
        summary = ingest_file(
            source,
            ticker=ticker,
            market=market,
            fiscal_period=str(item.get("fiscal_period") or ""),
            report_type=report_type,
            source_url=str(item.get("source_url") or "") or None,
            paths=paths,
            force=force,
            online=online,
            max_tokens=max_tokens,
            llm_route=llm_route,
            llm_base_url=llm_base_url,
            llm_model=llm_model,
            llm_reasoning_effort=llm_reasoning_effort,
        )
        summary["status"] = "ingested"
        summary["fetch_status"] = fetch_status
        summary["path"] = relative
        items.append(summary)
    ingested_count = sum(1 for item in items if item.get("status") == "ingested")
    missing_count = sum(1 for item in items if item.get("status") == "missing")
    failed_fetch_statuses = {"failed", "invalid_pdf", "downloaded_with_errors"}
    failed_count = sum(
        1
        for item in items
        if item.get("status") == "failed" or item.get("fetch_status") in failed_fetch_statuses
    )
    return {
        "ticker": ticker,
        "market": market,
        "count": len(items),
        "ingested_count": ingested_count,
        "missing_count": missing_count,
        "failed_count": failed_count,
        "success": bool(items) and missing_count == 0 and failed_count == 0,
        **_quality_summary(items),
        "items": items,
    }


def run_company(
    ticker: str,
    *,
    years: set[int] | None = None,
    types: list[str] | None = None,
    latest_only: bool = False,
    paths: FinreportPaths | None = None,
    force: bool = False,
    online: bool = False,
    max_tokens: int = 6000,
    llm_route: bool = False,
    llm_base_url: str | None = None,
    llm_model: str | None = None,
    llm_reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """一键下载并入库。"""
    resolved = paths or FinreportPaths()
    resolved.ensure()
    fetched = download_company(
        ticker,
        years=years,
        types=types,
        out_root=None,
        latest_only=latest_only,
        force=force,
        paths=resolved,
    )
    ingested = ingest_manifest(
        fetched["manifest_path"],
        paths=resolved,
        force=force,
        online=online,
        max_tokens=max_tokens,
        llm_route=llm_route,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
        llm_reasoning_effort=llm_reasoning_effort,
    )
    return {
        "ticker": fetched["ticker"],
        "market": fetched["market"],
        "manifest_path": fetched["manifest_path"],
        "success": bool(ingested.get("success")),
        **{
            key: ingested.get(key)
            for key in (
                "quality_status",
                "quality_failed",
                "quality_failure_count",
                "quality_warning_count",
                "quality_checks",
            )
        },
        "ingested": ingested,
    }


__all__ = ["ingest_file", "ingest_manifest", "run_company"]
