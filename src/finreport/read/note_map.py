from __future__ import annotations

import re
from typing import Any

from ..db import FinreportDB
from ..text_norm import estimate_tokens, normalize_radicals, to_simplified

# 全书目录与附注地图：TOC 原生书签优先，正文标题扫描兜底。

TOC_STOP_RE = re.compile(
    r"综合收益|全面收益|綜合收益|權益變動|权益变动|所有者权益变动|股東權益變動|母公司|附注|附註|notes\s+to",
    re.I,
)
_NOTE_RE = re.compile(r"^\s*(?:附注|附註|note)\s*(\d{1,3})(?:\s|[.、:：])", re.I)
_TITLE_RE = re.compile(r"^\s*(?:[一二三四五六七八九十]+、|\d+[.、]|\(\d+\))?\s*(.{2,60})$")


def statement_from_title(title: str) -> str:
    """按繁简归一标题识别三大合并主表。"""
    text = to_simplified(str(title or "")).lower().replace(" ", "")
    if TOC_STOP_RE.search(text):
        return ""
    if re.search(
        r"合并利润表|合并损益表|综合损益表|consolidatedstatements?of(operations|income|profitorloss)",
        text,
    ):
        return "income"
    if re.search(
        r"合并资产负债表|合并财务状况表|综合财务状况表|consolidated(balancesheets?|statements?offinancialposition)",
        text,
    ):
        return "balance"
    if re.search(r"合并现金流量表|综合现金流量表|consolidatedstatements?ofcashflows?", text):
        return "cashflow"
    return ""


def build_note_map(
    db: FinreportDB, doc_id: str, *, units: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """构建附注地图并写回单库 notes 表。"""
    doc = db.get_document(doc_id) or {}
    notes: list[dict[str, Any]] = []
    for index, entry in enumerate(doc.get("toc_json") or []):
        notes.append(
            {
                "note_id": str(entry.get("note_id") or f"TOC-{index + 1}"),
                "title": str(entry.get("title") or ""),
                "level": int(entry.get("level") or 1),
                "kind": "toc",
                "page_start": entry.get("page_start"),
                "page_end": entry.get("page_end"),
                "unit_start": int(entry.get("unit_start") or 0),
                "unit_end": int(entry.get("unit_end") or 0),
                "est_tokens": estimate_tokens(str(entry.get("title") or "")),
                "ocr_pages_json": [],
                "ocr_status": "ready",
                "source": str(entry.get("source") or "pdf_toc"),
            }
        )

    if units is None:
        units = db.list_units(doc_id)
    for unit in units:
        text = normalize_radicals(str(unit.get("text") or ""))
        for line in text.splitlines()[:5]:
            match = _NOTE_RE.match(line)
            if not match:
                continue
            number = int(match.group(1))
            title_match = _TITLE_RE.match(line)
            title = title_match.group(1) if title_match else line.strip()
            notes.append(
                {
                    "note_id": f"N{number}",
                    "title": f"附注 {number} {title}".strip(),
                    "level": 1,
                    "kind": "note",
                    "page_start": unit.get("page_number"),
                    "page_end": unit.get("page_number"),
                    "unit_start": int(unit.get("unit_index") or 0),
                    "unit_end": int(unit.get("unit_index") or 0),
                    "est_tokens": estimate_tokens(title),
                    "ocr_pages_json": [],
                    "ocr_status": "ready",
                    "source": "pdf_body",
                }
            )
            break
    deduped: dict[str, dict[str, Any]] = {}
    for note in notes:
        deduped.setdefault(note["note_id"], note)
    result = sorted(deduped.values(), key=lambda item: (int(item["unit_start"]), item["note_id"]))
    db.replace_notes(doc_id, result)
    return result


def resolve_note(db: FinreportDB, doc_id: str, ref: str) -> list[dict[str, Any]]:
    """按编号或标题定位附注。"""
    notes = db.list_notes(doc_id)
    normalized = to_simplified(str(ref)).strip().lower()
    match = re.fullmatch(r"(?:(?:note|附註|附注)\s*)?(\d{1,3})", normalized)
    if match:
        wanted = int(match.group(1))
        exact = [
            note
            for note in notes
            if re.search(
                rf"(?:^|[^0-9]){wanted}(?:$|[^0-9])", note["note_id"] + " " + note["title"]
            )
        ]
        if exact:
            return exact
    keyword = normalized.replace("附注", "").replace("附註", "").replace("note", "").strip()
    if keyword:
        return [
            note
            for note in notes
            if note["kind"] == "note" and keyword in to_simplified(note["title"]).lower()
        ]
    return [note for note in notes if note["kind"] == "note"]


__all__ = ["TOC_STOP_RE", "build_note_map", "resolve_note", "statement_from_title"]
