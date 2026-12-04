from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from finreport.db import FinreportDB
from finreport.llm_router import _skeleton, classify_document_sections
from finreport.parse.xbrl import _build_views, _role_candidates
from finreport.paths import FinreportPaths
from finreport.pipeline import ingest_file

# LLM 语义路由与联调脚本回归：语义地图不被覆盖、schema 明确、非标 role 可路由、脚本不假绿。

_HTML = b"<html><body><h1>Income Statement</h1><p>Revenue 100</p></body></html>"


def _seed_doc(
    paths: FinreportPaths,
    doc_id: str,
    units: list[dict[str, Any]],
    fmt: str = "html",
) -> FinreportDB:
    """写入最小可解析文档。"""
    db = FinreportDB(paths)
    db.replace_parsed_content(
        {
            "doc_id": doc_id,
            "file_hash": f"h-{doc_id}",
            "filename": "sample.htm",
            "source_format": fmt,
            "market": "US",
            "ticker": "MSFT",
            "fiscal_period": "FY2025",
            "storage_uri": f"raw/{doc_id}/sample.htm",
            "byte_size": 10,
            "parser_version": "1.1.1",
            "status": "SUCCESS",
            "quality_status": "PASS",
            "quality_json": {},
            "toc_json": [],
        },
        units,
    )
    return db


def _unit(index: int, text: str, page: int | None = None) -> dict[str, Any]:
    """最小 unit。"""
    return {
        "unit_index": index,
        "unit_kind": "html_dom",
        "page_number": page,
        "dom_path": f"/html/body/p[{index + 1}]",
        "data_source": "html_dom",
        "is_ocr_placeholder": 0,
        "text": text,
        "tables_json": [],
        "est_tokens": 20,
    }


