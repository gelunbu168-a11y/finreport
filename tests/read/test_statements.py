from __future__ import annotations

from pathlib import Path
from typing import Any

from finreport.db import FinreportDB
from finreport.paths import FinreportPaths
from finreport.read.statements import _scale_of, build_compact_statements, trace_ref

# Task 4 三表：TOC 防串页、结构化 tables_json 直通、iXBRL EPS 不误缩。


def _doc(doc_id: str, fmt: str) -> dict[str, Any]:
    """文档行。"""
    return {
        "doc_id": doc_id,
        "file_hash": f"h-{doc_id}",
        "filename": f"{doc_id}.pdf",
        "source_format": fmt,
        "market": "HK",
        "ticker": "01810",
        "fiscal_period": "FY2025",
        "storage_uri": f"raw/{doc_id}/sample.pdf",
        "byte_size": 100,
        "parser_version": "1.0.6",
        "status": "SUCCESS",
        "quality_status": "PASS",
        "quality_json": {},
        "toc_json": [],
    }


def _unit(index: int, page: int, label: str, values: list[str]) -> dict[str, Any]:
    """页面 unit，表格完全结构化。"""
    return {
        "unit_index": index,
        "unit_kind": "pdf_page",
        "page_number": page,
        "dom_path": None,
        "data_source": "pdf_text",
        "is_ocr_placeholder": 0,
        "text": label,
        "tables_json": [
            {
                "page": page,
                "headers": ["项目", "2025", "2024"],
                "rows": [[label, *values]],
                "unit": "HKD",
            }
        ],
    }


def test_toc_prevents_cross_table_contamination(tmp_path: Path) -> None:
    """原生书签页段严格隔离综合收益与权益变动。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    units = [
        _unit(0, 270, "收入", ["100", "90"]),
        _unit(1, 271, "其他綜合收益", ["9", "8"]),
        _unit(2, 272, "資產總額", ["500", "450"]),
        _unit(3, 274, "於2025年12月31日的結餘", ["300", "280"]),
        _unit(4, 278, "經營現金流", ["70", "60"]),
    ]
    db.replace_parsed_content(_doc("doc_toc", "pdf"), units)
    db.replace_notes(
        "doc_toc",
        [
            {
                "note_id": "T1",
                "title": "合并损益表",
                "level": 1,
                "kind": "toc",
                "page_start": 270,
                "page_end": 270,
                "unit_start": 0,
                "unit_end": 0,
                "est_tokens": 3,
                "source": "pdf_toc",
            },
            {
                "note_id": "T2",
                "title": "合并资产负债表",
                "level": 1,
                "kind": "toc",
                "page_start": 272,
                "page_end": 273,
                "unit_start": 2,
                "unit_end": 2,
                "est_tokens": 3,
                "source": "pdf_toc",
            },
            {
                "note_id": "T3",
                "title": "合并现金流量表",
                "level": 1,
                "kind": "toc",
                "page_start": 278,
                "page_end": 279,
                "unit_start": 4,
                "unit_end": 4,
                "est_tokens": 3,
                "source": "pdf_toc",
            },
        ],
    )
    result = build_compact_statements(db, "doc_toc")
    pages = {line.refs.get(next(iter(line.refs), ""), "") for line in result.lines}
    labels = [line.label for line in result.lines]
    assert all(
        ref.startswith("p270:") or ref.startswith("p272:") or ref.startswith("p278:")
        for ref in pages
        if ref
    )
    assert "其他綜合收益" not in labels
    assert "於2025年12月31日的結餘" not in labels
    ref = next(iter(db.list_refs("doc_toc")))["short_id"]
    assert trace_ref(db, "doc_toc", ref)["short_id"] == ref


def test_ixbrl_eps_not_scaled(tmp_path: Path) -> None:
    """仅主货币整除缩放；USD/shares 的 EPS 保持原值。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    views = [
        {
            "statement": "income_statement",
            "role": "R",
            "title": "Income",
            "rows": [
                {
                    "concept": "Revenue",
                    "label": "Revenue",
                    "abstract": False,
                    "values": [
                        {
                            "fact_id": "f1",
                            "value": 1000000,
                            "period": {"instant": "2025-12-31"},
                            "unit": "USD",
                        }
                    ],
                },
                {
                    "concept": "EPS",
                    "label": "Basic EPS",
                    "abstract": False,
                    "values": [
                        {
                            "fact_id": "f2",
                            "value": 1.25,
                            "period": {"instant": "2025-12-31"},
                            "unit": "USD/shares",
                        }
                    ],
                },
            ],
        }
    ]
    facts = [
        {
            "fact_id": "f1",
            "concept": "Revenue",
            "value_raw": "1000000",
            "value_numeric": 1000000,
            "unit": "USD",
            "file_offset": 10,
            "dimensions_json": [],
        },
        {
            "fact_id": "f2",
            "concept": "EPS",
            "value_raw": "1.25",
            "value_numeric": 1.25,
            "unit": "USD/shares",
            "file_offset": 30,
            "dimensions_json": [],
        },
    ]
    db.replace_parsed_content(_doc("doc_x", "inline_xbrl"), [], facts=facts, views=views)
    result = build_compact_statements(db, "doc_x")
    values = {line.label: line.values for line in result.lines}
    assert list(values["Revenue"].values()) == [1.0]
    assert list(values["Basic EPS"].values()) == [1.25]
    assert "[USD/sh]" in result.statements_markdown
    assert len(db.list_refs("doc_x")) == 2

def test_scale_requires_all_values_divisible_by_million() -> None:
    """混合数值不得按百万缩放。"""
    values = [{"value": 1000000.0, "unit": "USD"}, {"value": 3000.0, "unit": "USD"}]
    assert _scale_of(values, "USD") == 1000
    assert _scale_of([{"value": 1000000.0, "unit": "USD"}], "USD") == 1000000

def test_pdf_note_column_and_continued_header(tmp_path: Path) -> None:
    """附注列不进期间；续表数字行不冒充表头。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    units = [
        {
            "unit_index": 0,
            "unit_kind": "pdf_page",
            "page_number": 1,
            "dom_path": None,
            "data_source": "pdf_text",
            "is_ocr_placeholder": 0,
            "text": "合并利润表",
            "tables_json": [
                {
                    "headers": ["项目", "附注", "2025", "2024"],
                    "rows": [["营业收入", "附注1", "100", "90"]],
                    "unit": "元",
                },
                {
                    "headers": ["11,778,037,547.2", "10,000,000,000"],
                    "rows": [["净利润", "50", "40"]],
                    "unit": "元",
                },
            ],
        }
    ]
    db.replace_parsed_content(_doc("doc_pdf_fix", "pdf"), units)
    result = build_compact_statements(db, "doc_pdf_fix")
    labels = [line.label for line in result.lines]
    assert "11,778,037,547.2" in labels
    assert all("附注" not in period for line in result.lines for period in line.values)
    assert any(line.note_ref == "1" for line in result.lines)


__all__: list[str] = []
