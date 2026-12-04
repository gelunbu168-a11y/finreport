from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from finreport.db import FinreportDB
from finreport.paths import FinreportPaths
from finreport.text_norm import (
    classify_page_type,
    estimate_tokens,
    normalize_radicals,
    numbers_compatible,
    parse_number,
    text_quality,
    to_simplified,
    tokenize_for_fts,
    truncate_to_tokens,
)

# Task 1 门禁：单库 7 表、事务写入、繁简 FTS、VLM 回写、ticker+period 解析。

_REQUIRED_TABLES = {
    "documents",
    "units",
    "units_fts",
    "xbrl_facts",
    "statement_views",
    "notes",
    "refs",
}


def _doc(
    doc_id: str,
    *,
    ticker: str = "MSFT",
    period: str = "FY2025",
    updated: str = "2026-01-01T00:00:00Z",
) -> dict[str, Any]:
    """构造文档登记行。"""
    return {
        "doc_id": doc_id,
        "file_hash": f"hash-{doc_id}",
        "filename": f"{doc_id}.htm",
        "source_format": "inline_xbrl",
        "market": "US",
        "ticker": ticker,
        "fiscal_period": period,
        "parser_version": "1.0.6",
        "storage_uri": f"store/raw/{doc_id}/{doc_id}.htm",
        "byte_size": 1024,
        "updated_at": updated,
        "created_at": "2026-01-01T00:00:00Z",
    }


def _unit(doc_id: str, index: int, text: str) -> dict[str, Any]:
    """构造 unit 行。"""
    return {
        "doc_id": doc_id,
        "unit_index": index,
        "unit_kind": "text",
        "page_number": index + 1,
        "dom_path": f"/html/body/{index}",
        "data_source": "html_dom",
        "is_ocr_placeholder": 0,
        "text": text,
        "tables_json": [],
        "est_tokens": estimate_tokens(text),
    }


def test_unified_text_utils() -> None:
    """繁简、康熙部首、FTS、Token、数字工具统一可用。"""
    assert normalize_radicals("⾄⽉⽇") == "至月日"
    assert to_simplified("財務報表") == "财务报表"
    assert "财务" in tokenize_for_fts("財務報表").split()
    assert text_quality("财务报表")[0] > 0
    assert classify_page_type("短文本") == "ocr_only"
    assert estimate_tokens("财务报表") > 0
    assert truncate_to_tokens("第一行\n第二行", 1000) == ("第一行\n第二行", False)
    assert parse_number("(1,234.56)") == -1234.56
    assert numbers_compatible(100.0, 10000.0) is True


def test_single_db_tables_and_transaction(tmp_path: Path) -> None:
    """单库必须包含且仅依赖 7 张核心表，批量写入原子可见。"""
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    with sqlite3.connect(paths.db_path) as conn:
        names = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert _REQUIRED_TABLES <= names
    assert not (paths.store / "blobs").exists()
    assert not (paths.store / "parse.db").exists()

    doc = _doc("doc_a")
    db.replace_parsed_content(
        doc,
        [_unit("doc_a", 0, "合併損益表 收入 100")],
        facts=[{"doc_id": "doc_a", "fact_id": "f1", "concept": "Revenue", "value_raw": "100"}],
        views=[
            {
                "doc_id": "doc_a",
                "statement": "income",
                "role": "primary",
                "title": "利润表",
                "rows": [],
            }
        ],
    )
    db.replace_notes(
        "doc_a",
        [
            {
                "note_id": "1",
                "title": "收入",
                "level": 1,
                "kind": "note",
                "unit_start": 0,
                "unit_end": 0,
                "est_tokens": 5,
                "source": "pdf_body",
            }
        ],
    )
    db.replace_refs("doc_a", [{"short_id": "f1", "concept": "Revenue", "value_raw": "100"}])
    assert db.get_document("doc_a") is not None
    assert len(db.list_units("doc_a")) == 1
    assert len(db.list_facts("doc_a")) == 1
    assert "income" in db.get_statement_views("doc_a")
    assert db.list_notes("doc_a")
    assert db.get_ref("doc_a", "f1") is not None


def test_fts_traditional_query_and_vlm_writeback(tmp_path: Path) -> None:
    """繁体查询命中简体索引；VLM 回写后立即全文可搜。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    db.replace_parsed_content(_doc("doc_b"), [_unit("doc_b", 0, "收入 100")])
    hits = db.search_fts("doc_b", "收入", top_k=5)
    assert hits and hits[0]["unit_index"] == 0

    db.replace_parsed_content(_doc("doc_c"), [_unit("doc_c", 0, "OCR 占位")])
    assert not db.search_fts("doc_c", "公允价值")
    db.update_unit_after_vlm("doc_c", 0, "公允价值变动 100", [["公允价值变动", "100"]])
    hits = db.search_fts("doc_c", "公允價值")
    assert hits and hits[0]["text"] == "公允价值变动 100"
    assert db.list_units("doc_c")[0]["tables_json"] == [["公允价值变动", "100"]]


def test_resolve_doc_id_by_ticker_and_period(tmp_path: Path) -> None:
    """doc_ 直通；ticker + period 解析最新，缺省返回最新期。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    db.upsert_document(_doc("doc_old", period="FY2024", updated="2026-01-01T00:00:00Z"))
    db.upsert_document(_doc("doc_new", period="FY2025", updated="2026-02-01T00:00:00Z"))
    assert db.resolve_doc_id("doc_old") == "doc_old"
    assert db.resolve_doc_id("MSFT", period="FY2024") == "doc_old"
    assert db.resolve_doc_id("MSFT") == "doc_new"
    try:
        db.resolve_doc_id("MSFT", period="FY2099")
    except KeyError:
        pass
    else:
        raise AssertionError("缺失期间应抛 KeyError")


__all__: list[str] = []
