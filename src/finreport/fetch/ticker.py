from __future__ import annotations

import re
from typing import Literal

# 三市场代码类型：A 股 / 港股 / 美股。
Market = Literal["CN", "HK", "US"]


def detect_market(ticker: str) -> Market:
    """按代码形态识别市场；无法识别时抛出 ValueError。"""
    text = ticker.strip().upper()

    # 显式交易所后缀优先；美股的点号属于 ticker 本身，不在此处截断。
    if "." in text:
        _code, suffix = text.rsplit(".", 1)
        if suffix in ("SH", "SS", "SZ"):
            return "CN"
        if suffix == "HK":
            return "HK"

    if re.fullmatch(r"[A-Z][A-Z.\-]{0,9}", text):
        return "US"

    if text.isdigit():
        length = len(text)
        if length == 6:
            return "CN"
        if length <= 5:
            return "HK"
        raise ValueError(f"无法识别: {ticker} (数字代码长度 {length} 不在 A股(6)/港股(<=5) 范围)")

    raise ValueError(f"无法识别 ticker: {ticker}")


def normalize_ticker(ticker: str, market: Market) -> str:
    """归一化代码：A 股带交易所后缀，港股补足 5 位，美股转大写。"""
    text = ticker.strip().upper()

    if market == "CN":
        code = text.split(".")[0].zfill(6)
        if "." in text:
            suffix = text.rsplit(".", 1)[1]
            suffix = "SH" if suffix == "SS" else suffix
        else:
            # 6/9 开头为沪市，其余为深市。
            suffix = "SH" if code[0] in ("6", "9") else "SZ"
        return f"{code}.{suffix}"

    if market == "HK":
        return text.split(".")[0].zfill(5)

    return text


def entity_id_of(ticker: str, market: Market) -> str:
    """生成市场前缀的实体 ID，如 CN_600519 / HK_00700 / US_MSFT。"""
    if market == "CN":
        return f"CN_{ticker.split('.')[0].zfill(6)}"
    if market == "HK":
        return f"HK_{ticker.split('.')[0].zfill(5)}"
    return f"US_{ticker.upper()}"


__all__ = ["Market", "detect_market", "normalize_ticker", "entity_id_of"]
