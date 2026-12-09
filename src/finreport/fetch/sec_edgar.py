from __future__ import annotations

import datetime
import glob
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from typing import Any

from .http import http_get, sha256_file
from .manifest import write_manifest

# SEC EDGAR 美股下载器：保留主文档、FilingSummary、扩展 taxonomy 与 R 文件。
_LEGACY_PLACEHOLDER_UA = "contact@local-research.org"
_SEC_UA_HINT = (
    "未配置真实的 SEC_USER_AGENT：请设置包含真实联系方式的 User-Agent，例如 "
    "SEC_USER_AGENT='MyResearch/1.0 (analyst@your-company.com)'，然后重试 fetch/run。"
    "占位邮箱（如 contact@local-research.org）不被接受。"
)
COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
ARCHIVE_BASE = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc_dir}"
_TAXONOMY_SUFFIXES = (".xsd", "_cal.xml", "_def.xml", "_lab.xml", "_pre.xml")


def _log(message: str) -> None:
    """进度信息写 stderr，保证 CLI stdout 只承载紧凑 JSON。"""
    print(message, file=sys.stderr)


def sec_user_agent() -> str:
    """读取用户声明的 SEC User-Agent；未配置真实信息时拒绝发请求。"""
    ua = os.environ.get("SEC_USER_AGENT", "").strip()
    if not ua or _LEGACY_PLACEHOLDER_UA in ua.lower():
        raise ValueError(_SEC_UA_HINT)
    return ua


def _sec_get(url: str) -> bytes:
    """带 SEC 限速的 GET；每次请求前校验声明的 User-Agent。"""
    ua = sec_user_agent()
    payload = http_get(url, ua=ua)
    time.sleep(0.15)
    return payload


def _fiscal_focus(main_bytes: bytes, report_date: str) -> tuple[str, str]:
    """从 dei 标签解析财年与期间，失败时回退报告日期。"""
    text = main_bytes.decode("utf-8", "replace")
    fiscal_year = re.search(r'dei:DocumentFiscalYearFocus"[^>]*>(\d{4})<', text)
    fiscal_period = re.search(r'dei:DocumentFiscalPeriodFocus"[^>]*>(\w+)<', text)
    return (
        fiscal_year.group(1) if fiscal_year else report_date[:4],
        fiscal_period.group(1) if fiscal_period else "FY",
    )


def _period_name(form: str, fiscal_year: str, fiscal_period: str) -> str:
    """生成 FY2024_10K / FY2024_Q1 等目录与 manifest key。"""
    if form == "20-F":
        tag = "20F"
    elif form == "10-Q":
        tag = f"Q{fiscal_period[-1]}" if fiscal_period.startswith("Q") else "10Q"
    else:
        tag = "10K"
    return f"FY{fiscal_year}_{tag}"


def _locate_cached(out_root: str, primary_document: str) -> str | None:
    """跨历史目录名查找已下载主文档，避免改名后重复下载。"""
    hits = glob.glob(os.path.join(out_root, "FY*", "raw", primary_document))
    return hits[0] if hits else None


def _is_cached_file(path: str) -> bool:
    """缓存文件必须存在且非空；中断残留的 0 字节文件视为未缓存。"""
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def _write_atomic(path: str, payload: bytes) -> None:
    """先写 .part 再原子替换，进程中断不会留下截断文件被当作缓存。"""
    temporary = f"{path}.part"
    with open(temporary, "wb") as stream:
        stream.write(payload)
    os.replace(temporary, path)


def _download_taxonomy(base: str, raw_dir: str) -> tuple[list[str], list[dict[str, Any]]]:
    """下载公司扩展 taxonomy，失败逐项记录且不掩盖主文档结果。"""
    try:
        index = json.loads(_sec_get(f"{base}/index.json"))
        entries = index["directory"]["item"]
    except Exception as exc:
        return [], [{"file": "index.json", "error": str(exc)}]

    names: list[str] = []
    errors: list[dict[str, Any]] = []
    for item in entries:
        name = str(item.get("name", ""))
        if not name.endswith(_TAXONOMY_SUFFIXES):
            continue
        local = os.path.join(raw_dir, name)
        if not _is_cached_file(local):
            try:
                payload = _sec_get(f"{base}/{name}")
            except Exception as exc:
                errors.append({"file": name, "error": str(exc)})
                continue
            _write_atomic(local, payload)
        names.append(name)
    return names, errors


class SECFiling:
    """一条 SEC filing 记录。"""

    def __init__(
        self,
        form: str,
        filing_date: str,
        report_date: str,
        accession: str,
        primary_document: str,
    ) -> None:
        """保存 SEC 申报元数据。"""
        self.form = form
        self.filing_date = filing_date
        self.report_date = report_date
        self.accession = accession
        self.primary_document = primary_document

    @property
    def acc_dir(self) -> str:
        """SEC 归档目录名（去掉 accession 中的连字符）。"""
        return self.accession.replace("-", "")

    def __repr__(self) -> str:
        """简洁调试表示。"""
        return f"<SECFiling {self.form} FY{self.report_date[:4]} {self.primary_document}>"


