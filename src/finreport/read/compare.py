from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from ..db import FinreportDB
from ..text_norm import estimate_tokens, to_simplified, truncate_to_tokens
from .statements import build_compact_statements

# 多年度横向拼表：按行与主币种分别校验单位，跨期引用带 doc_id 前缀。

_PUNCT = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_STATEMENTS = {"income", "balance", "cashflow"}


@dataclass
class CompareResult:
    """跨期对比结果。"""

    doc_ids: list[str]
    rows: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    est_tokens: int = 0
    statement: str = "income"
    periods: list[str] = field(default_factory=list)
    markdown: str = ""
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        """转 JSON。"""
        return asdict(self)


def _key(label: str, concept: str) -> str:
    """对齐键。"""
    return concept.lower() if concept else _PUNCT.sub("", to_simplified(label).lower())


def _period_sort(key: str) -> tuple[tuple[int, ...], str]:
    """期间倒序键；数字相同的期间（如 本期/上期）以字符串兜底，保证排序稳定可复现。"""
    return (tuple(int(part) for part in re.findall(r"\d+", key)) or (0,), key)


def _fmt(value: float) -> str:
    """数值展示；保留每股指标等小数，不再一律抹成整数。"""
    return f"{value:,.0f}" if value == int(value) else f"{value:,.2f}"


def compare_filings(
    db: FinreportDB,
    doc_ids: Sequence[str],
    *,
    statement: str = "income",
    max_tokens: int = 3000,
) -> CompareResult:
    """拼装多期三表对比。"""
    if statement not in _STATEMENTS:
        raise ValueError(f"非法 statement={statement!r}")
    groups: list[tuple[str, list[Any], str]] = []
    warnings: list[str] = []
    for doc_id in doc_ids:
        compact = build_compact_statements(db, doc_id)
        lines = [
            line for line in compact.lines if line.statement == statement and not line.abstract
        ]
        groups.append((doc_id, lines, compact.currency))
        warnings.extend(compact.warnings)
    periods = sorted(
        {period for _, lines, _ in groups for line in lines for period in line.values},
        key=_period_sort,
        reverse=True,
    )
    rows: dict[str, dict[str, Any]] = {}
    currencies = {currency for _, _, currency in groups if currency}
    if len(currencies) > 1:
        warnings.append("跨期币种不一致：" + "、".join(sorted(currencies)) + "；禁止静默换算")
    for doc_id, lines, currency in groups:
        prefix = doc_id[-6:]
        for line in lines:
            key = _key(line.label, line.concept)
            row = rows.setdefault(key, {"label": line.label, "values": {}, "refs": []})
            for period, value in line.values.items():
                unit = (
                    currency
                    if line.unit in {"", currency}
                    else f"{currency}{line.unit}"
                    if currency
                    else line.unit
                )
                ref = line.refs.get(period, "")
                row["values"][period] = {
                    "value": value,
                    "unit": unit,
                    "ref": f"{prefix}:{ref}" if ref else "",
                }
                if ref:
                    row["refs"].append(f"{prefix}:{ref}")
    mixed_labels = [
        row["label"]
        for row in rows.values()
        if len({entry.get("unit") for entry in row["values"].values() if entry.get("unit")}) > 1
    ]
    if mixed_labels:
        warnings.append(
            f"{len(mixed_labels)} 个科目跨期单位不一致（如 {mixed_labels[0]}），已逐行禁止同比"
        )
    output = [
        "| 科目 | " + " | ".join(periods) + " | 同比 | ref |",
        "|" + "|---" * (len(periods) + 2) + "|",
    ]
    structured: list[dict[str, Any]] = []
    for row in sorted(rows.values(), key=lambda item: item["label"]):
        cells = [row["label"]]
        row_periods = sorted(row["values"], key=_period_sort, reverse=True)
        current = row["values"].get(row_periods[0], {}) if row_periods else {}
        prior = row["values"].get(row_periods[1], {}) if len(row_periods) > 1 else {}
        value, before = current.get("value"), prior.get("value")
        comparable = bool(current.get("unit")) and current.get("unit") == prior.get("unit")
        if value is not None and before not in (None, 0) and comparable:
            change = f"{(value - before) / abs(before) * 100:+.1f}%"
        elif value is not None and before is not None:
            change = "N/A（单位不可比）"
        else:
            change = "N/A（缺数）"
        for period in periods:
            entry = row["values"].get(period, {})
            cells.append("—" if entry.get("value") is None else _fmt(entry["value"]))
        cells.extend([change, ",".join(row["refs"])])
        output.append("| " + " | ".join(cells) + " |")
        structured.append({**row, "yoy_pct": change})
    markdown, truncated = truncate_to_tokens("\n".join(output), max_tokens)
    if truncated:
        warnings.append("对比表达到 Token 预算上限，已显式截断")
    return CompareResult(
        doc_ids=list(doc_ids),
        rows=structured,
        warnings=warnings,
        est_tokens=estimate_tokens(markdown),
        statement=statement,
        periods=periods,
        markdown=markdown,
        truncated=truncated,
    )


__all__ = ["CompareResult", "compare_filings"]
