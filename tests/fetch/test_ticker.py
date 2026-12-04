from __future__ import annotations

import pytest

from finreport.fetch.ticker import detect_market, entity_id_of, normalize_ticker

# Step 2 门禁：ticker 识别、归一化与实体 ID 回归。


@pytest.mark.parametrize(
    ("ticker", "expected"),
    [
        ("600519", "CN"),
        ("600519.SH", "CN"),
        ("600519.SS", "CN"),
        ("000858", "CN"),
        ("000858.SZ", "CN"),
        ("300750", "CN"),
        ("00700", "HK"),
        ("700.HK", "HK"),
        ("00005.HK", "HK"),
        ("MSFT", "US"),
        ("AAPL", "US"),
        ("BRK.B", "US"),
    ],
)
def test_detect_market(ticker: str, expected: str) -> None:
    """三市场代码形态识别。"""
    assert detect_market(ticker) == expected


@pytest.mark.parametrize(
    ("ticker", "market", "expected"),
    [
        ("600519", "CN", "600519.SH"),
        ("000858", "CN", "000858.SZ"),
        ("300750", "CN", "300750.SZ"),
        ("700", "HK", "00700"),
        ("00700", "HK", "00700"),
        ("msft", "US", "MSFT"),
    ],
)
def test_normalize_ticker(ticker: str, market: str, expected: str) -> None:
    """标准化代码格式。"""
    assert normalize_ticker(ticker, market) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("ticker", "market", "expected"),
    [
        ("600519", "CN", "CN_600519"),
        ("00700", "HK", "HK_00700"),
        ("MSFT", "US", "US_MSFT"),
    ],
)
def test_entity_id_of(ticker: str, market: str, expected: str) -> None:
    """实体 ID 带市场前缀。"""
    assert entity_id_of(ticker, market) == expected  # type: ignore[arg-type]


def test_invalid_ticker() -> None:
    """非法代码必须抛 ValueError。"""
    with pytest.raises(ValueError):
        detect_market("1234567")
    with pytest.raises(ValueError):
        detect_market("abc123")


__all__: list[str] = []
