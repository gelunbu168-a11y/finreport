from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from finreport.cli import main
from finreport.db import FinreportDB
from finreport.fetch import sec_edgar
from finreport.parse.parser import parse_document
from finreport.paths import FinreportPaths
from finreport.pipeline import ingest_file, ingest_manifest

# 上线前修复：报告类型覆盖、质量摘要与退出码、SEC User-Agent 配置。

_HTML = (
    b"<html><body><h1>Income Statement</h1><p>Revenue 100</p>"
    b"<table><tr><th>Item</th><th>2025</th></tr>"
    b"<tr><td>Revenue</td><td>100</td></tr></table></body></html>"
)


def _cli(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, dict[str, Any], str]:
    """执行 CLI 并解析 stdout。"""
    code = main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out) if captured.out.strip() else {}
    return code, payload, captured.err


def _seed_manifest(tmp_path: Path, *, form: str = "10-K") -> tuple[Path, Path]:
    """离线构造单条 manifest。"""
    root = tmp_path / "downloads" / "US" / "MSFT"
    raw_dir = root / "raw"
    raw_dir.mkdir(parents=True)
    source = raw_dir / "sample.htm"
    source.write_bytes(_HTML)
    manifest = {
        "ticker": "MSFT",
        "market": "US",
        "items": {
            "FY2025": {
                "fiscal_period": "FY2025",
                "form": form,
                "file": "sample.htm",
                "path": "raw/sample.htm",
            }
        },
    }
    path = root / "download_manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path, source


def _fake_quality(status: str, code: str) -> Any:
    """构造超长检查项，验证摘要截断。"""

    def factory(_diagnostics: list[dict[str, Any]], **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": status,
            "counts_by_code": {code: 1},
            "checks": [
                {
                    "code": code,
                    "status": status,
                    "message": "诊断消息" * 60,
                    "samples": ["样本" * 80] * 12,
                }
            ],
        }

    return factory


def test_quarterly_parse_then_unspecified_ingest_keeps_quarterly(tmp_path: Path) -> None:
    """季度 parse 后未指定类型的单文件 ingest 不得覆盖为年度。"""
    source = tmp_path / "quarter.htm"
    source.write_bytes(_HTML)
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    first = parse_document(source, db=db, paths=paths, report_type="quarterly")
    result = ingest_file(source, paths=paths)
    assert result["doc_id"] == first["doc_id"]
    assert (db.get_document(first["doc_id"]) or {})["report_type"] == "quarterly"


def test_explicit_ingest_report_type_updates_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """显式 --report-type annual 时缓存命中也要更新为指定值。"""
    source = tmp_path / "quarter.htm"
    source.write_bytes(_HTML)
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    first = parse_document(source, db=db, paths=paths, report_type="quarterly")
    home = str(tmp_path / "home")
    code, payload, err = _cli(
        capsys, ["--home", home, "ingest", str(source), "--report-type", "annual"]
    )
    assert code == 0, err
    assert payload["doc_id"] == first["doc_id"]
    assert (db.get_document(first["doc_id"]) or {})["report_type"] == "annual"


def test_new_document_defaults_to_annual(tmp_path: Path) -> None:
    """新文档未指定类型仍按既有规则默认 annual。"""
    source = tmp_path / "new.htm"
    source.write_bytes(_HTML + b"<!--new-->")
    paths = FinreportPaths(tmp_path / "home")
    result = ingest_file(source, paths=paths)
    assert (FinreportDB(paths).get_document(result["doc_id"]) or {})["report_type"] == "annual"


def test_manifest_10q_is_quarterly(tmp_path: Path) -> None:
    """manifest 按 SEC form 区分 10-Q/10-K。"""
    manifest_path, _source = _seed_manifest(tmp_path, form="10-Q")
    paths = FinreportPaths(tmp_path / "home")
    result = ingest_manifest(manifest_path, paths=paths)
    assert result["count"] == 1
    doc_id = str(result["items"][0]["doc_id"])
    assert (FinreportDB(paths).get_document(doc_id) or {})["report_type"] == "quarterly"


