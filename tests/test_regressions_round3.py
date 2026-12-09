from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from finreport.db import FinreportDB
from finreport.llm_router import (
    LlmRouteConfig,
    _json_object,
    classify_document_sections,
    route_xbrl_roles,
)
from finreport.paths import FinreportPaths
from finreport.pipeline import ingest_file
from finreport.read.brief import build_brief
from finreport.read.compare import _period_sort, compare_filings
from finreport.read.radar import analyze_radar
from finreport.read.statements import StatementLine, build_compact_statements

# 第三轮静态复查的回归门禁：跨期同比取行内两期、EPS 小数、单位缩放一致性、
# 币种误匹配、雷达基准同源、缓存损坏自愈、财年解析变体。


def _doc(
    doc_id: str, fmt: str = "pdf", ticker: str = "MSFT", period: str = "FY2025"
) -> dict[str, Any]:
    """文档行。"""
    return {
        "doc_id": doc_id,
        "file_hash": f"h-{doc_id}",
        "filename": f"{doc_id}.pdf",
        "source_format": fmt,
        "market": "US",
        "ticker": ticker,
        "fiscal_period": period,
        "storage_uri": f"raw/{doc_id}/sample.pdf",
        "byte_size": 10,
        "parser_version": "1.0.7",
        "status": "SUCCESS",
        "quality_status": "PASS",
        "quality_json": {},
        "toc_json": [],
    }


def _pdf_unit(
    index: int, page: int, headers: list[str], rows: list[list[str]], unit: str = "USD"
) -> dict[str, Any]:
    """结构化表格 unit。"""
    return {
        "unit_index": index,
        "unit_kind": "pdf_page",
        "page_number": page,
        "dom_path": None,
        "data_source": "pdf_text",
        "is_ocr_placeholder": 0,
        "text": "收入",
        "tables_json": [{"page": page, "headers": headers, "rows": rows, "unit": unit}],
    }


def _seed_pdf(
    db: FinreportDB,
    doc_id: str,
    unit: dict[str, Any],
    ticker: str = "MSFT",
    period: str = "FY2025",
) -> None:
    """文档 + 单页损益表 TOC。"""
    db.replace_parsed_content(_doc(doc_id, ticker=ticker, period=period), [unit])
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


def test_compare_yoy_uses_row_own_two_periods(tmp_path: Path) -> None:
    """行缺全局最新期时，同比仍按该行自己的最近两期计算，而不是 N/A。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    _seed_pdf(db, "doc_a", _pdf_unit(0, 1, ["项目", "FY2025"], [["收入", "120"]]))
    _seed_pdf(
        db,
        "doc_b",
        _pdf_unit(
            0,
            1,
            ["项目", "FY2024", "FY2023"],
            [["研发费用", "30", "20"], ["收入", "100", "90"]],
        ),
    )
    result = compare_filings(db, ["doc_a", "doc_b"], statement="income")
    assert result.periods == ["FY2025", "FY2024", "FY2023"]
    by_label = {row["label"]: row for row in result.rows}
    assert by_label["研发费用"]["yoy_pct"] == "+50.0%"
    assert by_label["收入"]["yoy_pct"] == "+20.0%"


def test_compare_keeps_eps_decimals(tmp_path: Path) -> None:
    """对比表不得把每股指标抹成整数。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    _seed_pdf(
        db,
        "doc_a",
        _pdf_unit(0, 1, ["项目", "FY2025"], [["收入", "120"], ["每股收益", "1.25"]]),
    )
    result = compare_filings(db, ["doc_a"], statement="income")
    assert "| 1.25 |" in result.markdown


def test_period_sort_ties_are_deterministic() -> None:
    """数字相同的期间（本期/上期）排序稳定，本期在前。"""
    assert sorted(["上期", "本期"], key=_period_sort, reverse=True) == ["本期", "上期"]
    assert sorted(["上期", "本期"], key=_period_sort, reverse=True) == sorted(
        ["本期", "上期"], key=_period_sort, reverse=True
    )


def test_unitless_value_is_not_scaled(tmp_path: Path) -> None:
    """无单位值按行单位参与整除校验，不得被百万缩放误伤。"""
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
                        },
                        {"fact_id": "f2", "value": 1234.567, "period": {"instant": "2024-12-31"}},
                    ],
                }
            ],
        }
    ]
    facts = [
        {
            "fact_id": "f1",
            "concept": "Revenue",
            "value_raw": "1000000",
            "unit": "USD",
            "dimensions_json": [],
        },
        {
            "fact_id": "f2",
            "concept": "Revenue",
            "value_raw": "1234.567",
            "unit": "USD",
            "dimensions_json": [],
        },
    ]
    db.replace_parsed_content(_doc("doc_scale", "inline_xbrl"), [], facts=facts, views=views)
    result = build_compact_statements(db, "doc_scale")
    values = {line.label: line.values for line in result.lines}
    assert values["Revenue"]["2025-12-31"] == 1000000.0
    assert values["Revenue"]["2024-12-31"] == 1234.567