def test_llm_semantic_notes_survive_brief(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """分类写入的语义附注不得被 build_brief 的 TOC 地图覆盖。"""
    src = tmp_path / "sample.htm"
    src.write_bytes(_HTML)
    semantic = {
        "note_id": "S01",
        "title": "收入概览",
        "level": 1,
        "kind": "section",
        "page_start": 1,
        "page_end": 1,
        "unit_start": 0,
        "unit_end": 0,
        "est_tokens": 20,
        "category": "revenue_segment",
        "importance": "high",
        "summary": "收入",
        "source": "llm_semantic",
    }
    def fake_classify(db: FinreportDB, doc_id: str, **_kwargs: Any) -> dict[str, Any]:
        db.replace_notes(doc_id, [semantic])
        return {"count": 1, "entries": [semantic], "boilerplate_pages": 0}

    monkeypatch.setattr("finreport.pipeline.classify_document_sections", fake_classify)
    result = ingest_file(
        src,
        ticker="MSFT",
        market="US",
        fiscal_period="FY2025",
        paths=FinreportPaths(tmp_path / "home"),
        llm_route=True,
        llm_base_url="http://localhost:1/v1",
        llm_model="mock",
    )
    doc_id = result["doc_id"]
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    notes = db.list_notes(doc_id)
    assert notes and all(note["source"] == "llm_semantic" for note in notes)
    assert [note["note_id"] for note in notes] == ["S01"]
    brief_path = FinreportPaths(tmp_path / "home").pack_dir(doc_id) / "note_map.json"
    brief_notes = json.loads(brief_path.read_text(encoding="utf-8"))
    assert [note["note_id"] for note in brief_notes["notes"]] == ["S01"]


def test_classify_payload_has_schema_and_bounded_skeleton(tmp_path: Path) -> None:
    """分类 Prompt 明确输出字段与区间合并，骨架行数受限。"""
    paths = FinreportPaths(tmp_path / "home")
    db = _seed_doc(paths, "doc_schema", [_unit(i, f"paragraph {i}") for i in range(500)])
    assert len(_skeleton(db, "doc_schema").splitlines()) <= 400
    captured: list[dict[str, Any]] = []
    response = json.dumps({"choices": [{"message": {"content": "[]"}}]}).encode("utf-8")

    def transport(request: Any, _timeout: float) -> bytes:
        captured.append(json.loads(request.data.decode("utf-8")))
        return response

    from finreport.llm_router import LlmRouteConfig

    classify_document_sections(
        db,
        "doc_schema",
        config=LlmRouteConfig(base_url="http://a/v1", api_key="unit-test-secret", model="mock"),
        paths=paths,
        transport=transport,
    )
    payload = json.loads(captured[0]["messages"][1]["content"])
    fields = payload["output_schema"]["items"]
    assert {"unit_start", "unit_end", "title", "category", "importance", "summary"} <= set(fields)
    assert "25-40" in payload["rule"] and "连续区间" in payload["rule"]


def test_boilerplate_pages_counts_pages(tmp_path: Path) -> None:
    """套话页数按页段统计，不再等于块数。"""
    paths = FinreportPaths(tmp_path / "home")
    db = _seed_doc(paths, "doc_pages", [_unit(i, f"p{i}", i + 1) for i in range(6)])
    rows = [
        {
            "title": "套话",
            "category": "boilerplate_governance_esg",
            "importance": "boilerplate",
            "unit_start": 0,
            "unit_end": 4,
        }
    ]
    response = json.dumps(
        {"choices": [{"message": {"content": json.dumps(rows, ensure_ascii=False)}}]}
    ).encode("utf-8")
    from finreport.llm_router import LlmRouteConfig

    result = classify_document_sections(
        db,
        "doc_pages",
        config=LlmRouteConfig(base_url="http://a/v1", api_key="unit-test-secret", model="mock"),
        paths=paths,
        transport=lambda *_a, **_k: response,
    )
    assert result["boilerplate_pages"] == 5


class _QName:
    """最小 QName 替身。"""

    def __init__(self, local: str) -> None:
        self.localName = local

    def __str__(self) -> str:
        return f"us-gaap:{self.localName}"


class _Concept:
    """可哈希的概念替身，Arelle 关系图以其作为键。"""

    def __init__(self, local: str, abstract: bool = False) -> None:
        self.qname = _QName(local)
        self.isAbstract = abstract

    def label(self, *_args: Any, **_kwargs: Any) -> str:
        return ""


def _fake_model() -> Any:
    """构造带非标 role 的 Presentation 关系替身。"""
    parent = _Concept("Statement", abstract=True)
    child = _Concept("Revenue")
    role = "http://example.com/role/CustomStatement"
    rel = SimpleNamespace(
        linkrole=role,
        fromModelObject=parent,
        toModelObject=child,
        order=1,
    )
    return SimpleNamespace(
        relationshipSet=lambda _arcrole: SimpleNamespace(modelRelationships=[rel]),
        label=lambda *_a, **_k: "",
    )


def test_unknown_role_is_offered_to_llm() -> None:
    """非标 role 不再被规则过滤，且枚举可迭代不会崩溃。"""
    facts = [
        {
            "concept": "us-gaap:Revenue",
            "dimensions_json": [],
            "period_start": "2025-01-01",
            "period_end": "2025-12-31",
            "instant": None,
        }
    ]
    candidates = _role_candidates(_fake_model(), facts)
    assert candidates
    assert any(item["rule_key"] == "other" for item in candidates)


def test_llm_selected_unknown_role_builds_view() -> None:
    """LLM 选中的非标 role 可以按指定主表类型产出视图。"""
    facts = [
        {
            "concept": "us-gaap:Revenue",
            "fact_id": "f1",
            "dimensions_json": [],
            "value_numeric": 100,
            "period_start": "2025-01-01",
            "period_end": "2025-12-31",
            "instant": None,
            "unit": "USD",
        }
    ]
    views, _warnings = _build_views(
        _fake_model(),
        facts,
        selected_roles={"income_statement": "http://example.com/role/CustomStatement"},
    )
    assert any(view["statement"] == "income_statement" for view in views)


def test_verify_script_fails_on_empty_semantic_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """map 为空或 section 0 tokens 时联调脚本退出码必须为 1。"""
    script = Path(__file__).resolve().parents[1] / "scripts" / "verify_llm_classify.py"
    spec = importlib.util.spec_from_file_location("verify_llm_classify_under_test", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setenv("FINREPORT_LLM_API_KEY", "unit-test-secret")
    monkeypatch.setenv("FINREPORT_LLM_BASE_URL", "http://localhost:1/v1")
    calls = 0

    def fake_run(_argv: list[str], _env: dict[str, str]) -> tuple[int, str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 0, json.dumps({"doc_id": "doc_verify"}), ""
        if calls == 2:
            return 0, json.dumps({"notes": []}), ""
        return 0, json.dumps({"est_tokens": 0, "truncated": False}), ""

    monkeypatch.setattr(module, "_run", fake_run)
    assert module.main(["dummy.htm", "--home", str(tmp_path / "home")]) == 1
    capsys.readouterr()


__all__: list[str] = []
