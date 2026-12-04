from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any

import pymupdf

from ..db import FinreportDB
from ..parse.vlm import VlmOcrConfig, parse_page_spec, parse_vlm_tables, run_vlm_ocr
from ..text_norm import estimate_tokens, truncate_to_tokens
from .note_map import resolve_note
from .statements import trace_ref  # noqa: F401 —— 对外保持 trace 入口一致

# 按需钻取：FTS、附注、页码；VLM 默认关闭且只补读指定页。

_API_KEY_ENV = "DOCPARSE_VLM_API_KEY"


@dataclass
class DrillResult:
    """钻取结果。"""

    doc_id: str
    content: str
    sources: list[dict[str, Any]] = field(default_factory=list)
    est_tokens: int = 0
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """转 JSON。"""
        return asdict(self)


def _assemble(
    doc_id: str, units: list[dict[str, Any]], max_tokens: int, heading: str
) -> DrillResult:
    """按 unit 顺序装配钻取内容。"""
    parts: list[str] = []
    sources: list[dict[str, Any]] = []
    warnings: list[str] = []
    for unit in units:
        if unit.get("is_ocr_placeholder"):
            warnings.append(f"第 {unit.get('page_number')} 页仍为 OCR 占位（未编造正文）")
            continue
        parts.append(f"### {heading} {unit.get('page_number') or unit.get('dom_path')}")
        parts.append(str(unit.get("text") or ""))
        sources.append(
            {
                "unit_index": unit.get("unit_index"),
                "page_number": unit.get("page_number"),
                "dom_path": unit.get("dom_path"),
                "data_source": unit.get("data_source"),
            }
        )
    content, truncated = truncate_to_tokens("\n".join(parts), max_tokens)
    return DrillResult(doc_id, content, sources, estimate_tokens(content), truncated, warnings)


def search_filing(
    db: FinreportDB, doc_id: str, query: str, *, top_k: int = 8, max_tokens: int = 2000
) -> dict[str, Any]:
    """繁简 FTS5 检索。"""
    hits = db.search_fts(doc_id, query, top_k=top_k)
    parts: list[str] = []
    used = 0
    for hit in hits:
        snippet = str(hit.get("text") or "")[:600]
        cost = estimate_tokens(snippet) + 2
        if used + cost > max_tokens:
            break
        parts.append(f"- p{hit.get('page_number') or '-'} {hit.get('dom_path') or ''}: {snippet}")
        used += cost
    content, truncated = truncate_to_tokens("\n".join(parts), max_tokens)
    return {
        "hits": hits,
        "total_hits": len(hits),
        "est_tokens": estimate_tokens(content),
        "truncated": truncated or len(hits) > len(parts),
        "content": content,
    }


def _lazy_repair(
    db: FinreportDB, doc_id: str, pages: list[int], *, vlm_config: dict[str, Any] | None = None
) -> list[str]:
    """仅补读指定 OCR 占位页，并立即回写 units 与 units_fts。"""
    warnings: list[str] = []
    if not pages:
        return warnings
    if not os.environ.get(_API_KEY_ENV):
        warnings.append(
            f"未设置 {_API_KEY_ENV}，未发起 VLM 请求；仅补读这些页请配置密钥并传 --lazy-vlm"
        )
        return warnings
    doc = db.get_document(doc_id) or {}
    source = (db.paths.store / str(doc.get("storage_uri") or "")).resolve()
    if not source.exists():
        warnings.append("原始 PDF 不存在，跳过 VLM 补读")
        return warnings
    config = vlm_config or {}
    vlm = VlmOcrConfig.from_env()
    vlm.pages = tuple(pages)
    if config.get("reasoning_effort") is not None:
        vlm.reasoning_effort = str(config["reasoning_effort"])
    if config.get("base_url"):
        vlm.base_url = str(config["base_url"])
    if config.get("model"):
        vlm.model = str(config["model"])
    document = pymupdf.open(str(source))
    try:
        results = run_vlm_ocr(
            document,
            file_hash=str(doc.get("file_hash") or ""),
            pages=pages,
            vlm=vlm,
            paths=db.paths,
        )
    finally:
        document.close()
    for page_number, result in results.items():
        if not result.ok:
            warnings.append(f"第 {page_number} 页 VLM 补读失败，保留 OCR 占位")
            continue
        unit = next(
            (
                item
                for item in db.get_units_by_pages(doc_id, [page_number])
                if item.get("is_ocr_placeholder")
            ),
            None,
        )
        if unit is None:
            continue
        db.update_unit_after_vlm(
            doc_id, int(unit["unit_index"]), result.markdown, parse_vlm_tables(result.markdown)
        )
    return warnings


