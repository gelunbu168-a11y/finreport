from __future__ import annotations

import re
from collections import Counter
from typing import Any

from ..text_norm import numbers_compatible, parse_number

# 轻量确定性质量门禁：PDF 数字召回与 iXBRL 原文数值一致性。

_DIGIT_RE = re.compile(r"\d[\d,.]*")


def _digits(text: str) -> Counter[str]:
    """数字多重集。"""
    return Counter(_DIGIT_RE.findall(text or ""))


def pdf_digit_gate(
    page_digits: dict[str, list[str]], units: list[dict[str, Any]]
) -> dict[str, Any]:
    """PDF-DIGIT-001：保留数字不得在清洗后整体丢失。"""
    by_page: dict[int, list[str]] = {}
    for unit in units:
        page = int(unit.get("page_number") or 0)
        parts = [str(unit.get("text") or "")]
        for table in unit.get("tables_json") or []:
            parts.extend(str(cell) for cell in table.get("headers") or [])
            for row in table.get("rows") or []:
                parts.extend(str(cell) for cell in row)
        by_page.setdefault(page, []).extend(parts)
    missing: list[str] = []
    for page, expected in page_digits.items():
        actual = _digits("\n".join(by_page.get(int(page), [])))
        for token in expected:
            if actual[token] == 0 and parse_number(token) is not None:
                missing.append(f"p{page}:{token}")
                if len(missing) >= 20:
                    break
    return {
        "code": "PDF-DIGIT-001",
        "status": "WARNING" if missing else "PASS",
        "message": f"PDF 数字召回 {len(missing)} 项缺失",
        "samples": missing[:5],
    }


def xbrl_verify(raw: bytes, facts: list[dict[str, Any]]) -> dict[str, Any]:
    """XBRL-VERIFY-001：数值事实必须在原文 offset 附近可找到。"""
    mismatches: list[str] = []
    for fact in facts:
        offset = fact.get("file_offset")
        value = fact.get("value_numeric")
        if offset is None or value is None:
            continue
        window = raw[max(0, int(offset) - 120) : int(offset) + 240].decode("utf-8", "ignore")
        candidates = [parse_number(token) for token in _DIGIT_RE.findall(window)]
        if not any(
            candidate is not None and numbers_compatible(float(value), candidate, text=window)
            for candidate in candidates
        ):
            mismatches.append(str(fact.get("fact_id")))
            if len(mismatches) >= 20:
                break
    return {
        "code": "XBRL-VERIFY-001",
        "status": "WARNING" if mismatches else "PASS",
        "message": f"XBRL 原文一致性 {len(mismatches)} 项不匹配",
        "samples": mismatches[:5],
    }


def build_quality(
    diagnostics: list[dict[str, Any]],
    *,
    page_digits: dict[str, list[str]] | None = None,
    units: list[dict[str, Any]] | None = None,
    raw: bytes | None = None,
    facts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """聚合诊断与门禁结果，写入 documents.quality_json。"""
    checks = list(diagnostics)
    if page_digits and units:
        checks.append(pdf_digit_gate(page_digits, units))
    if raw and facts:
        checks.append(xbrl_verify(raw, facts))
    counts = Counter(str(check.get("code") or "UNKNOWN") for check in checks)
    statuses = {str(check.get("status") or "PASS") for check in checks}
    status = "FAIL" if "FAIL" in statuses else "WARNING" if "WARNING" in statuses else "PASS"
    return {
        "status": status,
        "counts_by_code": dict(sorted(counts.items())),
        "checks": checks,
    }


_MAX_SUMMARY_CHECKS = 8
_MAX_SUMMARY_SAMPLES = 5
_MAX_SUMMARY_SAMPLE_CHARS = 80
_MAX_SUMMARY_MESSAGE_CHARS = 160


def compact_checks(quality: dict[str, Any] | None) -> list[dict[str, Any]]:
    """摘要用的非 PASS 检查：限数量、限消息与样本长度。"""
    if not isinstance(quality, dict):
        return []
    result: list[dict[str, Any]] = []
    for check in quality.get("checks") or []:
        if not isinstance(check, dict) or str(check.get("status") or "PASS") == "PASS":
            continue
        samples = [
            str(sample)[:_MAX_SUMMARY_SAMPLE_CHARS]
            for sample in (check.get("samples") or [])[:_MAX_SUMMARY_SAMPLES]
        ]
        result.append(
            {
                "code": str(check.get("code") or "UNKNOWN"),
                "status": str(check.get("status") or "WARNING"),
                "message": str(check.get("message") or "")[:_MAX_SUMMARY_MESSAGE_CHARS],
                "samples": samples,
            }
        )
        if len(result) >= _MAX_SUMMARY_CHECKS:
            break
    return result


__all__ = ["build_quality", "compact_checks", "pdf_digit_gate", "xbrl_verify"]
