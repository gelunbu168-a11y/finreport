from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..db import FinreportDB
from ..text_norm import estimate_tokens, normalize_radicals, parse_number, to_simplified
from .note_map import TOC_STOP_RE, statement_from_title

# 结构化表格直通：iXBRL 读 views/facts，PDF 读 units.tables_json，绝不反拆 Markdown。

_STATEMENTS = ("income", "balance", "cashflow")
_TITLES = {
    "income": "利润表 / 綜合損益表",
    "balance": "资产负债表 / 財務狀況表",
    "cashflow": "现金流量表 / 現金流量表",
}
_NOTE_RE = re.compile(r"(?:附注|附註|Note)\s*(\d{1,3})", re.I)
_NOTE_COL_RE = re.compile(r"附注|附註|note", re.I)
_PERIOD_RE = re.compile(r"20\d{2}|本期|上期|期末|期初|上年|本年")
_CURRENCY_RE = re.compile(
    r"人民币|人民幣|美元|美金|港元|港币|人民元|CNY|RMB|USD|HKD"
    r"|(?:单位|單位|币种|幣種)\s*[:：]?\s*元",
    re.I,
)


@dataclass
class StatementLine:
    """压缩三表的一行。"""

    statement: str
    label: str
    concept: str = ""
    values: dict[str, float | None] = field(default_factory=dict)
    unit: str = ""
    note_ref: str | None = None
    refs: dict[str, str] = field(default_factory=dict)
    data_source: str = "structured"
    abstract: bool = False
    depth: int = 0


@dataclass
class CompactStatementsResult:
    """三表压缩结果与机器可读元数据。"""

    doc_id: str
    source_format: str
    currency: str
    statements_markdown: str
    lines: list[StatementLine]
    warnings: list[str] = field(default_factory=list)
    est_tokens: int = 0
    raw_est_tokens: int = 0
    compression: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """转 JSON。"""
        return asdict(self)


def _period_key(period: Any) -> str:
    """期间稳定键；持续期间开区间 end 回退 1 天。"""
    if not isinstance(period, dict):
        return str(period or "")
    if period.get("instant"):
        return str(period["instant"])[:10]
    end = str(period.get("end") or "")
    if end.endswith("T00:00:00"):
        end = (datetime.fromisoformat(end) - timedelta(days=1)).date().isoformat()
    start = str(period.get("start") or "")
    return f"{start[:10]}~{end[:10]}" if start and end else (end[:10] or start[:10] or "")


def _period_sort(key: str) -> tuple[tuple[int, ...], str]:
    """期间倒序键；数字相同的期间（如 本期/上期）以字符串兜底，保证排序稳定可复现。"""
    return (tuple(int(part) for part in re.findall(r"\d+", key)) or (0,), key)


def _clean_unit(unit: str | None) -> str:
    """清理 iso4217:/xbrli: 前缀。"""
    return re.sub(r"^(?:iso4217|xbrli):", "", str(unit or "")).strip()


def _is_share_unit(unit: str) -> bool:
    """每股指标绝不缩放。"""
    return "/sh" in unit.lower() or "share" in unit.lower() or "per_share" in unit.lower()


def _scale_of(values: list[dict[str, Any]], unit: str) -> int:
    """仅主货币单位且整千/整百万时缩放。"""
    if not unit or _is_share_unit(unit):
        return 1
    numeric = [
        value
        for value in values
        if isinstance(value, dict)
        and isinstance(value.get("value"), (int, float))
        and not _is_share_unit(_clean_unit(str(value.get("unit") or unit)))
        and _clean_unit(str(value.get("unit") or unit)) == unit
    ]
    nonzero = [value for value in numeric if abs(float(value["value"])) > 1e-6]
    if not numeric or any(abs(float(value["value"]) % 1000) > 1e-6 for value in numeric):
        return 1
    return (
        1_000_000
        if nonzero and all(abs(float(value["value"]) % 1_000_000) < 1e-6 for value in nonzero)
        else 1_000
    )


def _fmt(value: float | None) -> str:
    """确定性数字展示。"""
    if value is None:
        return "—"
    if value == int(value):
        return f"{int(value):,}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _cell(text: Any) -> str:
    """GFM 单元格安全化。"""
    return " ".join(str(text or "").split()).replace("|", "\\|")