def read_pages(
    db: FinreportDB,
    doc_id: str,
    page_spec: str,
    *,
    max_tokens: int = 4000,
    lazy_vlm: bool = False,
    vlm_config: dict[str, Any] | None = None,
) -> DrillResult:
    """按页码规格读取。"""
    pages = list(parse_page_spec(page_spec))
    units = db.get_units_by_pages(doc_id, pages)
    warnings: list[str] = []
    if lazy_vlm:
        missing = [
            int(unit["page_number"])
            for unit in units
            if unit.get("is_ocr_placeholder") and unit.get("page_number")
        ]
        warnings.extend(_lazy_repair(db, doc_id, missing, vlm_config=vlm_config))
        units = db.get_units_by_pages(doc_id, pages)
    result = _assemble(doc_id, units, max_tokens, "页")
    result.warnings.extend(warnings)
    return result


def read_section(
    db: FinreportDB,
    paths: Any,
    doc_id: str,
    *,
    section_id: str | None = None,
    category: str | None = None,
    max_tokens: int = 4000,
    lazy_vlm: bool = False,
    vlm_config: dict[str, Any] | None = None,
) -> DrillResult:
    """按语义块 ID 或标准分类读取最小可读正文。"""
    notes = db.list_notes(doc_id, category=category)
    if section_id:
        wanted = str(section_id).strip()
        notes = [
            note
            for note in notes
            if note.get("note_id") == wanted
            or (
                wanted.isdigit()
                and re.search(rf"(?<!\d){int(wanted)}(?!\d)", str(note.get("title") or ""))
            )
        ]
    if not notes:
        return DrillResult(doc_id, "", warnings=["未找到语义块，请用 finreport read map 查看"])
    chosen: list[dict[str, Any]] = []
    remaining: list[str] = []
    used = 0
    for note in notes:
        cost = int(note.get("est_tokens") or 0)
        if chosen and used + cost > max_tokens:
            remaining.append(str(note["note_id"]))
            continue
        chosen.append(note)
        used += cost
    units: list[dict[str, Any]] = []
    for note in chosen:
        units.extend(db.get_units_range(doc_id, int(note["unit_start"]), int(note["unit_end"])))
    warnings: list[str] = []
    if lazy_vlm:
        missing = [
            int(unit["page_number"])
            for unit in units
            if unit.get("is_ocr_placeholder") and unit.get("page_number")
        ]
        warnings.extend(_lazy_repair(db, doc_id, missing, vlm_config=vlm_config))
        units = []
        for note in chosen:
            units.extend(db.get_units_range(doc_id, int(note["unit_start"]), int(note["unit_end"])))
    if remaining:
        warnings.append("超出 Token 预算，剩余块：" + ",".join(remaining[:20]))
    result = _assemble(doc_id, units, max_tokens, "语义块")
    result.warnings.extend(warnings)
    result.candidates = [{"note_id": note["note_id"], "title": note["title"]} for note in chosen]
    return result


def read_note(
    db: FinreportDB,
    doc_id: str,
    note_ref: str,
    *,
    max_tokens: int = 4000,
    lazy_vlm: bool = False,
    vlm_config: dict[str, Any] | None = None,
) -> DrillResult:
    """按编号或标题读取附注。"""
    entries = resolve_note(db, doc_id, note_ref)
    if not entries:
        return DrillResult(
            doc_id, "", warnings=[f"未找到附注 {note_ref!r}，请用 finreport read map 查看"]
        )
    if len(entries) > 1:
        return DrillResult(
            doc_id,
            "",
            candidates=[
                {"note_id": item["note_id"], "title": item["title"]} for item in entries[:20]
            ],
            warnings=["匹配到多个附注，请缩小关键词或指定编号"],
        )
    entry = entries[0]
    units = db.get_units_range(doc_id, int(entry["unit_start"]), int(entry["unit_end"]))
    warnings: list[str] = []
    if lazy_vlm:
        missing = [
            int(unit["page_number"])
            for unit in units
            if unit.get("is_ocr_placeholder") and unit.get("page_number")
        ]
        warnings.extend(_lazy_repair(db, doc_id, missing, vlm_config=vlm_config))
        units = db.get_units_range(doc_id, int(entry["unit_start"]), int(entry["unit_end"]))
    result = _assemble(doc_id, units, max_tokens, "附注")
    result.warnings.extend(warnings)
    return result


__all__ = ["DrillResult", "read_note", "read_pages", "read_section", "search_filing"]
