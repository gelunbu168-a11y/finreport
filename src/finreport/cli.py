from __future__ import annotations

# ruff: noqa: E501 —— CLI 声明式参数表以可读性为优先，单行略长但不拆分。
import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .db import FinreportDB
from .fetch import download_company
from .llm_router import LlmRouteConfig, classify_document_sections
from .parse import parse_document
from .paths import FinreportPaths
from .pipeline import ingest_file, ingest_manifest, run_company
from .read.brief import build_brief
from .read.compare import compare_filings
from .read.drill import read_note, read_pages, read_section, search_filing
from .read.statements import trace_ref

# 统一 CLI：stdout 紧凑 JSON；错误脱敏写 stderr；--home 覆盖环境变量。

_S = {"action": "store_true"}
_I = {"type": int}
_I6000 = {"type": int, "default": 6000}
_T = [("target", {}), ("--period", {})]
_V = [("--vlm-base-url", {}), ("--vlm-model", {}), ("--vlm-reasoning-effort", {})]
_LLM = [("--llm-route", _S), ("--llm-base-url", {}), ("--llm-model", {}), ("--llm-reasoning-effort", {})]
_TOP = {
    "fetch": [("ticker", {}), ("--years", {}), ("--types", {"nargs": "+"}), ("--latest", _S), ("--out", {}), ("--force", _S), ("--r-files", _S)],
    "parse": [("path", {}), ("--ticker", {}), ("--period", {}), ("--market", {"choices": ["cn", "hk", "us"]}), ("--report-type", {"choices": ["annual", "quarterly"]}), ("--force", _S), ("--online", _S)] + _LLM,
    "ingest": [("file_or_manifest", {}), ("--ticker", {}), ("--period", {}), ("--market", {"choices": ["cn", "hk", "us"]}), ("--report-type", {"choices": ["annual", "quarterly"]}), ("--force", _S), ("--online", _S), ("--max-tokens", _I6000)] + _LLM,
    "run": [("ticker", {}), ("--years", {}), ("--types", {"nargs": "+"}), ("--latest", _S), ("--force", _S), ("--online", _S), ("--max-tokens", _I6000)] + _LLM,
    "read": [],
}
_READ = {
    "filings": [("--ticker", {})],
    "index": _T + _V,
    "brief": _T + [("--out", {}), ("--max-tokens", _I6000), ("--full-json", _S)],
    "map": _T + [("--importance", {"choices": ["high", "medium", "low", "boilerplate", "all"]}), ("--category", {}), ("--only-notes", _S)],
    "classify": _T + [("--llm-base-url", {}), ("--llm-model", {}), ("--llm-reasoning-effort", {})],
    "section": _T + [("--id", {}), ("--category", {}), ("--max-tokens", _I6000), ("--lazy-vlm", _S)] + _V,
    "search": _T + [("query", {}), ("--top-k", {"type": int, "default": 8}), ("--max-tokens", {"type": int, "default": 2000})],
    "note": _T + [("note_ref", {}), ("--max-tokens", _I6000), ("--lazy-vlm", _S)] + _V,
    "pages": _T + [("page_spec", {}), ("--max-tokens", _I6000), ("--lazy-vlm", _S)] + _V,
    "trace": _T + [("ref_id", {})],
    "compare": [("targets", {"nargs": "*"}), ("--ticker", {}), ("--years", {}), ("--statement", {"choices": ["income", "balance", "cashflow"], "default": "income"}), ("--max-tokens", {"type": int, "default": 3000})],
}


