from __future__ import annotations

import datetime
import os
import re
import sys
import time
from typing import Any

import requests

from .http import sha256_file
from .manifest import items_from_results, merge_previous_items, write_manifest

# 巨潮资讯 A 股下载器：搜索公告、按年选最新、下载 PDF 并校验页数。
CNINFO_BASE = "https://www.cninfo.com.cn"
CNINFO_SEARCH = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CHROME_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
CN_EXCLUDE_RE = re.compile(
    r"摘要|英文|English|更正公告|补充公告|取消|已取消|关于|提示性|说明|独立董事|"
    r"审计报告|财务报告|监事会|董事会|决议|问询|回复|鉴证|核查|内控|社会责任|ESG|可持续发展|估值"
)
CAT_MAP = {
    "annual": "category_ndbg_szsh",
    "h1": "category_bndbg_szsh",
    "q1": "category_yjdbg_szsh",
    "q3": "category_sjdbg_szsh",
}
# announcementTime 是北京时间语义的 epoch 毫秒；按 UTC+8 取日期，避免本机时区偏移导致跨年错日。
_CN_TZ = datetime.timezone(datetime.timedelta(hours=8))


def _resolve_types(types: list[str]) -> list[str]:
    """把请求类型映射到巨潮 category；quarterly 展开为 q1+q3，未知类型显式告警。"""
    resolved: list[str] = []
    for report_type in types:
        if report_type == "quarterly":
            resolved.extend(["q1", "q3"])
        elif report_type in CAT_MAP:
            resolved.append(report_type)
        else:
            _log(f"[CNINFO] A 股不支持报告类型 {report_type}，忽略")
    seen: set[str] = set()
    return [item for item in resolved if not (item in seen or seen.add(item))]


def _log(message: str) -> None:
    """进度写 stderr，避免污染 CLI JSON stdout。"""
    print(message, file=sys.stderr)


def cninfo_search_org_id(session: requests.Session, code6: str) -> str:
    """查询公司 orgId；失败时按交易所规则推导。"""
    try:
        response = session.post(
            "http://www.cninfo.com.cn/new/information/topSearch/query",
            data={"keyWord": code6, "maxNum": "10"},
            headers={"User-Agent": CHROME_UA, "Referer": "https://www.cninfo.com.cn/"},
            timeout=20,
        )
        response.raise_for_status()
        for item in response.json() or []:
            if str(item.get("code", "")) == code6 and item.get("orgId"):
                return str(item["orgId"])
    except Exception:
        pass
    prefix = "gssh0" if code6.startswith("6") else "gssz0"
    return f"{prefix}{code6}"


def cninfo_match(title: str, target_years: set[int] | None) -> int | None:
    """从标题解析财年，并排除摘要/修订等非正文公告。"""
    clean = re.sub(r"<[^>]+>", "", title or "").strip()
    if CN_EXCLUDE_RE.search(clean):
        return None
    match = re.search(r"(20\d{2})", clean)
    if not match:
        return None
    year = int(match.group(1))
    if target_years and year not in target_years:
        return None
    return year


