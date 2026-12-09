from __future__ import annotations

import datetime
import json
import os
import re
import sys
import time
from typing import Any

import requests
from bs4 import BeautifulSoup

from .http import sha256_file
from .manifest import items_from_results, merge_previous_items, write_manifest

# 港股披露易下载器：stockId 映射 → 会话握手 → 游标分页 → PDF 校验。
BASE = "https://www1.hkexnews.hk"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Referer": f"{BASE}/search/titlesearch.xhtml?lang=zh",
}
HK_EXCLUDE_RE = re.compile(r"環境|ESG|可持續|環境、社會|通函|通知信函|代表委任|選擇語言|摘要|覆核")


def _log(message: str) -> None:
    """进度写 stderr，避免污染 CLI JSON stdout。"""
    print(message, file=sys.stderr)


def get_stock_id(session: requests.Session, stock_code: str) -> str:
    """把 5 位港股代码转换为披露易内部 stockId。"""
    code = stock_code.zfill(5)
    response = session.get(
        f"{BASE}/ncms/script/eds/activestock_sehk_c.json", headers=HEADERS, timeout=20
    )
    response.raise_for_status()
    for item in response.json():
        if item.get("c") == code:
            return str(item["i"])

    delisted = session.get(
        f"{BASE}/ncms/script/eds/delisted_sehk_c.json", headers=HEADERS, timeout=20
    )
    if delisted.ok:
        for item in delisted.json():
            if item.get("c") == code:
                return str(item["i"])
    raise ValueError(f"未找到股票代码 {code} 的 stockId (含退市列表)")


