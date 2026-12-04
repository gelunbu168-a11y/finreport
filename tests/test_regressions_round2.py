from __future__ import annotations

import io
import json
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from finreport.cli import main
from finreport.db import FinreportDB
from finreport.fetch import sec_edgar
from finreport.llm_router import LlmRouteConfig, classify_document_sections
from finreport.parse.html import parse_html
from finreport.parse.parser import parse_document
from finreport.paths import FinreportPaths
from finreport.pipeline import ingest_file, ingest_manifest, run_company

# 第二轮静态复查的回归门禁：下载隔离、ZIP 附件、状态一致性与热点优化。

_HTML = (
    b"<html><body><h1>Income Statement</h1>"
    b"<p>Revenue 100</p>"
    b"<table><tr><th>Item</th><th>2025</th></tr>"
    b"<tr><td>Revenue</td><td>100</td></tr></table></body></html>"
)


def test_fetch_and_run_use_isolated_download_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fetch/run 未显式 --out 时把 out_root=None 交给下载器隔离。"""
    seen: list[tuple[str, Any]] = []

    def fake_download(ticker: str, **kwargs: Any) -> dict[str, Any]:
        seen.append((ticker, kwargs.get("out_root")))
        return {"ticker": ticker, "manifest_path": str(tmp_path / "download_manifest.json")}

    monkeypatch.setattr("finreport.cli.download_company", fake_download)
    home = str(tmp_path / "home")
    for ticker in ("MSFT", "600519"):
        assert main(["--home", home, "fetch", ticker, "--latest"]) == 0
    assert seen == [("MSFT", None), ("600519", None)]
    capsys.readouterr()

    def fake_download_in_pipeline(ticker: str, **kwargs: Any) -> dict[str, Any]:
        seen.append((ticker, kwargs.get("out_root")))
        return {
            "ticker": ticker,
            "market": "US",
            "manifest_path": str(tmp_path / "download_manifest.json"),
        }

    monkeypatch.setattr("finreport.pipeline.download_company", fake_download_in_pipeline)
    monkeypatch.setattr("finreport.pipeline.ingest_manifest", lambda *_a, **_k: {"success": True})
    run_company("MSFT", latest_only=True, paths=FinreportPaths(home))
    assert seen[-1] == ("MSFT", None)


def test_download_root_respects_caller_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """out_root=None 时按调用方 home 的市场/公司目录隔离，而非全局默认目录。"""
    from finreport.fetch import sec_edgar as sec_module

    monkeypatch.setitem(sys.modules, "requests", ModuleType("requests"))
    bs4_stub = ModuleType("bs4")
    bs4_stub.BeautifulSoup = object
    monkeypatch.setitem(sys.modules, "bs4", bs4_stub)
    paths = FinreportPaths(tmp_path / "home")
    captured: list[str] = []

    def fake_download(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured.append(str(args[3]))
        return {"manifest_path": str(Path(captured[-1]) / "download_manifest.json")}

    monkeypatch.setattr(sec_module, "download_company", fake_download)
    monkeypatch.setattr("finreport.fetch.hkex.download_company", fake_download)
    monkeypatch.setattr("finreport.fetch.cninfo.download_company", fake_download)
    from finreport.fetch import download_company

    download_company("MSFT", latest_only=True, paths=paths)
    assert str(paths.downloads / "US" / "US_MSFT") == captured[0]


def test_zip_selects_ixbrl_main_and_lands_attachments(tmp_path: Path) -> None:
    """ZIP 按内容选主报告，XSD/linkbase 与主 HTML 同目录落盘。"""
    main_html = (
        b'<html><body><ix:nonFraction name="us-gaap:Revenue">100</ix:nonFraction>'
        b"<table><tr><th>Item</th></tr></table></body></html>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("exhibit_a.htm", b"<html><body>exhibit</body></html>")
        archive.writestr("reports/R2.htm", b"<html><body>R2</body></html>")
        archive.writestr("primary.htm", main_html)
        archive.writestr("taxonomy/primary.xsd", b"<schema/>")
        archive.writestr("taxonomy/primary_cal.xml", b"<linkbase/>")
    raw = buffer.getvalue()

    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    result = parse_document(raw, db=db, paths=paths)
    assert result["source_format"] == "inline_xbrl"
    assert sorted(result["zip_attachments"]) == ["primary.xsd", "primary_cal.xml"]
    document = db.get_document(result["doc_id"]) or {}
    raw_dir = (paths.store / str(document["storage_uri"])).parent
    assert (raw_dir / "primary_cal.xml").read_bytes() == b"<linkbase/>"
    assert (raw_dir / "primary.xsd").read_bytes() == b"<schema/>"
    assert (paths.store / str(result["archive_uri"])).read_bytes() == raw


def test_sec_cached_with_taxonomy_error_is_failure(tmp_path: Path) -> None:
    """主文档命中缓存但 taxonomy 失败时状态必须为 downloaded_with_errors。"""
    root = tmp_path / "sec"
    raw = root / "FY2024_10K" / "raw"
    raw.mkdir(parents=True)
    (raw / "msft.htm").write_bytes(b"<html>cached</html>")
    (raw / "FilingSummary.xml").write_bytes(b"<FilingSummary></FilingSummary>")
    filing = sec_edgar.SECFiling(
        form="10-K",
        filing_date="2025-01-01",
        report_date="2024-12-31",
        accession="0000000000-25-000001",
        primary_document="msft.htm",
    )
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        sec_edgar,
        "_download_taxonomy",
        lambda *_a, **_k: ([], [{"file": "index.json", "error": "offline"}]),
    )
    try:
        record = sec_edgar.download_filing(filing, 789019, str(root))
    finally:
        monkeypatch.undo()
    assert record["status"] == "downloaded_with_errors"
    assert record["taxonomy_errors"]


def test_manifest_fetch_error_makes_success_false_and_cli_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """fetch_status=downloaded_with_errors 计入失败数，JSON 与退出码一致。"""
    root = tmp_path / "downloads" / "US" / "MSFT"
    raw = root / "raw"
    raw.mkdir(parents=True)
    (raw / "msft.htm").write_bytes(_HTML)
    manifest_path = root / "download_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "ticker": "MSFT",
                "market": "US",
                "items": {
                    "FY2025_10K": {
                        "fiscal_period": "FY2025",
                        "file": "msft.htm",
                        "path": "raw/msft.htm",
                        "status": "downloaded_with_errors",
                        "taxonomy_errors": [{"file": "index.json", "error": "offline"}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    result = ingest_manifest(manifest_path, paths=FinreportPaths(tmp_path / "home"))
    assert result["success"] is False
    assert result["failed_count"] == 1
    assert result["items"][0]["status"] == "ingested"
    assert main(["--home", str(tmp_path / "home"), "ingest", str(manifest_path)]) == 1
    capsys.readouterr()


def test_cache_hit_keeps_quality_status(tmp_path: Path) -> None:
    """缓存命中与首次解析返回相同的质量状态。"""
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    first = parse_document(_HTML, db=db, paths=paths)
    second = parse_document(_HTML, db=db, paths=paths, ticker="MSFT")
    assert second["cached"] is True
    assert second["quality_status"] == first["quality_status"] == "PASS"


def test_cache_hit_does_not_overwrite_report_type(tmp_path: Path) -> None:
    """未显式指定报告类型时，缓存补写不得把季度改成年度。"""
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    first = parse_document(_HTML, db=db, paths=paths, ticker="MSFT", report_type="quarterly")
    parse_document(_HTML, db=db, paths=paths, ticker="MSFT")
    document = db.get_document(first["doc_id"]) or {}
    assert document["report_type"] == "quarterly"


def test_classifier_skips_non_object_rows(tmp_path: Path) -> None:
    """列表中的 null/字符串项只跳过并记录 warning。"""
    paths = FinreportPaths(tmp_path / "home")
    paths.ensure()
    db = FinreportDB(paths)
    unit = {
        "unit_index": 0,
        "unit_kind": "html_dom",
        "page_number": None,
        "dom_path": "/html/body/p[1]",
        "data_source": "html_dom",
        "is_ocr_placeholder": 0,
        "text": "Revenue 100",
        "tables_json": [],
    }
    db.replace_parsed_content(
        {
            "doc_id": "doc_nonobj",
            "file_hash": "h-nonobj",
            "filename": "sample.htm",
            "source_format": "html",
            "market": "US",
            "ticker": "MSFT",
            "fiscal_period": "FY2025",
            "storage_uri": "raw/doc_nonobj/sample.htm",
            "byte_size": 10,
            "parser_version": "1.1.1",
            "status": "SUCCESS",
            "quality_status": "PASS",
            "quality_json": {},
            "toc_json": [],
        },
        [unit],
    )
    rows = [
        None,
        "not-an-object",
        {
            "title": "收入",
            "category": "revenue_segment",
            "importance": "high",
            "unit_start": 0,
            "unit_end": 0,
        },
    ]
    response = json.dumps(
        {"choices": [{"message": {"content": json.dumps(rows, ensure_ascii=False)}}]}
    ).encode("utf-8")
    result = classify_document_sections(
        db,
        "doc_nonobj",
        config=LlmRouteConfig(base_url="http://a/v1", api_key="unit-test-secret", model="mock"),
        paths=paths,
        transport=lambda *_a, **_k: response,
    )
    assert result["count"] == 1
    assert any("非对象项" in warning for warning in result["warnings"])


def test_ingest_builds_note_map_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """普通入库只构建一次附注地图。"""
    src = tmp_path / "sample.htm"
    src.write_bytes(_HTML)
    calls: list[str] = []

    def counted(label: str, original: Any) -> Any:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            calls.append(label)
            return original(*args, **kwargs)

        return wrapper

    from finreport import pipeline as pipeline_module
    from finreport.read import brief as brief_module

    monkeypatch.setattr(
        pipeline_module, "build_note_map", counted("pipeline", pipeline_module.build_note_map)
    )
    monkeypatch.setattr(
        brief_module, "build_note_map", counted("brief", brief_module.build_note_map)
    )
    ingest_file(
        src,
        ticker="MSFT",
        market="US",
        fiscal_period="FY2025",
        paths=FinreportPaths(tmp_path / "home"),
    )
    assert calls == ["pipeline"]


def test_html_candidates_are_bounded() -> None:
    """max_units 是实际候选上限，超限仍给出 HTML-UNIT-001。"""
    paragraphs = "".join(f"<p>paragraph {index}</p>" for index in range(50))
    raw = ("<html><body>" + paragraphs + "</body></html>").encode()
    result = parse_html(raw, max_units=3)
    assert len(result["units"]) == 3
    assert any(item["code"] == "HTML-UNIT-001" for item in result["diagnostics"])


__all__: list[str] = []