def test_zero_value_raw_preserved(tmp_path: Path) -> None:
    """value_raw 缺失时零值不得被 or 短路成空串。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    views = [
        {
            "statement": "income_statement",
            "role": "R",
            "title": "Income",
            "rows": [
                {
                    "concept": "Impairment",
                    "label": "Impairment",
                    "abstract": False,
                    "values": [
                        {
                            "fact_id": "f3",
                            "value": 0,
                            "period": {"instant": "2025-12-31"},
                            "unit": "USD",
                        }
                    ],
                }
            ],
        }
    ]
    facts = [
        {"fact_id": "f3", "concept": "Impairment", "unit": "USD", "dimensions_json": []}
    ]
    db.replace_parsed_content(_doc("doc_zero", "inline_xbrl"), [], facts=facts, views=views)
    build_compact_statements(db, "doc_zero")
    assert db.get_ref("doc_zero", "f1")["value_raw"] == "0"


def test_currency_not_matched_by_gongyuan(tmp_path: Path) -> None:
    """"公元2024年"不得被识别为币种"元"；"单位：元"仍可识别。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    unit = _pdf_unit(0, 1, ["项目", "2024"], [["收入", "100"]], unit="")
    unit["text"] = "公元2024年年度报告 收入"
    _seed_pdf(db, "doc_ad", unit)
    assert build_compact_statements(db, "doc_ad").currency == ""

    unit2 = _pdf_unit(0, 1, ["项目", "2024"], [["收入", "100"]], unit="")
    unit2["text"] = "单位：元 收入"
    _seed_pdf(db, "doc_yuan", unit2)
    assert build_compact_statements(db, "doc_yuan").currency == "元"


def test_radar_max_abs_metrics_from_same_row() -> None:
    """max_abs_value/label/ref 必须来自同一行（按最近期口径）。"""
    lines = [
        StatementLine("income", "收入", values={"2025": 100.0, "2024": 90.0}, refs={"2025": "f1"}),
        StatementLine("income", "资产", values={"2025": 50.0, "2024": 5000.0}, refs={"2024": "f2"}),
    ]
    report = analyze_radar("doc_r", lines)
    metrics = report.metrics["income"]
    assert metrics["max_abs_value"] == 100.0
    assert metrics["max_abs_label"] == "收入"
    assert metrics["max_abs_ref"] == "f1"


def test_brief_facts_populated(tmp_path: Path) -> None:
    """brief 的 facts 不再是永远为空的占位。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    _seed_pdf(db, "doc_brief", _pdf_unit(0, 1, ["项目", "FY2025"], [["收入", "100"]]))
    brief = build_brief(db, "doc_brief", out_dir=tmp_path / "out")
    assert brief.facts
    assert any(fact["label"] == "收入" for fact in brief.facts)


def test_resolve_doc_id_by_year_matches_filing_variants(tmp_path: Path) -> None:
    """FY2024_10K / FY2024H1 等变体可按财年解析，年报优先于季度。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    for doc_id, ticker, period in (
        ("doc_10k", "AAPL", "FY2024_10K"),
        ("doc_q1", "AAPL", "FY2024_Q1"),
        ("doc_prev", "AAPL", "FY2023_10K"),
        ("doc_hk_annual", "01810", "FY2024"),
        ("doc_hk_h1", "01810", "FY2024H1"),
    ):
        db.replace_parsed_content(_doc(doc_id, ticker=ticker, period=period), [])
    assert db.resolve_doc_id_by_year("AAPL", 2024) == "doc_10k"
    assert db.resolve_doc_id_by_year("01810", 2024) == "doc_hk_annual"
    with pytest.raises(KeyError):
        db.resolve_doc_id_by_year("AAPL", 2020)


def test_json_object_prefers_earliest_bracket() -> None:
    """对象内含数组时不得被误截成数组。"""
    assert _json_object('结果如下：{"rows": [1, 2]} 完毕') == {"rows": [1, 2]}
    assert _json_object('[{"a": 1}, {"b": 2}]') == [{"a": 1}, {"b": 2}]


def test_corrupted_llm_cache_recovers(tmp_path: Path) -> None:
    """损坏缓存被清除并重新请求，而不是永久抛错。"""
    paths = FinreportPaths(tmp_path / "home")
    paths.ensure()
    config = LlmRouteConfig(
        base_url="http://localhost:1/v1", api_key="unit-test-secret", model="mock"
    )
    candidates = [
        {"id": "R1", "period_type": "duration", "title": "Income"},
        {"id": "R2", "period_type": "instant", "title": "Balance"},
    ]
    payload = {"income_statement": "R1", "balance_sheet": "R2", "cash_flow_statement": None}
    calls: list[int] = []

    def transport(request: Any, timeout: float) -> bytes:
        calls.append(1)
        content = json.dumps(payload, ensure_ascii=False)
        return json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")

    selected, _ = route_xbrl_roles(
        candidates, doc_id="doc_c", config=config, paths=paths, transport=transport
    )
    assert selected["income_statement"] == "R1"
    assert len(calls) == 1

    cache_files = list(paths.llm_cache.rglob("*.json"))
    assert cache_files
    for cache_file in cache_files:
        cache_file.write_text("{truncated", encoding="utf-8")

    selected, _ = route_xbrl_roles(
        candidates, doc_id="doc_c", config=config, paths=paths, transport=transport
    )
    assert selected["income_statement"] == "R1"
    assert len(calls) == 2


def test_ingest_file_zero_units_with_llm_route(tmp_path: Path) -> None:
    """零 unit 文档在 llm_route 下不抛 KeyError（分类提前返回无 entries）。"""
    paths = FinreportPaths(tmp_path / "home")
    paths.ensure()
    source = tmp_path / "empty.html"
    source.write_bytes(b"<html></html>")
    summary = ingest_file(source, paths=paths, llm_route=True)
    assert summary["doc_id"]


def test_classify_zero_units_shape(tmp_path: Path) -> None:
    """零 unit 分类提前返回的字典没有 entries 键。"""
    paths = FinreportPaths(tmp_path / "home")
    paths.ensure()
    db = FinreportDB(paths)
    db.replace_parsed_content(_doc("doc_nounits"), [])
    config = LlmRouteConfig()
    result = classify_document_sections(db, "doc_nounits", config=config, paths=paths)
    assert "entries" not in result and result["count"] == 0