def _json(payload: Any) -> str:
    """紧凑 JSON 序列化。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _emit(payload: Any) -> None:
    """输出一行 JSON。"""
    print(_json(payload))


_FAILURE_STATUSES = {"missing", "failed", "invalid_pdf", "downloaded_with_errors"}


def _has_failure(payload: Any) -> bool:
    """递归判定业务结果中是否存在失败或缺失项。"""
    if isinstance(payload, dict):
        if payload.get("success") is False:
            return True
        if payload.get("quality_status") == "FAIL" or payload.get("quality_failed") is True:
            return True
        for key in ("status", "fetch_status"):
            if payload.get(key) in _FAILURE_STATUSES:
                return True
        return any(_has_failure(value) for value in payload.values())
    if isinstance(payload, (list, tuple)):
        return any(_has_failure(value) for value in payload)
    return False


def _safe(exc: Exception) -> str:
    """错误脱敏，不回显密钥。"""
    message = str(exc)
    for name in ("DOCPARSE_VLM_API_KEY", "FINREPORT_API_KEY", "FINREPORT_LLM_API_KEY"):
        if secret := os.environ.get(name):
            message = message.replace(secret, "***")
    return message[:500]


def _years(raw: str | None) -> set[int] | None:
    """逗号分隔年份。"""
    return {int(part) for part in (raw or "").split(",") if part.strip().isdigit()} or None


def _vlm(args: argparse.Namespace) -> dict[str, Any] | None:
    """仅收集显式 VLM 配置；密钥仍只从环境变量读取。"""
    config = {"base_url": getattr(args, "vlm_base_url", None), "model": getattr(args, "vlm_model", None), "reasoning_effort": getattr(args, "vlm_reasoning_effort", None)}
    return {key: value for key, value in config.items() if value} or None


def _llm(args: argparse.Namespace) -> LlmRouteConfig:
    """仅收集显式 LLM 参数；密钥仍只从环境变量读取。"""
    return LlmRouteConfig.from_env(getattr(args, "llm_base_url", None), None, getattr(args, "llm_model", None), getattr(args, "llm_reasoning_effort", None))

def _add(parser: argparse.ArgumentParser, specs: list[tuple[str, dict[str, Any]]]) -> None:
    """按 (名称, kwargs) 规格批量添加参数。"""
    for name, kwargs in specs:
        parser.add_argument(name, **kwargs)


def _parser() -> argparse.ArgumentParser:
    """构造命令行解析器。"""
    parser = argparse.ArgumentParser(prog="finreport")
    parser.add_argument("--home")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, specs in _TOP.items():
        _add(sub.add_parser(name), specs)
    read_sub = sub.choices["read"].add_subparsers(dest="read_command", required=True)
    for name, specs in _READ.items():
        _add(read_sub.add_parser(name), specs)
    return parser


def _read(args: argparse.Namespace, paths: FinreportPaths) -> Any:
    """分发 read 子命令。"""
    db = FinreportDB(paths.ensure())
    command = args.read_command
    if command == "filings":
        return {"filings": db.list_documents(ticker=args.ticker)}
    doc_id = db.resolve_doc_id(args.target, period=getattr(args, "period", None)) if hasattr(args, "target") else ""
    if command == "index":
        return {"doc_id": doc_id, "document": db.get_document(doc_id), "units": len(db.list_units(doc_id))}
    if command == "brief":
        brief = build_brief(db, doc_id, out_dir=args.out, max_tokens=args.max_tokens, paths=paths)
        return brief.to_dict() if args.full_json else {"doc_id": doc_id, "brief_path": brief.brief_path, "est_tokens": brief.est_tokens, "alerts_count": len(brief.alerts), "warnings": brief.warnings[:3]}
    if command == "map":
        notes = db.list_notes(doc_id, importance=getattr(args, "importance", None), category=getattr(args, "category", None), only_notes=getattr(args, "only_notes", False))
        return {"doc_id": doc_id, "notes": notes}
    if command == "classify":
        result = classify_document_sections(db, doc_id, config=_llm(args), paths=paths)
        return {key: value for key, value in result.items() if key != "entries"}
    if command == "section":
        return read_section(db, paths, doc_id, section_id=getattr(args, "id", None), category=getattr(args, "category", None), max_tokens=args.max_tokens, lazy_vlm=args.lazy_vlm, vlm_config=_vlm(args)).to_dict()
    if command == "search":
        return {"doc_id": doc_id, **search_filing(db, doc_id, args.query, top_k=args.top_k, max_tokens=args.max_tokens)}
    if command == "note":
        return read_note(db, doc_id, args.note_ref, max_tokens=args.max_tokens, lazy_vlm=args.lazy_vlm, vlm_config=_vlm(args)).to_dict()
    if command == "pages":
        return read_pages(db, doc_id, args.page_spec, max_tokens=args.max_tokens, lazy_vlm=args.lazy_vlm, vlm_config=_vlm(args)).to_dict()
    if command == "trace":
        return trace_ref(db, doc_id, args.ref_id)
    if command == "compare":
        targets = list(args.targets or [])
        if args.ticker and args.years:
            targets = [db.resolve_doc_id(args.ticker, period=f"FY{year}") for year in sorted(_years(args.years) or set())]
        return compare_filings(db, targets, statement=args.statement, max_tokens=args.max_tokens).to_dict()
    raise ValueError(f"未知 read 子命令：{command}")


def _execute(args: argparse.Namespace, paths: FinreportPaths) -> Any:
    """按顶层命令分发。"""
    if args.command == "fetch":
        return download_company(args.ticker, years=_years(args.years), types=args.types or ["annual"], out_root=args.out or None, paths=paths, latest_only=args.latest, force=args.force, include_r_files=args.r_files)
    if args.command == "parse":
        db = FinreportDB(paths.ensure())
        return parse_document(Path(args.path).expanduser().resolve(), db=db, paths=paths, ticker=args.ticker or "", market=(args.market or "").upper(), fiscal_period=args.period or "", report_type=getattr(args, "report_type", "") or None, force=args.force, online=args.online, llm_route=getattr(args, "llm_route", False), llm_config=_llm(args) if getattr(args, "llm_route", False) else None)
    if args.command == "ingest":
        source = Path(args.file_or_manifest).expanduser().resolve()
        if source.name == "download_manifest.json":
            return ingest_manifest(source, paths=paths, force=args.force, online=args.online, max_tokens=args.max_tokens, llm_route=args.llm_route, llm_base_url=args.llm_base_url, llm_model=args.llm_model, llm_reasoning_effort=args.llm_reasoning_effort)
        return ingest_file(source, ticker=args.ticker, market=(args.market or "").upper() or None, fiscal_period=args.period, report_type=getattr(args, "report_type", "") or None, paths=paths, force=args.force, online=args.online, max_tokens=args.max_tokens, llm_route=args.llm_route, llm_base_url=args.llm_base_url, llm_model=args.llm_model, llm_reasoning_effort=args.llm_reasoning_effort)
    if args.command == "run":
        return run_company(args.ticker, years=_years(args.years), types=args.types, latest_only=args.latest, paths=paths, force=args.force, online=args.online, max_tokens=args.max_tokens, llm_route=args.llm_route, llm_base_url=args.llm_base_url, llm_model=args.llm_model, llm_reasoning_effort=args.llm_reasoning_effort)
    if args.command == "read":
        return _read(args, paths)
    raise ValueError(f"未知命令：{args.command}")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口；成功 0，失败 1。"""
    args = _parser().parse_args(argv)
    try:
        result = _execute(args, FinreportPaths(args.home))
        _emit(result)
        return 1 if _has_failure(result) else 0
    except Exception as exc:  # noqa: BLE001 —— CLI 统一错误出口
        print(_json({"error": type(exc).__name__, "message": _safe(exc)}), file=sys.stderr)
        return 1


__all__ = ["main"]
