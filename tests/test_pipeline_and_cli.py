from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from finreport.cli import main
from finreport.db import FinreportDB
from finreport.paths import FinreportPaths
from finreport.pipeline import ingest_manifest

# Task 5 门禁：manifest 入库、ticker+period 全套 read 命令、brief stdout 预算。

_HTML = """<!doctype html><html><body><h1>Income Statement</h1>
<table><tr><th>Item</th><th>2025</th></tr><tr><td>Revenue</td><td>100</td></tr></table>
</body></html>"""


def _seed_manifest(tmp_path: Path) -> Path:
    """构造离线 manifest 与原始 HTML。"""
    raw_dir = tmp_path / "downloads" / "US" / "MSFT" / "raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / "msft.htm").write_text(_HTML, encoding="utf-8")
    manifest = {
        "ticker": "MSFT",
        "market": "US",
        "items": {
            "FY2025_10K": {
                "fiscal_period": "FY2025",
                "file": "msft.htm",
                "path": "raw/msft.htm",
                "source_url": "http://localhost/offline",
            }
        },
    }
    path = raw_dir.parent / "download_manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def _cli(capsys: pytest.CaptureFixture[str], argv: list[str]) -> dict[str, Any]:
    """执行 CLI 并读取紧凑 JSON。"""
    code = main(argv)
    captured = capsys.readouterr()
    assert code == 0, captured.err
    return {"payload": json.loads(captured.out), "stdout_bytes": len(captured.out.encode())}


def test_ingest_manifest_and_resolve(tmp_path: Path) -> None:
    """manifest 入库后 ticker+period 可解析。"""
    manifest_path = _seed_manifest(tmp_path)
    paths = FinreportPaths(tmp_path / "home")
    result = ingest_manifest(manifest_path, paths=paths)
    assert result["count"] == 1
    assert result["items"][0]["doc_id"].startswith("doc_")
    db = FinreportDB(paths)
    assert db.resolve_doc_id("MSFT", period="FY2025").startswith("doc_")


def test_full_read_cli_by_ticker_and_period(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """全套 read 子命令均可按 ticker+period 调用。"""
    manifest_path = _seed_manifest(tmp_path)
    home = str(tmp_path / "home")
    assert _cli(capsys, ["--home", home, "ingest", str(manifest_path)])["payload"]["count"] == 1

    base = ["--home", home, "read"]
    commands = [
        base + ["filings", "--ticker", "MSFT"],
        base + ["index", "MSFT", "--period", "FY2025"],
        base + ["brief", "MSFT", "--period", "FY2025"],
        base + ["map", "MSFT", "--period", "FY2025", "--only-notes"],
        base + ["search", "MSFT", "Revenue", "--period", "FY2025"],
        base + ["note", "MSFT", "1", "--period", "FY2025"],
        base + ["pages", "MSFT", "1", "--period", "FY2025"],
        base + ["trace", "MSFT", "f1", "--period", "FY2025"],
        base + ["compare", "--ticker", "MSFT", "--years", "2025"],
    ]
    for argv in commands:
        if "trace" in argv:
            db = FinreportDB(FinreportPaths(home))
            doc_id = db.resolve_doc_id("MSFT", period="FY2025")
            db.replace_refs(doc_id, [{"short_id": "f1", "concept": "Revenue", "value_raw": "100"}])
        result = _cli(capsys, argv)
        assert result["payload"] is not None


def test_semantic_cli_commands_offline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """离线 Mock 覆盖 classify、section --category、map --importance high。"""
    manifest_path = _seed_manifest(tmp_path)
    home = str(tmp_path / "home")
    _cli(capsys, ["--home", home, "ingest", str(manifest_path)])
    db = FinreportDB(FinreportPaths(home))
    doc_id = db.resolve_doc_id("MSFT", period="FY2025")
    db.replace_notes(
        doc_id,
        [
            {
                "note_id": "S01",
                "title": "收入概览",
                "level": 1,
                "kind": "section",
                "page_start": 1,
                "page_end": 1,
                "unit_start": 0,
                "unit_end": 0,
                "est_tokens": 20,
                "source": "llm_semantic",
                "category": "revenue_segment",
                "importance": "high",
                "summary": "收入",
            },
            {
                "note_id": "S02",
                "title": "管治套话",
                "level": 1,
                "kind": "section",
                "page_start": None,
                "page_end": None,
                "unit_start": 0,
                "unit_end": 0,
                "est_tokens": 5,
                "source": "llm_semantic",
                "category": "boilerplate_governance_esg",
                "importance": "boilerplate",
                "summary": "套话",
            },
        ],
    )
    monkeypatch.setattr(
        "finreport.cli.classify_document_sections",
        lambda *_args, **_kwargs: {
            "doc_id": doc_id,
            "count": 2,
            "categories": ["revenue_segment"],
            "boilerplate_pages": 0,
            "warnings": [],
        },
    )
    classified = _cli(capsys, ["--home", home, "read", "classify", "MSFT", "--period", "FY2025"])
    assert classified["payload"]["count"] == 2
    mapped = _cli(
        capsys,
        ["--home", home, "read", "map", "MSFT", "--period", "FY2025", "--importance", "high"],
    )
    assert [note["note_id"] for note in mapped["payload"]["notes"]] == ["S01"]
    section = _cli(
        capsys,
        [
            "--home",
            home,
            "read",
            "section",
            "MSFT",
            "--period",
            "FY2025",
            "--category",
            "revenue_segment",
        ],
    )
    assert "Revenue" in section["payload"]["content"]


def test_brief_stdout_is_bounded(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """默认 brief stdout ≤4096 字节。"""
    manifest_path = _seed_manifest(tmp_path)
    home = str(tmp_path / "home")
    _cli(capsys, ["--home", home, "ingest", str(manifest_path)])
    result = _cli(capsys, ["--home", home, "read", "brief", "MSFT", "--period", "FY2025"])
    assert result["stdout_bytes"] <= 4096


__all__: list[str] = []
