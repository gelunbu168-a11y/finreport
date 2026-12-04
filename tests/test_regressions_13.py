from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pymupdf
import pytest

from finreport.cli import main
from finreport.db import FinreportDB
from finreport.fetch import sec_edgar
from finreport.llm_router import LlmRouteConfig, _ask, classify_document_sections
from finreport.parse.html import parse_html
from finreport.parse.parser import parse_document
from finreport.parse.pdf import parse_pdf
from finreport.paths import FinreportPaths
from finreport.pipeline import ingest_manifest
from finreport.read.brief import build_brief
from finreport.read.compare import compare_filings

# 13 项静态审查问题的回归门禁：数据正确性、严格退出码与性能热点行为。

_HTML = (
    b"<html><body><p>Revenue 100</p><table>"
    b"<tr><th>Item</th><th>2025</th></tr><tr><td>Revenue</td><td>100</td></tr>"
    b"</table></body></html>"
)


def _doc(doc_id: str, period: str = "FY2025", fmt: str = "pdf") -> dict[str, Any]:
    """最小文档行。"""
    return {
        "doc_id": doc_id,
        "file_hash": f"h-{doc_id}",
        "filename": f"{doc_id}.{fmt}",
        "source_format": fmt,
        "market": "US",
        "ticker": "MSFT",
        "fiscal_period": period,
        "storage_uri": f"raw/{doc_id}/sample.{fmt}",
        "byte_size": 10,
        "parser_version": "1.1.0",
        "status": "SUCCESS",
        "quality_status": "PASS",
        "quality_json": {},
        "toc_json": [],
    }


def _unit(
    index: int = 0,
    page: int = 1,
    text: str = "text",
    tables: list[Any] | None = None,
) -> dict[str, Any]:
    """最小 unit。"""
    return {
        "unit_index": index,
        "unit_kind": "pdf_page",
        "page_number": page,
        "dom_path": None,
        "data_source": "pdf_text",
        "is_ocr_placeholder": 0,
        "text": text,
        "tables_json": tables or [],
    }


def test_pdf_page_state_does_not_leak(tmp_path: Path) -> None:
    """普通页不得继承末页的 OCR 状态与正文。"""
    document = pymupdf.open()
    first = document.new_page()
    first.insert_text((30, 40), "Consolidated Statements Revenue 100 " + "x" * 80, fontsize=10)
    second = document.new_page()
    second.insert_text((30, 40), "x", fontsize=10)
    source = tmp_path / "two-pages.pdf"
    document.save(source)
    document.close()

    units = parse_pdf(source, paths=tmp_path / "home", file_hash="h" * 64)["units"]
    assert len(units) == 2
    assert units[0]["data_source"] == "pdf_text"
    assert units[0]["is_ocr_placeholder"] == 0
    assert units[1]["data_source"] == "pdf_partial_missing"
    assert units[1]["is_ocr_placeholder"] == 1


