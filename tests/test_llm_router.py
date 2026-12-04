from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from finreport.db import FinreportDB
from finreport.llm_router import LlmRouteConfig, classify_document_sections, route_xbrl_roles
from finreport.paths import FinreportPaths

# LLM 路由与语义分页：全部使用本地 Mock，离线运行。

_SECRET = "unit-test-secret"


def _config() -> LlmRouteConfig:
    """测试配置，密钥不会进入缓存。"""
    return LlmRouteConfig(base_url="http://localhost:1/v1", api_key=_SECRET, model="mock")


def _response(payload: Any) -> bytes:
    """构造 OpenAI 兼容响应。"""
    content = json.dumps(payload, ensure_ascii=False)
    return json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")


def _doc(doc_id: str) -> dict[str, Any]:
    """最小文档行。"""
    return {
        "doc_id": doc_id,
        "file_hash": f"h-{doc_id}",
        "filename": "sample.pdf",
        "source_format": "pdf",
        "market": "CN",
        "ticker": "600519",
        "fiscal_period": "FY2024",
        "storage_uri": f"raw/{doc_id}/sample.pdf",
        "byte_size": 10,
        "parser_version": "1.0.7",
        "status": "SUCCESS",
        "quality_status": "PASS",
        "quality_json": {},
        "toc_json": [],
    }


def test_route_xbrl_roles_validates_hallucination_and_period(tmp_path: Path) -> None:
    """拦截幻觉 Role ID 与 duration 权益表；缓存命中不重复请求。"""
    paths = FinreportPaths(tmp_path / "home")
    paths.ensure()
    candidates = [
        {
            "id": "R1",
            "role": "Income",
            "title": "Income",
            "row_count": 15,
            "period_type": "duration",
            "sample_concepts": ["Revenues"],
        },
        {
            "id": "R2",
            "role": "Balance",
            "title": "Balance",
            "row_count": 30,
            "period_type": "instant",
            "sample_concepts": ["Assets"],
        },
        {
            "id": "R3",
            "role": "Equity",
            "title": "Equity",
            "row_count": 20,
            "period_type": "duration",
            "sample_concepts": ["StockholdersEquity"],
        },
        {
            "id": "R4",
            "role": "Cash",
            "title": "Cash",
            "row_count": 10,
            "period_type": "duration",
            "sample_concepts": ["Cash"],
        },
    ]
    calls = 0

    def transport(_request: Any, _timeout: float) -> bytes:
        nonlocal calls
        calls += 1
        return _response(
            {"income_statement": "R1", "balance_sheet": "R3", "cash_flow_statement": "R99"}
        )

    selected, warnings = route_xbrl_roles(
        candidates, doc_id="doc_route", config=_config(), paths=paths, transport=transport
    )
    assert selected == {"income_statement": "R1"}
    assert any("未知 Role ID" in item for item in warnings)
    assert any("不符合" in item for item in warnings)
    again, _ = route_xbrl_roles(
        candidates, doc_id="doc_route", config=_config(), paths=paths, transport=transport
    )
    assert again == selected
    assert calls == 1


def test_classify_document_sections_covers_all_units(tmp_path: Path) -> None:
    """脏输出经硬校验后 0 重叠、100% 覆盖，缓存不含密钥。"""
    paths = FinreportPaths(tmp_path / "home")
    paths.ensure()
    db = FinreportDB(paths)
    units = [
        {
            "unit_index": index,
            "unit_kind": "pdf_page",
            "page_number": index + 1,
            "dom_path": None,
            "data_source": "pdf_text",
            "is_ocr_placeholder": 0,
            "text": f"page {index + 1}",
            "tables_json": [],
            "est_tokens": 100,
        }
        for index in range(5)
    ]
    db.replace_parsed_content(_doc("doc_section"), units)
    calls = 0

    def transport(_request: Any, _timeout: float) -> bytes:
        nonlocal calls
        calls += 1
        return _response(
            [
                {
                    "title": "收入",
                    "category": "revenue_segment",
                    "importance": "high",
                    "unit_start": 0,
                    "unit_end": 1,
                    "summary": "收入概览",
                },
                {
                    "title": "重叠",
                    "category": "other",
                    "importance": "medium",
                    "unit_start": 1,
                    "unit_end": 3,
                },
                {
                    "title": "脏分类",
                    "category": "not_allowed",
                    "importance": "wrong",
                    "unit_start": 3,
                    "unit_end": 3,
                },
                {
                    "title": "越界",
                    "category": "risk_factors",
                    "importance": "low",
                    "unit_start": 9,
                    "unit_end": 10,
                },
            ]
        )

    result = classify_document_sections(
        db, "doc_section", config=_config(), paths=paths, transport=transport
    )
    notes = db.list_notes("doc_section")
    ranges = [(int(note["unit_start"]), int(note["unit_end"])) for note in notes]
    assert ranges == sorted(ranges)
    assert all(left <= right for left, right in ranges)
    covered: set[int] = set()
    for left, right in ranges:
        covered.update(range(left, right + 1))
    assert covered == set(range(5))
    assert any(note["category"] == "uncategorized" for note in notes)
    assert result["count"] == len(notes)
    classify_document_sections(
        db, "doc_section", config=_config(), paths=paths, transport=transport
    )
    assert calls == 1
    cached = "\n".join(path.read_text(encoding="utf-8") for path in paths.llm_cache.rglob("*.json"))
    assert _SECRET not in cached


__all__: list[str] = []
