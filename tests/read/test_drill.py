from __future__ import annotations

from pathlib import Path
from typing import Any

import pymupdf

from finreport.db import FinreportDB
from finreport.parse.vlm import VlmPageResult
from finreport.paths import FinreportPaths
from finreport.read.drill import read_pages, search_filing

# Task 4 FTS 繁简检索与懒加载 VLM 回写立即可搜。


def _seed(db: FinreportDB, paths: FinreportPaths, text: str) -> None:
    """构造一页 PDF 文档。"""
    doc = {
        "doc_id": "doc_drill",
        "file_hash": "h" * 64,
        "filename": "sample.pdf",
        "source_format": "pdf",
        "market": "HK",
        "ticker": "01810",
        "fiscal_period": "FY2025",
        "storage_uri": "raw/doc_drill/sample.pdf",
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
        "data_source": "pdf_partial_missing",
        "is_ocr_placeholder": 1,
        "text": text,
        "tables_json": [],
    }
    db.replace_parsed_content(doc, [unit])
    raw = paths.store / "raw" / "doc_drill" / "sample.pdf"
    raw.parent.mkdir(parents=True)
    document = pymupdf.open()
    document.new_page()
    document.save(raw)
    document.close()


def test_search_traditional_query(tmp_path: Path) -> None:
    """繁体查询命中简体索引。"""
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    _seed(db, paths, "公允价值变动 100")
    hits = search_filing(db, "doc_drill", "公允價值")
    assert hits["total_hits"] >= 1


def test_lazy_vlm_mock_writeback(tmp_path: Path, monkeypatch: Any) -> None:
    """Mock VLM 补读后立即回写 units/FTS。"""
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    _seed(db, paths, "OCR 占位")
    monkeypatch.setenv("DOCPARSE_VLM_API_KEY", "test-key")
    monkeypatch.setattr(
        "finreport.read.drill.run_vlm_ocr",
        lambda *args, **kwargs: {1: VlmPageResult(1, True, "附註 1 收入 100", "mock", False)},
    )
    result = read_pages(db, "doc_drill", "1", lazy_vlm=True)
    assert "收入 100" in result.content
    assert db.search_fts("doc_drill", "收入")
    assert db.list_units("doc_drill")[0]["data_source"] == "vlm_ocr"


__all__: list[str] = []