def test_sec_manifest_has_relative_path_and_no_default_r_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEC manifest 写入 period/raw 相对路径，R 文件默认不下载。"""
    monkeypatch.setenv("SEC_USER_AGENT", "UnitTestResearch/1.0 (ci@finreport-tests.invalid)")
    root = tmp_path / "sec"
    raw = root / "FY2024_10K" / "raw"
    raw.mkdir(parents=True)
    (raw / "msft.htm").write_bytes(b"<html>main</html>")
    filing = sec_edgar.SECFiling(
        form="10-K",
        filing_date="2025-01-01",
        report_date="2024-12-31",
        accession="0000000000-25-000001",
        primary_document="msft.htm",
    )

    def fake_get(url: str, ua: str | None = None) -> bytes:
        if "FilingSummary.xml" in url:
            return (
                b"<FilingSummary><Report><ShortName>Income</ShortName>"
                b"<HtmlFileName>R2.htm</HtmlFileName></Report></FilingSummary>"
            )
        if "index.json" in url:
            return b'{"directory":{"item":[]}}'
        return b"<html>R2</html>"

    with (
        patch.object(sec_edgar, "http_get", side_effect=fake_get),
        patch.object(sec_edgar.time, "sleep"),
        patch.object(sec_edgar, "ticker_to_cik", return_value=789019),
        patch.object(sec_edgar, "fetch_submissions", return_value=[filing]),
    ):
        records = sec_edgar.download_company("MSFT", {2024}, ["annual"], str(root))

    expected = os.path.join("FY2024_10K", "raw", "msft.htm")
    assert records[0]["path"] == expected
    assert records[0]["downloaded_r_files"] == 0
    assert not (raw / "reports" / "R2.htm").exists()
    manifest = json.loads((root / "download_manifest.json").read_text(encoding="utf-8"))
    assert manifest["items"]["FY2024_10K"]["path"] == expected


def _seed_manifest(tmp_path: Path, relative: str, *, exists: bool = True) -> Path:
    """构造使用新 path 字段的 manifest。"""
    root = tmp_path / "downloads" / "US" / "MSFT"
    source = root / relative
    if exists:
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(_HTML)
    manifest = {
        "ticker": "MSFT",
        "market": "US",
        "items": {
            "FY2025_10K": {"fiscal_period": "FY2025", "file": source.name, "path": relative}
        },
    }
    path = root / "download_manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_ingest_manifest_resolves_nested_period_path(tmp_path: Path) -> None:
    """ SEC 的 period/raw/<file> 布局可被入库解析。"""
    manifest_path = _seed_manifest(tmp_path, os.path.join("FY2025_10K", "raw", "msft.htm"))
    result = ingest_manifest(manifest_path, paths=FinreportPaths(tmp_path / "home"))
    assert result["ingested_count"] == 1
    assert result["missing_count"] == 0
    assert result["success"] is True
    assert result["items"][0]["status"] == "ingested"


def test_missing_item_makes_cli_nonzero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """任何 missing 都让 CLI 返回 1，即使其他字段看起来正常。"""
    manifest_path = _seed_manifest(tmp_path, "raw/absent.htm", exists=False)
    home = str(tmp_path / "home")
    result = ingest_manifest(manifest_path, paths=FinreportPaths(home))
    assert result["missing_count"] == 1
    assert result["success"] is False
    assert main(["--home", home, "ingest", str(manifest_path)]) == 1
    capsys.readouterr()


def test_cache_hit_patches_metadata_and_artifact_count(tmp_path: Path) -> None:
    """缓存命中补写 ticker/市场/期间，产物计数与落库一致。"""
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    first = parse_document(_HTML, db=db, paths=paths)
    second = parse_document(
        _HTML,
        db=db,
        paths=paths,
        ticker="MSFT",
        market="US",
        fiscal_period="FY2025",
    )
    assert second["cached"] is True
    doc = db.get_document(first["doc_id"]) or {}
    assert (doc["ticker"], doc["market"], doc["fiscal_period"]) == ("MSFT", "US", "FY2025")
    assert second["artifact_count"] == (
        len(db.list_units(first["doc_id"]))
        + len(db.list_facts(first["doc_id"]))
        + len(db.get_statement_views(first["doc_id"]))
    )


def test_html_bytes_and_zip_are_detected_by_content(tmp_path: Path) -> None:
    """无路径 HTML 字节识别为 html，ZIP 解压后按真实条目格式保存并留档。"""
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    html_result = parse_document(_HTML, db=db, paths=paths)
    assert html_result["source_format"] == "html"

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("primary.htm", _HTML)
    zipped = buffer.getvalue()
    zip_result = parse_document(zipped, db=db, paths=paths)
    assert zip_result["source_format"] == "html"
    assert zip_result["archive_uri"] and zip_result["archive_uri"].endswith(".zip")
    archive_path = paths.store / zip_result["archive_uri"]
    assert archive_path.read_bytes() == zipped


def test_compare_mixed_units_are_checked_per_row(tmp_path: Path) -> None:
    """混合单位表中同币种科目仍可同比。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    for doc_id, period, revenue, eps in (
        ("doc_a", "FY2025", "100", "5"),
        ("doc_b", "FY2024", "90", "4"),
    ):
        tables = [
            {"headers": ["项目", period], "rows": [["收入", revenue]], "unit": "USD"},
            {"headers": ["项目", period], "rows": [["每股收益", eps]], "unit": "USD/share"},
        ]
        db.replace_parsed_content(
            _doc(doc_id, period), [_unit(text="合并利润表", tables=tables)]
        )
    result = compare_filings(db, ["doc_a", "doc_b"])
    revenue_rows = [row for row in result.rows if "收入" in row["label"]]
    eps_rows = [row for row in result.rows if "每股" in row["label"]]
    assert revenue_rows and any("%" in str(row["yoy_pct"]) for row in revenue_rows)
    assert eps_rows and any("%" in str(row["yoy_pct"]) for row in eps_rows)
    assert not any("跨期主币种/单位不一致" in warning for warning in result.warnings)


