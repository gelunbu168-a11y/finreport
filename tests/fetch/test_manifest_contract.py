from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from finreport.fetch import sec_edgar

# Step 2 门禁：manifest 必需字段、限速、缓存规避与 taxonomy 下载契约。

REQUIRED: tuple[str, ...] = ("fiscal_period", "file", "status", "sha256", "source_url")


class ManifestContractTests(unittest.TestCase):
    """SEC 下载清单的离线契约测试。"""

    def setUp(self) -> None:
        """离线契约测试声明测试 UA，避免触碰真实 SEC 配置。"""
        patcher = patch.dict(
            os.environ, {"SEC_USER_AGENT": "UnitTestResearch/1.0 (ci@finreport-tests.invalid)"}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def filing(self) -> sec_edgar.SECFiling:
        """构造一条标准 10-K 记录。"""
        return sec_edgar.SECFiling(
            form="10-K",
            filing_date="2025-01-01",
            report_date="2024-12-31",
            accession="0000000000-25-000001",
            primary_document="msft.htm",
        )

    def fake_get(self, url: str, ua: str | None = None) -> bytes:
        """模拟主文档、FilingSummary 与 R2 响应。"""
        if url.endswith("FilingSummary.xml"):
            return (
                b"<FilingSummary><Report><ShortName>Income Statement</ShortName>"
                b"<HtmlFileName>R2.htm</HtmlFileName></Report></FilingSummary>"
            )
        if url.endswith("R2.htm"):
            return b"<html>R2</html>"
        return (
            b'<html><meta name="dei:DocumentFiscalYearFocus" content="2024">'
            b'<meta name="dei:DocumentFiscalPeriodFocus" content="FY"></html>'
        )

    def test_download_filing_has_required_fields(self) -> None:
        """下载记录包含 manifest 必需字段。"""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(sec_edgar, "http_get", side_effect=self.fake_get):
                record = sec_edgar.download_filing(self.filing(), 789019, tmp)
            for key in REQUIRED:
                self.assertIn(key, record)

    def test_every_sec_request_is_rate_limited(self) -> None:
        """每次 SEC 请求后均执行限速。"""
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(sec_edgar, "http_get", side_effect=self.fake_get),
                patch.object(sec_edgar.time, "sleep") as sleep,
            ):
                sec_edgar.download_filing(self.filing(), 789019, tmp)
            self.assertGreaterEqual(sleep.call_count, 3)
            for call in sleep.call_args_list:
                self.assertGreaterEqual(call.args[0], 0.15)

    def test_cached_record_has_required_fields(self) -> None:
        """命中缓存时仍输出完整必需字段。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "FY2024_10K" / "raw"
            raw.mkdir(parents=True)
            (raw / "msft.htm").write_text("cached", encoding="utf-8")
            with (
                patch.object(sec_edgar, "ticker_to_cik", return_value=789019),
                patch.object(sec_edgar, "fetch_submissions", return_value=[self.filing()]),
            ):
                records = sec_edgar.download_company("MSFT", {2024}, ["annual"], str(root))
            self.assertEqual(len(records), 1)
            for key in REQUIRED:
                self.assertIn(key, records[0])

    def test_same_year_10k_and_10q_do_not_collide(self) -> None:
        """同年 10-K 与 10-Q 使用不同目录和 manifest key。"""
        annual = self.filing()
        quarter = sec_edgar.SECFiling(
            form="10-Q",
            filing_date="2024-05-01",
            report_date="2024-03-31",
            accession="0000000000-24-000002",
            primary_document="msft-10q.htm",
        )

        def fake_get(url: str, ua: str | None = None) -> bytes:
            if url.endswith("FilingSummary.xml"):
                return b"<FilingSummary></FilingSummary>"
            if url.endswith("index.json"):
                return b'{"directory": {"item": []}}'
            if "10q" in url:
                return (
                    b'<ix:nonNumeric name="dei:DocumentFiscalYearFocus">2024</ix:nonNumeric>'
                    b'<ix:nonNumeric name="dei:DocumentFiscalPeriodFocus">Q1</ix:nonNumeric>'
                )
            return (
                b'<ix:nonNumeric name="dei:DocumentFiscalYearFocus">2024</ix:nonNumeric>'
                b'<ix:nonNumeric name="dei:DocumentFiscalPeriodFocus">FY</ix:nonNumeric>'
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                patch.object(sec_edgar, "http_get", side_effect=fake_get),
                patch.object(sec_edgar.time, "sleep"),
                patch.object(sec_edgar, "ticker_to_cik", return_value=789019),
                patch.object(sec_edgar, "fetch_submissions", return_value=[annual, quarter]),
            ):
                records = sec_edgar.download_company(
                    "MSFT", {2024}, ["annual", "quarterly"], str(root)
                )

            periods = {str(item["period"]) for item in records}
            self.assertEqual(periods, {"FY2024_10K", "FY2024_Q1"})
            self.assertTrue((root / "FY2024_10K" / "raw" / "msft.htm").exists())
            self.assertTrue((root / "FY2024_Q1" / "raw" / "msft-10q.htm").exists())
            manifest = json.loads((root / "download_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(set(manifest["items"]), {"FY2024_10K", "FY2024_Q1"})

    def test_taxonomy_files_downloaded_next_to_document(self) -> None:
        """扩展 taxonomy 与主文档同目录，且不下载生成的 _htm.xml。"""
        index: dict[str, Any] = {
            "directory": {
                "item": [
                    {"name": "msft.htm"},
                    {"name": "msft.xsd"},
                    {"name": "msft_cal.xml"},
                    {"name": "msft_def.xml"},
                    {"name": "msft_lab.xml"},
                    {"name": "msft_pre.xml"},
                    {"name": "msft_htm.xml"},
                    {"name": "R1.htm"},
                ]
            }
        }

        def fake_get(url: str, ua: str | None = None) -> bytes:
            if url.endswith("FilingSummary.xml"):
                return b"<FilingSummary></FilingSummary>"
            if url.endswith("index.json"):
                return json.dumps(index).encode("utf-8")
            if url.endswith(".htm"):
                return (
                    b'<ix:nonNumeric name="dei:DocumentFiscalYearFocus">2024</ix:nonNumeric>'
                    b'<ix:nonNumeric name="dei:DocumentFiscalPeriodFocus">FY</ix:nonNumeric>'
                )
            return b"<xml/>"

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(sec_edgar, "http_get", side_effect=fake_get),
                patch.object(sec_edgar.time, "sleep"),
            ):
                record = sec_edgar.download_filing(self.filing(), 789019, tmp)

            raw = Path(tmp) / "FY2024_10K" / "raw"
            self.assertEqual(
                set(record["taxonomy_files"]),
                {"msft.xsd", "msft_cal.xml", "msft_def.xml", "msft_lab.xml", "msft_pre.xml"},
            )
            self.assertEqual(record["taxonomy_errors"], [])
            for name in record["taxonomy_files"]:
                self.assertTrue((raw / name).exists(), name)
            self.assertFalse((raw / "msft_htm.xml").exists())


__all__: list[str] = []