def download_company(
    ticker: str,
    target_years: set[int] | None,
    types: list[str],
    out_root: str,
    interval_s: float = 3.0,
    search_interval_s: float = 2.0,
    force: bool = False,
    latest_only: bool = False,
) -> list[dict[str, Any]]:
    """下载一家 A 股公司并写 download_manifest.json。"""
    code6 = ticker.split(".")[0].zfill(6)
    if "." in ticker:
        suffix = ticker.split(".")[-1].upper()
    else:
        suffix = "SH" if code6.startswith("6") else "SZ"
    column = "sse" if suffix == "SH" else "szse"

    session = requests.Session()
    org_id = cninfo_search_org_id(session, code6)
    _log(f"[CNINFO] {ticker} ({code6}.{suffix}) orgId={org_id}")

    current_year = datetime.date.today().year
    if target_years:
        min_year, max_year = min(target_years), max(target_years)
    else:
        min_year, max_year = current_year - 5, current_year
    date_range = f"{min_year}-01-01~{min(max_year + 1, current_year + 1)}-12-31"

    results: list[dict[str, Any]] = []
    downloaded_any = False

    resolved_types = _resolve_types(types)
    if not resolved_types:
        results.append(
            {
                "fiscal_period": "",
                "file": "",
                "status": "failed",
                "type": "unsupported",
                "error": f"A 股仅支持 annual/h1/q1/q3/quarterly，收到: {types}",
            }
        )

    for report_type in resolved_types:
        category = CAT_MAP[report_type]

        best_by_year: dict[int, dict[str, Any]] = {}
        for page in range(1, 5):
            payload = {
                "pageNum": str(page),
                "pageSize": "30",
                "column": column,
                "tabName": "fulltext",
                "plate": "",
                "stock": f"{code6},{org_id}",
                "searchkey": "",
                "secid": "",
                "category": category,
                "trade": "",
                "seDate": date_range,
                "sortName": "",
                "sortType": "",
                "isHLtitle": "true",
            }
            # 列表请求失败只终止该类型并记账，不能让已下载文件的 manifest 台账整体丢失。
            try:
                response = session.post(
                    CNINFO_SEARCH,
                    data=payload,
                    headers={"User-Agent": CHROME_UA, "Referer": "https://www.cninfo.com.cn/"},
                    timeout=30,
                )
                response.raise_for_status()
                data = response.json() or {}
            except Exception as exc:
                _log(f"  [搜索失败] {report_type} 第 {page} 页: {exc}")
                results.append(
                    {
                        "fiscal_period": f"SEARCH_{report_type}",
                        "file": "",
                        "status": "failed",
                        "type": report_type,
                        "error": f"公告列表获取失败: {exc}",
                    }
                )
                break
            for announcement in data.get("announcements") or []:
                title = re.sub(r"<[^>]+>", "", announcement.get("announcementTitle") or "")
                year = cninfo_match(title, target_years)
                if year is None:
                    continue
                url_path = announcement.get("adjunctUrl") or ""
                if not url_path.lower().endswith(".pdf"):
                    continue
                timestamp = int(announcement.get("announcementTime") or 0)
                is_revision = 1 if ("更新" in title or "修订" in title) else 0
                previous = best_by_year.get(year)
                if not previous or (is_revision, timestamp) > (
                    previous.get("_is_rev", 0),
                    previous.get("_ts", 0),
                ):
                    best_by_year[year] = {
                        "year": year,
                        "title": title,
                        "url": f"https://static.cninfo.com.cn/{url_path.lstrip('/')}",
                        "filing_date": (
                            datetime.datetime.fromtimestamp(
                                timestamp / 1000, tz=_CN_TZ
                            ).strftime("%Y-%m-%d")
                            if timestamp
                            else ""
                        ),
                        "_is_rev": is_revision,
                        "_ts": timestamp,
                    }
            if not data.get("hasMore"):
                break
            time.sleep(search_interval_s)

        if latest_only and best_by_year:
            latest_year = max(best_by_year)
            best_by_year = {latest_year: best_by_year[latest_year]}

        for year in sorted(best_by_year):
            info = best_by_year[year]
            filename = f"{code6}_{year}_{report_type}.pdf"
            out_path = os.path.join(out_root, "raw", filename)
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            fiscal_period = (
                f"FY{year}" if report_type == "annual" else f"FY{year}{report_type.upper()}"
            )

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
                _log(f"  [WAIT] 限频 {interval_s:.0f}s...")
                time.sleep(interval_s)
            _log(f"  [GET] {filename} <- {str(info['url'])[:80]}...")
            try:
                response = session.get(
                    info["url"],
                    headers={"User-Agent": CHROME_UA, "Referer": "https://www.cninfo.com.cn/"},
                    timeout=120,
                )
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
                minimum_pages = 20 if report_type == "annual" else 5
                if page_count < minimum_pages:
                    raise ValueError(f"PDF 页数不足: {page_count} < {minimum_pages}")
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
        "org_id": org_id,
        "updated_at": datetime.datetime.now(tz=datetime.UTC).isoformat(timespec="seconds"),
        "items": items,
    }
    manifest_path = os.path.join(out_root, "download_manifest.json")
    write_manifest(manifest_path, manifest)
    _log(f"[CNINFO] Manifest: {manifest_path}")
    return results


__all__ = [
    "CAT_MAP",
    "CN_EXCLUDE_RE",
    "CNINFO_BASE",
    "CNINFO_SEARCH",
    "cninfo_match",
    "cninfo_search_org_id",
    "download_company",
]