def _compact_unit(unit: str) -> str:
    """行内单位紧凑标签。"""
    return {
        "USD/shares": "USD/sh",
        "USD/xbrli:shares": "USD/sh",
        "shares": "sh",
        "xbrli:shares": "sh",
        "USD/share": "USD/sh",
    }.get(unit, unit)


def _render(
    lines: list[StatementLine], scale_notes: dict[str, int], unit_notes: dict[str, str]
) -> str:
    """渲染三表 Markdown。"""
    chunks: list[str] = []
    for statement in _STATEMENTS:
        group = [line for line in lines if line.statement == statement]
        if not group:
            continue
        periods = sorted(
            {period for line in group for period in line.values}, key=_period_sort, reverse=True
        )[:4]
        chunks.append(f"### {_TITLES[statement]}")
        if scale_notes.get(statement, 1) > 1:
            unit = "百万" if scale_notes[statement] == 1_000_000 else "千"
            chunks.append(f"单位：{unit}（精确整除原值）")
        chunks.append("| 科目 | " + " | ".join(_cell(period) for period in periods) + " | ref |")
        chunks.append("|" + "|".join("---" for _ in range(len(periods) + 2)) + "|")
        for line in group:
            label = _cell(line.label)
            row_unit = _clean_unit(line.unit)
            main_unit = unit_notes.get(statement, "")
            if row_unit and row_unit != main_unit and not _is_share_unit(main_unit):
                label = f"{label} [{_compact_unit(row_unit)}]"
            cells = [label] + [_cell(_fmt(line.values.get(period))) for period in periods]
            cells.append(",".join(line.refs.get(period, "-") for period in periods))
            chunks.append("| " + " | ".join(cells) + " |")
    return "\n".join(chunks)


def _ixbrl(
    db: FinreportDB, doc_id: str, max_periods: int
) -> tuple[list[StatementLine], dict[str, int], str, str, list[dict[str, Any]]]:
    """iXBRL 分支：views/facts 直读，fN 短引用全量写 refs。"""
    views = db.get_statement_views(doc_id)
    facts = {str(fact["fact_id"]): fact for fact in db.list_facts(doc_id)}
    lines: list[StatementLine] = []
    scales: dict[str, int] = {}
    refs: list[dict[str, Any]] = []
    currency = ""
    raw_parts: list[str] = []
    counter = 0

    for statement in _STATEMENTS:
        view = views.get(statement) or views.get(
            {
                "income": "income_statement",
                "balance": "balance_sheet",
                "cashflow": "cash_flow_statement",
            }[statement]
        )
        if not view:
            continue
        source_rows = view.get("rows") or view.get("rows_json") or []
        rows = [row for row in source_rows if not row.get("abstract")]
        unit = _clean_unit(
            next(
                (v.get("unit") for row in rows for v in row.get("values", []) if v.get("unit")), ""
            )
        )
        if unit and _CURRENCY_RE.fullmatch(unit) and not currency:
            currency = unit
        scale = _scale_of([v for row in rows for v in row.get("values", [])], unit)
        scales[statement] = scale
        for row in rows:
            values: dict[str, float | None] = {}
            row_refs: dict[str, str] = {}
            row_unit = _clean_unit(
                next((v.get("unit") for v in row.get("values", []) if v.get("unit")), unit)
            )
            for value in sorted(
                row.get("values", []),
                key=lambda item: _period_sort(_period_key(item.get("period"))),
                reverse=True,
            )[:max_periods]:
                key = _period_key(value.get("period"))
                if not key:
                    continue
                number = value.get("value")
                if isinstance(number, (int, float)):
                    value_unit = _clean_unit(str(value.get("unit") or unit))
                    divisor = scale if value_unit == unit and not _is_share_unit(value_unit) else 1
                    values[key] = float(number) / divisor
                else:
                    values[key] = None
                counter += 1
                short_id = f"f{counter}"
                fact = facts.get(str(value.get("fact_id") or ""), {})
                row_refs[key] = short_id
                refs.append(
                    {
                        "short_id": short_id,
                        "fact_id": fact.get("fact_id") or value.get("fact_id"),
                        "concept": str(row.get("concept") or ""),
                        "label": str(row.get("label") or ""),
                        "value_raw": (
                            str(fact["value_raw"])
                            if fact.get("value_raw") not in (None, "")
                            else ("" if number is None else str(number))
                        ),
                        "unit": _clean_unit(str(fact.get("unit") or unit)),
                        "context_id": fact.get("context_id"),
                        "period_key": key,
                        "file_offset": fact.get("file_offset"),
                        "dom_path": fact.get("dom_path"),
                        "data_source": "xbrl_structured",
                        "extra_json": {"statement": statement},
                    }
                )
                raw_parts.append(f"{row.get('label')}|{key}|{number}|{unit}")
            note_match = _NOTE_RE.search(str(row.get("label") or ""))
            lines.append(
                StatementLine(
                    statement=statement,
                    label=str(row.get("label") or row.get("local_name") or ""),
                    concept=str(row.get("concept") or ""),
                    values=values,
                    unit=row_unit,
                    note_ref=note_match.group(1) if note_match else None,
                    refs=row_refs,
                    data_source="xbrl_structured",
                )
            )
    db.replace_refs(doc_id, refs)
    return lines, scales, "\n".join(raw_parts), currency, refs


