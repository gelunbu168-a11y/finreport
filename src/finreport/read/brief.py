from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..db import FinreportDB
from ..paths import FinreportPaths
from ..text_norm import estimate_tokens, truncate_to_tokens
from .note_map import build_note_map
from .radar import analyze_radar
from .statements import build_compact_statements

# 四段式最小 Token 首读包；原子落盘 5 个文件，默认 stdout ≤4 KB。

_SECTIONS = (
    "## 1. 文档概览与完备度",
    "## 2. 纯数学异动雷达（财务比率请由分析 Agent 用 Python 按原表核算）",
    "## 3. 压缩三大报表",
    "## 4. 全书目录与附注地图",
)


@dataclass
class BriefSummary:
    """首读包摘要。"""

    doc_id: str
    title: str = ""
    period: str = ""
    currency: str = ""
    facts: list[dict[str, Any]] = field(default_factory=list)
    alerts: list[dict[str, Any]] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    est_tokens: int = 0
    out_dir: str = ""
    brief_path: str = ""
    note_map_path: str = ""
    radar_path: str = ""
    meta_path: str = ""
    ref_map_path: str = ""
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)
    compression: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """转 JSON。"""
        return asdict(self)


def _write_json(path: Path, payload: Any) -> None:
    """原子写 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    temp.replace(path)


def _fit(sections: list[str], max_tokens: int) -> tuple[str, bool]:
    """按预算压缩四节。"""
    sizes = [estimate_tokens(section) for section in sections]
    if sum(sizes) <= max_tokens:
        return "\n\n".join(sections), False
    budgets = [
        max(120, max_tokens // 8),
        max(200, max_tokens // 3),
        max(200, max_tokens // 2),
        max(120, max_tokens // 6),
    ]
    fitted: list[str] = []
    truncated = False
    for section, budget in zip(sections, budgets, strict=False):
        text, was_truncated = truncate_to_tokens(section, budget)
        fitted.append(text)
        truncated = truncated or was_truncated
    result = "\n\n".join(fitted)
    if estimate_tokens(result) > max_tokens:
        result, was_truncated = truncate_to_tokens(result, max_tokens)
        truncated = truncated or was_truncated
    return result, truncated


def build_brief(
    db: FinreportDB,
    doc_id: str,
    *,
    out_dir: str | Path | None = None,
    max_tokens: int = 6000,
    paths: FinreportPaths | None = None,
    notes: list[dict[str, Any]] | None = None,
) -> BriefSummary:
    """生成 brief.md 与四个机器可读文件；外部提供 notes 时不重复构建。"""
    resolved_paths = paths or FinreportPaths()
    directory = Path(out_dir) if out_dir else resolved_paths.pack_dir(doc_id)
    directory.mkdir(parents=True, exist_ok=True)
    doc = db.get_document(doc_id) or {}
    units = db.list_units(doc_id)
    compact = build_compact_statements(db, doc_id, units=units)
    if notes is None:
        notes = build_note_map(db, doc_id, units=units)
    radar = analyze_radar(doc_id, compact.lines, currency=compact.currency)
    ocr_pages = [unit["page_number"] for unit in units if unit.get("is_ocr_placeholder")]

    overview = "\n".join(
        (
            _SECTIONS[0],
            f"- 文档：{doc.get('filename', '')} | 市场：{doc.get('market', '')} | "
            f"格式：{doc.get('source_format', '')}",
            f"- 币种：{compact.currency or '未识别'} | units：{len(units)} | "
            f"质量：{doc.get('quality_status', '')}",
            f"- 未补读 OCR 页：{len(ocr_pages)}",
        )
    )
    radar_lines = [
        _SECTIONS[1],
        "> 本节只做纯数学异动扫描；财务比率请由分析 Agent 用 Python 按原表数字现场核算。",
    ]
    for statement, metrics in radar.metrics.items():
        radar_lines.append(
            f"- {statement}: 行 {metrics['row_count']} / 期 {len(metrics['periods'])} / "
            f"最大体量 {metrics['max_abs_label']} ({metrics['max_abs_ref']})"
        )
    for alert in radar.alerts:
        radar_lines.append(
            f"- {alert.severity} | {alert.statement} | {alert.label} | {alert.code} | "
            f"{alert.change_pct} | 占比 {alert.share_of_base:.1%} | `{alert.suggested_cmd}`"
        )
    note_lines = [_SECTIONS[3]]
    semantic = [note for note in notes if note.get("source") == "llm_semantic"]
    if semantic:
        visible = [note for note in semantic if note.get("importance") in {"high", "medium"}]
        hidden = [note for note in semantic if note.get("importance") in {"low", "boilerplate"}]
        note_lines.extend(
            f"- {note['note_id']} | {note.get('category', 'other')} | {note['title']} | "
            f"p{note.get('page_start', '-')} | {note.get('summary', '')}"
            for note in visible[:60]
        )
        hidden_pages = sum(
            max(0, int(note.get("page_end") or 0) - int(note.get("page_start") or 0) + 1)
            for note in hidden
        )
        note_lines.append(
            f"- 已折叠 {len(hidden)} 个低价值块 / {hidden_pages} 页；"
            "finreport read map <target> --importance all 查看全部"
        )
    else:
        note_lines.extend(
            f"- {note['note_id']} | {note['title']} | p{note.get('page_start', '-')}"
            for note in notes[:60]
        )
    sections = [
        overview,
        "\n".join(radar_lines),
        f"{_SECTIONS[2]}\n{compact.statements_markdown}",
        "\n".join(note_lines),
    ]
    content, truncated = _fit(sections, max_tokens)

    brief_path = directory / "brief.md"
    temp = brief_path.with_suffix(".md.tmp")
    temp.write_text(content, encoding="utf-8")
    temp.replace(brief_path)
    radar_payload = radar.to_dict()
    radar_payload["table_summary"] = radar.metrics
    _write_json(directory / "radar.json", radar_payload)
    _write_json(directory / "note_map.json", {"doc_id": doc_id, "notes": notes})
    _write_json(directory / "ref_map.json", {"doc_id": doc_id, "refs": db.list_refs(doc_id)})
    brief_tokens = estimate_tokens(content)
    doc_total_tokens = sum(int(unit.get("est_tokens") or 0) for unit in units)
    full_saved = round((1 - brief_tokens / doc_total_tokens) * 100, 1) if doc_total_tokens else 0.0
    compression = dict(compact.compression)
    compression.update(
        {
            "doc_total_tokens": doc_total_tokens,
            "brief_tokens": brief_tokens,
            "full_saved_pct": full_saved,
        }
    )
    meta = {
        "doc_id": doc_id,
        "title": doc.get("filename", ""),
        "period": doc.get("fiscal_period", ""),
        "currency": compact.currency,
        "est_tokens": brief_tokens,
        "compression": compression,
        "alerts_count": len(radar.alerts),
        "warnings": compact.warnings[:10],
    }
    _write_json(directory / "brief_meta.json", meta)
    return BriefSummary(
        doc_id=doc_id,
        title=meta["title"],
        period=meta["period"],
        currency=compact.currency,
        facts=[asdict(line) for line in compact.lines],
        alerts=[alert.to_dict() for alert in radar.alerts],
        est_tokens=meta["est_tokens"],
        out_dir=str(directory),
        brief_path=str(brief_path),
        note_map_path=str(directory / "note_map.json"),
        radar_path=str(directory / "radar.json"),
        meta_path=str(directory / "brief_meta.json"),
        ref_map_path=str(directory / "ref_map.json"),
        truncated=truncated,
        warnings=compact.warnings,
        compression=compression,
    )


__all__ = ["BriefSummary", "build_brief"]