def ticker_to_cik(ticker: str) -> int | None:
    """从 SEC 官方 ticker 列表查找 CIK。"""
    payload = json.loads(_sec_get(COMPANY_TICKERS_URL))
    for value in payload.values():
        if str(value.get("ticker", "")).upper() == ticker.upper():
            return int(value["cik_str"])
    return None


def _parse_filings_block(block: dict[str, Any]) -> list[SECFiling]:
    """解析 submissions JSON 的一个列式数据块（recent 或历史子文件）。"""
    report_dates = block.get("reportDate") or [""] * len(block["form"])
    filings: list[SECFiling] = []
    for index, form in enumerate(block["form"]):
        if form not in ("10-K", "20-F", "10-Q"):
            continue
        filings.append(
            SECFiling(
                form=form,
                filing_date=block["filingDate"][index],
                report_date=report_dates[index] if index < len(report_dates) else "",
                accession=block["accessionNumber"][index],
                primary_document=block["primaryDocument"][index],
            )
        )
    return filings


def fetch_submissions(cik: int, include_history: bool = False) -> list[SECFiling]:
    """拉取公司年度/季度申报；recent 只含最近约 1000 条，历史子文件按需补拉。"""
    url = SUBMISSIONS_URL.format(cik=cik)
    payload = json.loads(_sec_get(url))
    filings_data = payload["filings"]
    filings = _parse_filings_block(filings_data["recent"])
    if not include_history:
        return filings
    base_dir = url.rsplit("/", 1)[0]
    for name in filings_data.get("files") or []:
        try:
            block = json.loads(_sec_get(f"{base_dir}/{name}"))
        except Exception as exc:
            _log(f"[SEC] 历史子文件 {name} 拉取失败，更早年份可能缺失: {exc}")
            continue
        filings.extend(_parse_filings_block(block))
    return filings


def filter_filings(
    filings: list[SECFiling],
    target_years: set[int] | None,
    forms: list[str],
) -> list[SECFiling]:
    """按 form 与财年筛选；target_years 为空表示不过滤年份。"""
    selected: list[SECFiling] = []
    for filing in filings:
        if filing.form not in forms:
            continue
        if target_years:
            year = int(filing.report_date[:4]) if filing.report_date else None
            if year not in target_years:
                continue
        selected.append(filing)
    return selected


