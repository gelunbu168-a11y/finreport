from __future__ import annotations

from pathlib import Path
from typing import Any

from ..paths import FinreportPaths
from .ticker import Market, detect_market, entity_id_of, normalize_ticker

# fetch 动作门面：自动识别市场并分发到对应官方下载器。


def download_company(
    ticker_code: str,
    *,
    years: set[int] | None = None,
    types: list[str] | None = None,
    out_root: Path | None = None,
    latest_only: bool = False,
    force: bool = False,
    include_r_files: bool = False,
    paths: FinreportPaths | None = None,
) -> dict[str, Any]:
    """下载一家公司财报并返回统一 manifest 摘要。"""
    # 市场下载器按需加载，避免纯 ticker 操作依赖 requests。
    from . import cninfo, hkex, sec_edgar

    market: Market = detect_market(ticker_code)
    normalized = normalize_ticker(ticker_code, market)
    report_types = list(types or ["annual"])

    active_paths = paths or FinreportPaths()
    target_root = (
        Path(out_root).expanduser().resolve()
        if out_root is not None
        else active_paths.downloads / market / entity_id_of(normalized, market)
    )
    target_root.mkdir(parents=True, exist_ok=True)

    if market == "US":
        items = sec_edgar.download_company(
            normalized,
            years,
            report_types,
            str(target_root),
            force=force,
            latest_only=latest_only,
            download_r_files=include_r_files,
        )
    elif market == "HK":
        items = hkex.download_company(
            normalized,
            years,
            report_types,
            str(target_root),
            force=force,
            latest_only=latest_only,
        )
    else:
        items = cninfo.download_company(
            normalized,
            years,
            report_types,
            str(target_root),
            force=force,
            latest_only=latest_only,
        )

    manifest_path = target_root / "download_manifest.json"
    return {
        "ticker": normalized,
        "market": market,
        "out_dir": str(target_root),
        "manifest_path": str(manifest_path),
        "items": items,
    }


__all__ = [
    "Market",
    "cninfo",
    "detect_market",
    "download_company",
    "entity_id_of",
    "hkex",
    "normalize_ticker",
    "sec_edgar",
    "ticker",
]