def _pdf(
    db: FinreportDB,
    doc_id: str,
    max_periods: int,
    units: list[dict[str, Any]] | None = None,
) -> tuple[list[StatementLine], dict[str, int], str, str, list[str]]:
    """PDF 分支：TOC 优先锁定页段，直接读取 tables_json。"""
    warnings: list[str] = []
    if units is None:
        units = db.list_units(doc_id)
    notes = [note for note in db.list_notes(doc_id) if note.get("kind") == "toc"]
    spans: dict[str, tuple[int, int]] = {}
    if not notes:
        semantic_map = {
            "income_statement": "income",
            "balance_sheet": "balance",
            "cashflow_statement": "cashflow",
        }
        for note in db.list_notes(doc_id):
            if note.get("source") != "llm_semantic":
                continue
            statement = semantic_map.get(str(note.get("category") or ""))
            if statement and note.get("page_start") and note.get("page_end"):
                spans.setdefault(statement, (int(note["page_start"]), int(note["page_end"])))
    for note in notes:
        title = to_simplified(str(note.get("title") or "")).lower()
        statement = statement_from_title(title)
        if statement and statement not in spans and not TOC_STOP_RE.search(title):
            spans[statement] = (
                int(note.get("page_start") or 0),
                int(note.get("page_end") or note.get("page_start") or 0),
            )

    lines: list[StatementLine] = []
    refs: list[dict[str, Any]] = []
    raw_parts: list[str] = []
    currency = ""
    counter = 0
    active = ""
    inherited_headers: list[str] = []

    for unit in units:
        page = int(unit.get("page_number") or 0)
        if spans:
            active = next(
                (name for name, (start, end) in spans.items() if start <= page <= end), ""
            )
            if not active:
                continue
        else:
            heading_text = ""
            for line in normalize_radicals(str(unit.get("text") or "")).strip().splitlines()[:6]:
                simplified = to_simplified(line.strip())
                if TOC_STOP_RE.search(simplified):
                    active = ""
                    break
                if statement_from_title(simplified):
                    heading_text = simplified
                    break
            if heading_text:
                active = statement_from_title(heading_text) or active
        if not active or unit.get("is_ocr_placeholder"):
            if spans and active and unit.get("is_ocr_placeholder"):
                warnings.append(
                    f"{active} 位于 p{page}，当前为 OCR 占位；"
                    f"用 finreport read pages {doc_id} {page} --lazy-vlm 补读"
                )
            continue
        page_tables = list(unit.get("tables_json") or [])
        if len(page_tables) > 1:
            starts = [
                index
                for index, table in enumerate(page_tables)
                if any(_PERIOD_RE.search(str(cell)) for cell in table.get("headers") or [])
            ]
            if starts and starts[0] > 0:
                page_tables = page_tables[starts[0] :]
        for table in page_tables:
            headers = [str(cell) for cell in (table.get("headers") or [])]
            data_rows = [list(row) for row in (table.get("rows") or [])]
            has_period = any(_PERIOD_RE.search(header) for header in headers)
            numeric_header = any(parse_number(cell) is not None for cell in headers)
            if headers and inherited_headers and not has_period and numeric_header:
                data_rows = [headers, *data_rows]
                headers = inherited_headers
            elif headers:
                inherited_headers = headers
            else:
                headers = inherited_headers
            if not headers:
                continue
            note_col = next(
                (index for index, header in enumerate(headers) if _NOTE_COL_RE.search(header)),
                None,
            )
            if currency == "" and (
                found := _CURRENCY_RE.search(
                    str(table.get("unit") or "") + " " + str(unit.get("text") or "")[:400]
                )
            ):
                currency = re.sub(r"^(?:单位|單位|币种|幣種)\s*[:：]?\s*", "", found.group(0))
            for row_index, row in enumerate(data_rows, start=1):
                cells = [str(cell) for cell in row]
                if not cells or not cells[0].strip():
                    continue
                label = cells[0]
                note_text = (
                    cells[note_col]
                    if note_col is not None and note_col < len(cells)
                    else " ".join(cells)
                )
                note_match = _NOTE_RE.search(note_text)
                value_indices = [index for index in range(1, len(cells)) if index != note_col]
                periods = [
                    headers[index] if index < len(headers) else f"col{index + 1}"
                    for index in value_indices
                ]
                values: dict[str, float | None] = {}
                row_refs: dict[str, str] = {}
                for index, period in zip(value_indices, periods, strict=False):
                    cell = cells[index]
                    key = str(period or "")[:16]
                    if not key:
                        continue
                    values[key] = parse_number(cell)
                    counter += 1
                    short_id = f"p{page}:r{counter}"
                    row_refs[key] = short_id
                    refs.append(
                        {
                            "short_id": short_id,
                            "concept": label,
                            "label": label,
                            "value_raw": cell,
                            "unit": str(table.get("unit") or ""),
                            "page_number": page,
                            "data_source": str(unit.get("data_source") or "pdf_text"),
                            "extra_json": {"statement": active, "row": row_index},
                        }
                    )
                    raw_parts.append(f"{label}|{key}|{cell}")
                lines.append(
                    StatementLine(
                        statement=active,
                        label=label,
                        values=dict(list(values.items())[:max_periods]),
                        unit=str(table.get("unit") or ""),
                        note_ref=note_match.group(1) if note_match else None,
                        refs=row_refs,
                        data_source=str(unit.get("data_source") or "pdf_text"),
                    )
                )
    db.replace_refs(doc_id, refs)
    return lines, {}, "\n".join(raw_parts), currency, warnings