def fetch_filings(
    session: requests.Session,
    stock_id: str,
    from_date: str,
    to_date: str,
    t1code: str = "40000",
    t2code: str = "-2",
    row_range: int = 100,
) -> list[dict[str, Any]]:
    """建立披露易查询上下文后按游标分页抓取公告。"""
    url = f"{BASE}/search/titlesearch.xhtml?lang=zh"
    handshake = session.get(url, headers=HEADERS, timeout=20)
    handshake.raise_for_status()
    soup = BeautifulSoup(handshake.text, "html.parser")
    view_state_input = soup.find("input", {"name": "javax.faces.ViewState"})
    if not view_state_input:
        raise RuntimeError("未提取到 javax.faces.ViewState (页面结构可能已变)")
    view_state = str(view_state_input["value"])
    session_id = str(session.cookies.get("JSESSIONID", "?"))[:12]
    _log(f"[handshake] JSESSIONID={session_id}... ViewState={view_state[:25]}...")

    form = {
        "javax.faces.ViewState": view_state,
        "lang": "ZH",
        "category": "0",
        "market": "SEHK",
        "searchType": "1",
        "t1code": t1code,
        "t2Gcode": "-2",
        "t2code": t2code,
        "stockId": stock_id,
        "from": from_date,
        "to": to_date,
    }
    context = session.post(url, data=form, headers=HEADERS, timeout=30)
    context.raise_for_status()
    _log(f"[session] POST {context.status_code} len={len(context.text)}")
    time.sleep(1.5)

    results: list[dict[str, Any]] = []
    offset = 0
    while True:
        params = {
            "sortDir": "0",
            "sortByOptions": "DateTime",
            "category": "0",
            "market": "SEHK",
            "stockId": stock_id,
            "documentType": "-1",
            "fromDate": from_date,
            "toDate": to_date,
            "t1code": t1code,
            "t2Gcode": "-2",
            "t2code": t2code,
            "rowRange": str(offset + row_range),
            "lang": "ZH",
        }
        response = session.get(
            f"{BASE}/search/titleSearchServlet.do",
            params=params,
            headers=HEADERS,
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        records = json.loads(payload.get("result") or "[]")
        results.extend(records)
        _log(
            f"[paging] rowRange={offset + row_range} +{len(records)} "
            f"(total {len(results)}/{payload.get('recordCnt', '?')})"
        )
        if not payload.get("hasNextRow") or not records:
            break
        offset += row_range
        time.sleep(0.5)
    return results


def download_company(
    ticker: str,
    target_years: set[int] | None,
    types: list[str],
    out_root: str,
    interval_s: float = 3.0,
    force: bool = False,
    latest_only: bool = False,
) -> list[dict[str, Any]]:
    """下载一家港股公司并写 download_manifest.json。"""
    code5 = ticker.zfill(5)
    session = requests.Session()

    current_year = datetime.date.today().year
    if target_years:
        min_year, max_year = min(target_years), max(target_years)
    else:
        min_year, max_year = current_year - 5, current_year
    from_date = f"{min_year}0101"
    to_date = f"{min(max_year + 1, current_year + 1)}1231"

    # stockId / 握手 / 分页任一环节失败都不应让整轮崩溃：记账后继续写 manifest。
    stock_id = ""
    listing_error: str | None = None
    rows: list[dict[str, Any]] = []
    try:
        stock_id = get_stock_id(session, code5)
        _log(f"[HKEX] {ticker} stockId={stock_id}")
        rows = fetch_filings(
            session,
            stock_id,
            from_date,
            to_date,
            t1code="40000",
            t2code="-2",
            row_range=200,
        )
    except Exception as exc:
        listing_error = str(exc)
        _log(f"[HKEX] 公告列表获取失败: {exc}")
    _log(f"[HKEX] 共 {len(rows)} 条公告")

    results: list[dict[str, Any]] = []
    if listing_error is not None:
        results.append(
            {
                "fiscal_period": "",
                "file": "",
                "status": "failed",
                "type": "listing",
                "error": f"公告列表获取失败: {listing_error}",
            }
        )
    supported = [report_type for report_type in types if report_type in ("annual", "h1")]
    unsupported = [report_type for report_type in types if report_type not in ("annual", "h1")]
    if unsupported:
        _log(f"[HKEX] 港股仅支持 annual/h1，忽略: {unsupported}")
    if types and not supported and listing_error is None:
        results.append(
            {
                "fiscal_period": "",
                "file": "",
                "status": "failed",
                "type": "unsupported",
                "error": f"港股仅支持 annual/h1，收到: {types}",
            }
        )

    best: dict[tuple[str, int], dict[str, Any]] = {}
    for row in rows:
        title = str(row.get("TITLE") or row.get("title") or "").strip()
        link = str(row.get("FILE_LINK") or row.get("file_link") or "").strip()
        filing_time = str(row.get("DATE_TIME") or row.get("date_time") or "").strip()
        if not link.lower().endswith(".pdf") or HK_EXCLUDE_RE.search(title):
            continue
        year_match = re.search(r"(20\d{2})", title)
        if not year_match:
            continue
        year = int(year_match.group(1))
        if target_years and year not in target_years:
            continue

        report_type: str | None = None
        annual_tokens = ("年報", "年度報告", "年报", "年度报告", "Annual Report")
        interim_tokens = ("中期報告", "半年報告", "中期报告", "半年度报告", "Interim Report")
        if (
            "annual" in types
            and any(token in title for token in annual_tokens)
            and not any(token in title for token in ("中期", "半年", "Interim"))
        ):
            report_type = "annual"
        elif "h1" in types and any(token in title for token in interim_tokens):
            report_type = "h1"
        if not report_type:
            continue

        url = link if link.startswith("http") else f"{BASE}{link}"
        key = (report_type, year)
        if key not in best:
            best[key] = {
                "year": year,
                "type": report_type,
                "title": title,
                "url": url,
                "filing_date": filing_time,
            }

    if latest_only and best:
        by_type: dict[str, tuple[int, dict[str, Any]]] = {}
        for info in best.values():
            report_type = str(info["type"])
            if report_type not in by_type or int(info["year"]) > by_type[report_type][0]:
                by_type[report_type] = (int(info["year"]), info)
        best = {(info["type"], info["year"]): info for _, info in by_type.values()}

    downloaded_any = False
    for report_type, year in sorted(best.keys(), key=lambda item: (item[1], item[0])):
        info = best[(report_type, year)]
        filename = f"{code5}_{year}_{report_type}.pdf"
        out_path = os.path.join(out_root, "raw", filename)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        fiscal_period = f"FY{year}" if report_type == "annual" else f"FY{year}H1"

        if os.path.exists(out_path) and not force:
            results.append(
                {
                    "fiscal_period": fiscal_period,
                    "file": filename,
                    "status": "cached",
                    "sha256": sha256_file(out_path),
                    "source_url": info["url"],
                    "title": info["title"],
                }
            )
            _log(f"  [CACHED] {filename}")
            continue

        if downloaded_any and interval_s > 0:
            time.sleep(interval_s)
        _log(f"  [GET] {filename} <- {str(info['url'])[:80]}...")
        try:
            response = session.get(info["url"], headers=HEADERS, timeout=120)
            response.raise_for_status()
        except Exception as exc:
            results.append(
                {
                    "fiscal_period": fiscal_period,
                    "file": filename,
                    "status": "failed",
                    "sha256": None,
                    "source_url": info["url"],
                    "error": str(exc),
                }
            )
            continue

        temporary = f"{out_path}.part"
        with open(temporary, "wb") as stream:
            stream.write(response.content)

        try:
            import fitz

            document = fitz.open(temporary)
            page_count = document.page_count
            document.close()
            if page_count < 3:
                raise ValueError(f"PDF 页数不足: {page_count}")
        except Exception as exc:
            results.append(
                {
                    "fiscal_period": fiscal_period,
                    "file": filename,
                    "status": "invalid_pdf",
                    "sha256": sha256_file(temporary),
                    "source_url": info["url"],
                    "error": str(exc),
                }
            )
            os.remove(temporary)
            continue

        os.replace(temporary, out_path)
        downloaded_any = True
        digest = sha256_file(out_path)
        results.append(
            {
                "fiscal_period": fiscal_period,
                "type": report_type,
                "file": filename,
                "status": "downloaded",
                "pages": page_count,
                "bytes": os.path.getsize(out_path),
                "sha256": digest,
                "source_url": info["url"],
                "filing_date": info["filing_date"],
                "title": info["title"],
            }
        )
        _log(f"  [OK] {filename} ({page_count}p, sha256={digest[:12]})")

    for item in results:
        if item.get("file"):
            item["path"] = os.path.join("raw", str(item["file"]))
    items = items_from_results(results)
    if any(not item.get("file") for item in results):
        # 本轮有列表级失败：保留旧台账条目，已下载文件的记录不能被清空。
        manifest_path = os.path.join(out_root, "download_manifest.json")
        items = merge_previous_items(manifest_path, items)
    manifest = {
        "ticker": ticker,
        "stock_id": stock_id,
        "updated_at": datetime.datetime.now(tz=datetime.UTC).isoformat(timespec="seconds"),
        "items": items,
    }
    manifest_path = os.path.join(out_root, "download_manifest.json")
    write_manifest(manifest_path, manifest)
    _log(f"[HKEX] Manifest: {manifest_path}")
    return results


__all__ = [
    "BASE",
    "HEADERS",
    "HK_EXCLUDE_RE",
    "download_company",
    "fetch_filings",
    "get_stock_id",
]