def test_quality_checks_fresh_and_cached_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次解析与缓存命中返回一致且受长度限制的质量检查信息。"""
    monkeypatch.setattr(
        "finreport.parse.parser.build_quality", _fake_quality("WARNING", "MOCK-WARN-001")
    )
    source = tmp_path / "warn.htm"
    source.write_bytes(_HTML)
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    fresh = parse_document(source, db=db, paths=paths)
    cached = parse_document(source, db=db, paths=paths)
    assert cached["cached"] is True
    for result in (fresh, cached):
        assert result["quality_status"] == "WARNING"
        check = result["quality_checks"][0]
        assert check["code"] == "MOCK-WARN-001"
        assert check["status"] == "WARNING"
        assert len(check["message"]) <= 160
        assert len(check["samples"]) <= 5
        assert all(len(sample) <= 80 for sample in check["samples"])


def test_warning_ingest_shows_checks_and_returns_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """WARNING 显示原因但正常完成仍返回 0。"""
    monkeypatch.setattr(
        "finreport.parse.parser.build_quality", _fake_quality("WARNING", "MOCK-WARN-001")
    )
    source = tmp_path / "warn.htm"
    source.write_bytes(_HTML)
    home = str(tmp_path / "home")
    code, payload, err = _cli(capsys, ["--home", home, "ingest", str(source)])
    assert code == 0, err
    assert payload["quality_status"] == "WARNING"
    assert payload["quality_checks"][0]["code"] == "MOCK-WARN-001"


def test_fail_quality_is_counted_without_faking_download_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAIL 计数独立、条目仍为 ingested、CLI 返回 1。"""
    monkeypatch.setattr(
        "finreport.parse.parser.build_quality", _fake_quality("FAIL", "MOCK-FAIL-001")
    )
    manifest_path, _source = _seed_manifest(tmp_path)
    paths = FinreportPaths(tmp_path / "home")
    summary = ingest_manifest(manifest_path, paths=paths)
    assert summary["success"] is True
    assert summary["failed_count"] == 0
    assert summary["quality_failure_count"] == 1
    assert summary["quality_status"] == "FAIL"
    assert summary["quality_failed"] is True
    assert summary["items"][0]["status"] == "ingested"
    assert summary["items"][0]["quality_checks"][0]["code"] == "MOCK-FAIL-001"

    home = str(tmp_path / "home")
    code, payload, err = _cli(capsys, ["--home", home, "ingest", str(manifest_path)])
    assert code == 1
    assert payload["quality_failure_count"] == 1
    assert payload["failed_count"] == 0
    assert payload["quality_checks"][0]["code"] == "MOCK-FAIL-001"


def test_sec_user_agent_required_before_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """mock 验证 UA 传入与未配置行为，不访问 SEC 网络。"""
    monkeypatch.setattr(sec_edgar.time, "sleep", lambda _seconds: None)
    calls: list[tuple[str, str]] = []

    def fake_http_get(url: str, ua: str) -> bytes:
        calls.append((url, ua))
        return b"ok"

    monkeypatch.setattr(sec_edgar, "http_get", fake_http_get)
    url = "https://data.sec.gov/submissions/CIK0000000000.json"

    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    with pytest.raises(ValueError, match="SEC_USER_AGENT"):
        sec_edgar._sec_get(url)
    assert calls == []

    monkeypatch.setenv(
        "SEC_USER_AGENT", "MyResearch/1.0 (analyst@your-company.com)"
    )
    assert sec_edgar._sec_get(url) == b"ok"
    assert calls[-1] == (url, "MyResearch/1.0 (analyst@your-company.com)")

    monkeypatch.setenv(
        "SEC_USER_AGENT", "FinancialResearchBot/1.0 (contact@local-research.org)"
    )
    with pytest.raises(ValueError, match="占位"):
        sec_edgar._sec_get(url)
    assert len(calls) == 1


__all__: list[str] = []