def build_compact_statements(
    db: FinreportDB,
    doc_id: str,
    *,
    max_periods: int = 4,
    units: list[dict[str, Any]] | None = None,
) -> CompactStatementsResult:
    """统一三表压缩入口。"""
    doc = db.get_document(doc_id) or {}
    fmt = str(doc.get("source_format") or "")
    if "xbrl" in fmt:
        lines, scales, raw, currency, refs = _ixbrl(db, doc_id, max_periods)
        warnings: list[str] = []
    else:
        lines, scales, raw, currency, warnings = _pdf(db, doc_id, max_periods, units)
        refs = []
    unit_notes = {
        statement: next(
            (
                _clean_unit(line.unit)
                for line in lines
                if line.statement == statement and line.unit and not _is_share_unit(line.unit)
            ),
            "",
        )
        for statement in _STATEMENTS
    }
    markdown = _render(lines, scales, unit_notes)
    compact_tokens = estimate_tokens(markdown)
    raw_tokens = max(estimate_tokens(raw), compact_tokens)
    saved = max(0.0, (1 - compact_tokens / raw_tokens) * 100) if raw_tokens else 0.0
    return CompactStatementsResult(
        doc_id=doc_id,
        source_format=fmt,
        currency=currency,
        statements_markdown=markdown,
        lines=lines,
        warnings=warnings,
        est_tokens=compact_tokens,
        raw_est_tokens=raw_tokens,
        compression={
            "statements_raw_tokens": raw_tokens,
            "statements_compact_tokens": compact_tokens,
            "saved_pct": round(saved, 1),
            "ref_count": len(refs),
        },
    )


def trace_ref(db: FinreportDB, doc_id: str, ref_id: str) -> dict[str, Any]:
    """精确反查短引用。"""
    short_id = str(ref_id).strip().strip("[]")
    record = db.get_ref(doc_id, short_id)
    if record is None:
        raise KeyError(f"未找到短引用：{ref_id}")
    return {"doc_id": doc_id, "short_id": short_id, **record}


__all__ = ["CompactStatementsResult", "StatementLine", "build_compact_statements", "trace_ref"]