def test_reparse_invalidates_notes_and_refs(tmp_path: Path) -> None:
    """强制重解析后 notes/refs 不残留旧 unit 定位。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    doc = _doc("doc_reparse")
    db.replace_parsed_content(doc, [_unit(text="old")])
    db.replace_notes(
        "doc_reparse",
        [
            {
                "note_id": "T1",
                "title": "旧附注",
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
    db.replace_refs("doc_reparse", [{"short_id": "f1", "concept": "Revenue"}])
    assert db.list_notes("doc_reparse") and db.list_refs("doc_reparse")

    db.replace_parsed_content(doc, [_unit(text="new")])
    assert db.list_notes("doc_reparse") == []
    assert db.list_refs("doc_reparse") == []


def test_llm_cache_key_includes_endpoint_and_reasoning(tmp_path: Path) -> None:
    """换服务地址或推理强度后不复用旧缓存。"""
    paths = FinreportPaths(tmp_path / "home")
    paths.ensure()
    calls = 0

    def transport(_request: Any, _timeout: float) -> bytes:
        nonlocal calls
        calls += 1
        return json.dumps({"choices": [{"message": {"content": '{"ok":true}'}}]}).encode("utf-8")

    def config(base_url: str, effort: str) -> LlmRouteConfig:
        return LlmRouteConfig(
            base_url=base_url,
            api_key="unit-test-secret",
            model="mock",
            reasoning_effort=effort,
        )

    first = config("http://a/v1", "none")
    second = config("http://b/v1", "high")
    payload = {"x": 1}
    _ask(first, payload, paths, "task", "doc", {"s": 1}, transport)
    _ask(first, payload, paths, "task", "doc", {"s": 1}, transport)
    _ask(second, payload, paths, "task", "doc", {"s": 1}, transport)
    assert calls == 2


def test_classifier_skips_malformed_unit_start(tmp_path: Path) -> None:
    """单个非法 unit_start 不再让整次分类失败。"""
    paths = FinreportPaths(tmp_path / "home")
    paths.ensure()
    db = FinreportDB(paths)
    units = [_unit(index=index, text=f"page {index + 1}") for index in range(4)]
    db.replace_parsed_content(_doc("doc_bad"), units)
    rows = [
        {
            "title": "坏值",
            "category": "other",
            "importance": "medium",
            "unit_start": "abc",
            "unit_end": 1,
        },
        {
            "title": "收入",
            "category": "revenue_segment",
            "importance": "high",
            "unit_start": 2,
            "unit_end": 3,
        },
    ]

    def transport(_request: Any, _timeout: float) -> bytes:
        return json.dumps(
            {"choices": [{"message": {"content": json.dumps(rows, ensure_ascii=False)}}]}
        ).encode("utf-8")

    result = classify_document_sections(
        db,
        "doc_bad",
        config=LlmRouteConfig(base_url="http://a/v1", api_key="unit-test-secret", model="mock"),
        paths=paths,
        transport=transport,
    )
    assert result["count"] >= 1
    assert any("unit_start" in warning for warning in result["warnings"])


def test_html_dedups_nested_text_and_reports_truncation() -> None:
    """嵌套同名正文只产出一个 unit，截断时显式告警。"""
    raw = (
        "<html><body><div><div>重复正文重复正文</div></div>"
        "<p>另一段独立正文</p></body></html>"
    ).encode()
    full = parse_html(raw)
    texts = [unit for unit in full["units"] if unit["unit_kind"] == "text"]
    assert len(texts) == 2
    assert sum("重复正文" in str(unit["text"]) for unit in texts) == 1
    truncated = parse_html(raw, max_units=1)
    assert any(item["code"] == "HTML-UNIT-001" for item in truncated["diagnostics"])


def test_brief_loads_units_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """brief 的三表、附注与统计复用同一次 units 加载。"""
    db = FinreportDB(FinreportPaths(tmp_path / "home"))
    db.replace_parsed_content(_doc("doc_brief"), [_unit(text="收入")])
    calls = 0
    original = FinreportDB.list_units

    def counting(self: FinreportDB, doc_id: str) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return original(self, doc_id)

    monkeypatch.setattr(FinreportDB, "list_units", counting)
    build_brief(db, "doc_brief", out_dir=tmp_path / "out")
    assert calls == 1


__all__: list[str] = []
