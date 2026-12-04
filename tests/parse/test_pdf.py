from __future__ import annotations

from pathlib import Path
from typing import Any

import pymupdf

from finreport.parse.pdf import open_pdf_repaired, parse_pdf
from finreport.parse.quality import build_quality, pdf_digit_gate, xbrl_verify
from finreport.paths import FinreportPaths

# Task 3 PDF：字体修复、结构化表格直通、数字门禁与扫描页显式告警。


def _make_pdf(path: Path) -> None:
    """构造一页可解析 PDF。"""
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((50, 50), "Consolidated Statements Revenue 100", fontsize=12)
    document.save(path)
    document.close()


def test_open_and_parse_pdf(tmp_path: Path, monkeypatch: Any) -> None:
    """PDF 可打开，表格由 tables_json 直通，数字门禁可运行。"""
    source = tmp_path / "sample.pdf"
    _make_pdf(source)
    document, repaired = open_pdf_repaired(source)
    assert document.page_count == 1
    document.close()
    assert repaired >= 0

    monkeypatch.setattr(
        "finreport.parse.pdf._tables_for_page",
        lambda page, page_number, unit: [
            {
                "page": page_number,
                "unit": unit,
                "headers": ["Item", "2025"],
                "rows": [["Revenue", "100"]],
            }
        ],
    )
    result = parse_pdf(source, paths=tmp_path / "home", file_hash="h" * 64)
    assert len(result["units"]) == 1
    assert result["units"][0]["tables_json"][0]["headers"] == ["Item", "2025"]
    assert result["units"][0]["is_ocr_placeholder"] == 0
    quality = build_quality(
        result["diagnostics"], page_digits=result["page_digits"], units=result["units"]
    )
    assert quality["status"] in {"PASS", "WARNING"}


def test_table_cache_preserves_result(tmp_path: Path, monkeypatch: Any) -> None:
    """表格缓存命中不重复布局分析，也不改变解析结果。"""
    source = tmp_path / "sample.pdf"
    _make_pdf(source)
    calls: list[int] = []

    def fake_tables(page: Any, page_number: int, unit: str) -> list[dict[str, Any]]:
        calls.append(page_number)
        return [{"page": page_number, "unit": unit, "headers": ["Item"], "rows": [["100"]]}]

    monkeypatch.setattr("finreport.parse.pdf._tables_for_page", fake_tables)
    paths = FinreportPaths(tmp_path / "home")
    first = parse_pdf(source, paths=paths, file_hash="cache-hash")
    second = parse_pdf(source, paths=paths, file_hash="cache-hash")
    assert calls == [1]
    assert first["units"] == second["units"]
    assert list(paths.table_cache.glob("*.json"))


def test_digit_gate_detects_missing_number() -> None:
    """清洗后数字丢失必须显式告警。"""
    check = pdf_digit_gate({"1": ["123456"]}, [{"page_number": 1, "text": "no digits"}])
    assert check["code"] == "PDF-DIGIT-001"
    assert check["status"] == "WARNING"

def test_digit_gate_counts_table_cells() -> None:
    """表格表头与单元格数字计入召回。"""
    unit = {
        "page_number": 1,
        "text": "no digits",
        "tables_json": [{"headers": ["Item", "123456"], "rows": [["Revenue", "100"]]}],
    }
    assert pdf_digit_gate({"1": ["123456", "100"]}, [unit])["status"] == "PASS"

def test_xbrl_verify_accepts_scale_magnitude() -> None:
    """原文 100 与事实 100000000 视为兼容。"""
    raw = b"value scale=6 100"
    fact = {"fact_id": "f1", "file_offset": raw.index(b"100"), "value_numeric": 100000000.0}
    assert xbrl_verify(raw, [fact])["status"] == "PASS"


__all__: list[str] = []
