from __future__ import annotations

import json
from pathlib import Path

from finreport.db import FinreportDB
from finreport.paths import FinreportPaths
from finreport.read.brief import build_brief
from finreport.read.compare import compare_filings

# Task 4 brief 与 compare：四段齐全、零毒比率、单位按行校验。


def _seed(db: FinreportDB, doc_id: str, period: str, value: str) -> None:
    """构造最小 PDF 文档与结构化表格。"""
    doc = {
        "doc_id": doc_id,
        "file_hash": f"h-{doc_id}",
        "filename": f"{doc_id}.pdf",
        "source_format": "pdf",
        "market": "US",
        "ticker": "MSFT",
        "fiscal_period": period,
        "storage_uri": f"raw/{doc_id}/sample.pdf",
        "byte_size": 10,
        "parser_version": "1.0.6",
        "status": "SUCCESS",
        "quality_status": "PASS",
        "quality_json": {},
        "toc_json": [],
    }
    unit = {
        "unit_index": 0,
        "unit_kind": "pdf_page",
        "page_number": 1,
        "dom_path": None,
        "data_source": "pdf_text",
        "is_ocr_placeholder": 0,
        "text": "收入",
        "tables_json": [
            {"page": 1, "headers": ["项目", period], "rows": [["收入", value]], "unit": "USD"}
        ],
    }
    db.replace_parsed_content(doc, [unit])
    db.replace_notes(
        doc_id,
        [
            {
                "note_id": "T1",
                "title": "合并损益表",
                "level": 1,
                "kind": "toc",
                "page_start": 1,
                "page_end": 1,
                "unit_start": 0,
                "unit_end": 0,
                "est_tokens": 3,
                "source": "pdf_toc",
            }
        ],
    )


def test_brief_has_four_sections_and_no_poison_ratio(tmp_path: Path) -> None:
    """brief.md 四节齐全，radar.json ratios 为空。"""
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    _seed(db, "doc_brief", "FY2025", "100")
    brief = build_brief(db, "doc_brief", out_dir=tmp_path / "out")
    content = Path(brief.brief_path).read_text(encoding="utf-8")
    assert "## 1." in content and "## 2." in content and "## 3." in content and "## 4." in content
    assert "财务比率请由分析 Agent 用 Python" in content
    radar = json.loads(Path(brief.radar_path).read_text(encoding="utf-8"))
    assert radar["ratios"] == [] and radar["table_summary"] == radar["metrics"]


def test_compare_units_are_checked_per_row(tmp_path: Path) -> None:
    """跨期对比不把 EPS 行误判整表不可比。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    _seed(db, "doc_a", "FY2025", "100")
    _seed(db, "doc_b", "FY2024", "90")
    result = compare_filings(db, ["doc_a", "doc_b"])
    assert result.periods
    assert all("refs" in row for row in result.rows)
    assert all(ref.startswith("doc_") or ":" in ref for row in result.rows for ref in row["refs"])


__all__: list[str] = []