def download_filing(
    filing: SECFiling,
    cik: int,
    out_root: str,
    download_r_files: bool = False,
    r_file_limit: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """下载单条 filing 的主文档、FilingSummary、taxonomy 与可选 R 文件。"""
    base = ARCHIVE_BASE.format(cik=cik, acc_dir=filing.acc_dir)
    main_url = f"{base}/{filing.primary_document}"

    cached_path = None if force else _locate_cached(out_root, filing.primary_document)
    if cached_path:
        main_path = cached_path
        with open(main_path, "rb") as stream:
            main_bytes = stream.read()
        period_name = os.path.basename(os.path.dirname(os.path.dirname(main_path)))
        status = "cached"
        _log(f"  [主文档] {filing.primary_document} (cached)")
    else:
        main_bytes = _sec_get(main_url)
        fiscal_year, fiscal_period = _fiscal_focus(main_bytes, filing.report_date)
        period_name = _period_name(filing.form, fiscal_year, fiscal_period)
        status = "downloaded"
        _log(f"  [主文档] {filing.primary_document} ({len(main_bytes) // 1024}KB)")

    raw_dir = os.path.join(out_root, period_name, "raw")
    reports_dir = os.path.join(raw_dir, "reports")
    os.makedirs(reports_dir, exist_ok=True)
    main_path = os.path.join(raw_dir, filing.primary_document)
    if not _is_cached_file(main_path):
        _write_atomic(main_path, main_bytes)

    summary_url = f"{base}/FilingSummary.xml"
    summary_path = os.path.join(raw_dir, "FilingSummary.xml")
    if not _is_cached_file(summary_path):
        summary_bytes = _sec_get(summary_url)
        _write_atomic(summary_path, summary_bytes)
        _log("  [FilingSummary] downloaded")
    else:
        with open(summary_path, "rb") as stream:
            summary_bytes = stream.read()
        _log("  [FilingSummary] (cached)")

    taxonomy_files, taxonomy_errors = _download_taxonomy(base, raw_dir)
    _log(f"  [Taxonomy] {len(taxonomy_files)} 个文件")

    summary_tree = ET.fromstring(summary_bytes)
    reports: list[tuple[str, str]] = []
    for report in summary_tree.iter("Report"):
        short_name = (report.findtext("ShortName") or "").strip()
        html_file = (report.findtext("HtmlFileName") or "").strip()
        if short_name and html_file and short_name != "All Reports":
            reports.append((html_file, short_name))

    r_records: list[dict[str, Any]] = []
    r_errors: list[dict[str, Any]] = []
    if download_r_files:
        selected = reports[:r_file_limit] if r_file_limit else reports
        for index, (html_file, short_name) in enumerate(selected, 1):
            local = os.path.join(reports_dir, html_file)
            if not _is_cached_file(local):
                try:
                    payload = _sec_get(f"{base}/{html_file}")
                except Exception as exc:
                    _log(f"  [R] {html_file} 下载失败: {exc}")
                    r_errors.append({"r_file": html_file, "error": str(exc)})
                    continue
                _write_atomic(local, payload)
                if index % 10 == 0 or index == len(selected):
                    _log(f"  [R文件] {index}/{len(selected)} downloaded")
            r_records.append({"r_file": html_file, "short_name": short_name})

    has_errors = bool(r_errors or taxonomy_errors)
    if has_errors:
        status = "downloaded_with_errors"
    elif status != "cached":
        status = "downloaded"

    digest = sha256_file(main_path)
    return {
        "form": filing.form,
        "fiscal_period": period_name,
        "period": period_name,
        "file": filing.primary_document,
        "status": status,
        "filing_date": filing.filing_date,
        "report_date": filing.report_date,
        "accession": filing.accession,
        "primary_document": filing.primary_document,
        "sha256": digest,
        "primary_sha256": digest,
        "taxonomy_files": taxonomy_files,
        "taxonomy_errors": taxonomy_errors,
        "total_r_files": len(reports),
        "downloaded_r_files": len(r_records),
        "r_files": r_records,
        "r_errors": r_errors,
        "source_url": main_url,
    }


def download_company(
    ticker: str,
    target_years: set[int] | None,
    types: list[str],
    out_root: str,
    download_r_files: bool = False,
    r_file_limit: int | None = None,
    force: bool = False,
    latest_only: bool = False,
) -> list[dict[str, Any]]:
    """下载一家美股公司并写 download_manifest.json。"""
    forms_set: set[str] = set()
    unsupported: list[str] = []
    for report_type in types:
        normalized = report_type.lower()
        if normalized == "annual":
            forms_set.update(["10-K", "20-F"])
        elif normalized in ("q1", "q2", "q3", "quarterly"):
            forms_set.add("10-Q")
        else:
            unsupported.append(report_type)
    if unsupported:
        _log(f"[SEC] 美股仅支持 annual/quarterly/q1-q3，忽略: {unsupported}")
    if not forms_set:
        forms_set = {"10-K", "20-F"}
    forms = sorted(forms_set)

    if latest_only:
        target_years = None
    cik = ticker_to_cik(ticker)
    if not cik:
        raise ValueError(f"未找到 ticker {ticker} 对应的 CIK")
    _log(f"[SEC] {ticker} CIK={cik}")

    # recent 只覆盖最近约 1000 条申报；显式指定年份时补拉历史子文件，避免更早年份静默缺失。
    filings = fetch_submissions(cik, include_history=bool(target_years))
    selected = filter_filings(filings, target_years, forms)
    if latest_only and selected:
        by_form: dict[str, SECFiling] = {}
        for filing in selected:
            if filing.form not in by_form or filing.filing_date > by_form[filing.form].filing_date:
                by_form[filing.form] = filing
        selected = list(by_form.values())
    _log(f"[SEC] 共 {len(selected)} 条 filings 匹配")

    results: list[dict[str, Any]] = []
    for filing in selected:
        _log(f"  [GET] {filing.form} {filing.report_date} {filing.primary_document}")
        try:
            record = download_filing(filing, cik, out_root, download_r_files, r_file_limit, force)
        except Exception as exc:
            fallback_tag = {"20-F": "20F", "10-Q": "10Q"}.get(filing.form, "10K")
            fallback = f"FY{filing.report_date[:4]}_{fallback_tag}"
            base = ARCHIVE_BASE.format(cik=cik, acc_dir=filing.acc_dir)
            record = {
                "form": filing.form,
                "fiscal_period": fallback,
                "period": fallback,
                "file": filing.primary_document,
                "status": "failed",
                "sha256": None,
                "source_url": f"{base}/{filing.primary_document}",
                "error": str(exc),
            }
        results.append(record)

    for item in results:
        if item.get("file"):
            period = str(item.get("fiscal_period") or item.get("period") or "unknown")
            item["path"] = os.path.join(period, "raw", str(item["file"]))
    items: dict[str, dict[str, Any]] = {}
    for item in results:
        key = str(item.get("period") or item.get("fiscal_period") or "unknown")
        previous = items.get(key)
        # 同 key 冲突时失败记录不得挤掉成功记录，否则已下载文件永远不会被 ingest。
        if (
            previous is not None
            and item.get("status") == "failed"
            and previous.get("status") != "failed"
        ):
            continue
        items[key] = item
    manifest = {
        "ticker": ticker,
        "cik": cik,
        "updated_at": datetime.datetime.now(tz=datetime.UTC).isoformat(timespec="seconds"),
        "items": items,
    }
    manifest_path = os.path.join(out_root, "download_manifest.json")
    write_manifest(manifest_path, manifest)
    _log(f"[SEC] Manifest: {manifest_path}")
    return results


__all__ = [
    "ARCHIVE_BASE",
    "COMPANY_TICKERS_URL",
    "SECFiling",
    "SUBMISSIONS_URL",
    "download_company",
    "download_filing",
    "fetch_submissions",
    "filter_filings",
    "sec_user_agent",
    "ticker_to_cik",
]
