from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from finreport.parse.vlm import (
    VlmOcrConfig,
    VlmRateLimitError,
    cache_key,
    load_cached_vlm_page,
    parse_page_spec,
    run_vlm_ocr,
)
from finreport.paths import FinreportPaths

# Task 3 VLM：页码解析、缓存精确命中、429 重试与密钥隔离。


class _Pix:
    """最小 Pixmap 替身。"""

    width = 100

    def tobytes(self, _fmt: str) -> bytes:
        """返回假图片字节。"""
        return b"image"


class _Page:
    """最小页面替身。"""

    def get_pixmap(self, matrix: Any) -> _Pix:
        """忽略矩阵返回假图。"""
        del matrix
        return _Pix()


class _Doc:
    """最小文档替身。"""

    def __getitem__(self, index: int) -> _Page:
        """任意页返回同一替身。"""
        del index
        return _Page()


def test_page_spec_and_cache(tmp_path: Path) -> None:
    """页码规格与本地缓存精确命中。"""
    assert parse_page_spec("1,3-5") == (1, 3, 4, 5)
    paths = FinreportPaths(tmp_path / "home")
    vlm = VlmOcrConfig(mode="auto", model="m", base_url="http://local", api_key="secret")
    key = cache_key("h" * 64, 3, vlm)
    path = paths.vlm_cache_path(key)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"file_hash": "h" * 64, "page": 3, "markdown": "| 收入 | 100 |", "model": "m"})
    )
    cached = load_cached_vlm_page(paths, "h" * 64, 3, vlm)
    assert cached is not None and cached.cached
    assert load_cached_vlm_page(paths, "other", 3, vlm) is None
    assert "secret" not in json.dumps(vlm.redacted_dict())


def test_run_vlm_ocr_retries_and_parses_tables(tmp_path: Path, monkeypatch: Any) -> None:
    """429 重试一次后解析 VLM Markdown 表格，密钥不进入结果。"""
    calls: list[int] = []

    def transport(url: str, payload: dict[str, Any], key: str) -> str:
        del url, payload, key
        calls.append(1)
        if len(calls) == 1:
            raise VlmRateLimitError(0)
        return "```markdown\n| Item | 2025 |\n| --- | --- |\n| Revenue | 100 |\n```"

    monkeypatch.setattr("finreport.parse.vlm.time.sleep", lambda _: None)
    paths = FinreportPaths(tmp_path / "home")
    vlm = VlmOcrConfig(
        mode="auto", model="m", base_url="http://local", api_key="secret", pages=(1,)
    )
    results = run_vlm_ocr(
        _Doc(), file_hash="h" * 64, pages=(1,), vlm=vlm, paths=paths, transport=transport
    )
    assert len(calls) == 2
    assert results[1].ok and "| Revenue | 100 |" in results[1].markdown
    assert "secret" not in json.dumps({page: result.__dict__ for page, result in results.items()})


__all__: list[str] = []
