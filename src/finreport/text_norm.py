from __future__ import annotations

import math
import re
import unicodedata

# 统一文本工具：繁简、康熙部首、FTS5 分词、Token 预算与会计数字。

_T2S_PAIRS = """
貨货 應应 資资 產产 負负 債债 損损 現现 權权 稅税 關关 連连 減减 發发 儲储 備备 撥拨 註注
銷销 營营 業业 務务 財财 報报 審审 計计 綜综 併并 團团 潤润 額额 幣币 東东 淨净 攤摊 餘余
貸贷 預预 匯汇 兌兑 賃赁 擔担 訟讼 訴诉 獎奖 勵励 購购 賣卖 買买 廠厂 設设 動动 長长 經经
濟济 價价 轉转 讓让 變变 續续 統统 總总 細细 節节 項项 類类 數数 據据 較较 際际 國国 區区
華华 證证 銀银 險险 質质 結结 構构 劃划 歸归 屬属 遞递 違违 約约 賠赔 償偿 補补 貼贴
會会 萬万 與与 從从 對对 無无 處处 點点 為为 時时 間间 開开 門门 問问 題题 實实 體体 係系
將将 來来 過过 還还 進进 決决 監监 執执 運运 場场 員员 冊册 義义 範范 圍围 標标 準准 則则
條条 說说 書书 欄栏 橫横 縱纵 軸轴 賬账 帳账 戶户 記记 錄录 檢检 核核 當当 風风 內内 獨独
層层 級级 議议 歲岁 幾几 個个 們们 這这 樣样 種种 橋桥 麗丽 樹树 舉举 學学 覺觉 號号 愛爱
邊边 賓宾 參参 側侧 車车 稱称 誠诚 遲迟 觸触 辭辞 達达 黨党 導导 燈灯 敵敌 電电 斷断 隊队
惡恶 爾尔 費费 奮奋 復复 複复 機机 積积 極极 亞亚 親亲 歡欢 雙双 薦荐 寶宝 壽寿 勢势 盤盘
練练 彈弹 強强 灣湾 訊讯 訪访 許许 診诊 評评 識识 課课 調调 諾诺 謀谋 謂谓 讀读 讚赞
貴贵 賢贤 賦赋 賭赌 賞赏 賜赐 賺赚 貝贝 責责 貪贪 貫贯 貢贡 貧贫 販贩 賽赛 贊赞 贏赢
廣广 莊庄 慶庆 庫库 龐庞 厭厌 憶忆 憂忧 憤愤 懼惧 惱恼 悅悦 懸悬 憲宪 慘惨 擴扩 攝摄 撲扑
撫抚 拋抛 擁拥 擇择 換换 揮挥 掛挂 曬晒 曉晓 暫暂 舊旧 騰腾 飲饮 飾饰 養养 餓饿 館馆 樓楼
樂乐 潔洁 濁浊 測测 澤泽 滿满 潛潜 爐炉 燒烧 災灾 煙烟 環环 維维 綱纲 紅红 納纳 紛纷 紡纺
組组 終终 紀纪 純纯 紗纱 絡络 網网 縮缩 繳缴 繼继 纖纤 軌轨 輪轮 輕轻 載载 辦办 農农 遠远
適适 選选 遊游 郵邮 鄉乡 鋼钢 錢钱 銅铜 鏡镜 鐵铁 鑑鉴 鎖锁 針针 聞闻 閱阅 雲云 霧雾 靈灵
畝亩 醫医 殘残 殺杀 湯汤 溫温 溼湿 濃浓 鹽盐 麥麦 麵面 繩绳 繪绘 聯联 職职 講讲 謝谢
確确 認认 歷历 曆历 驗验 佔占 峯峰 衆众 螢荧
""".split()
T2S = {pair[0]: pair[1] for pair in _T2S_PAIRS if len(pair) == 2}
_RADICAL_FIX = {"⾄": "至", "⽉": "月", "⽇": "日"}
_FTS_RE = re.compile(r"[A-Za-z0-9]+|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_PRINTABLE_RE = re.compile(r"[\x20-\u007e]")
_NUMBER_LINE_RE = re.compile(r"[\d,]{3,}.*[\d,]{3,}")
_PAGE_RE = re.compile(r"(?:第\s*\d+\s*页|PAGE\s+\d+|p\.\s*\d+)", re.I)
_SPACE_RE = re.compile(r"[\s\u00a0\u2007\u202f]+")
_CURRENCY_RE = re.compile(r"[¥$€£￥]|RMB|USD|CNY|HKD|人民币|人民幣", re.I)


def normalize_radicals(text: str) -> str:
    """康熙部首经 NFKC 兼容分解还原；仅该区块生效，不误改全角标点。"""
    return "".join(
        _RADICAL_FIX.get(
            char,
            unicodedata.normalize("NFKC", char) if 0x2F00 <= ord(char) <= 0x2FDF else char,
        )
        for char in text
    )


def to_simplified(text: str) -> str:
    """繁简归一，保持字符串长度与溯源位置不变。"""
    return "".join(T2S.get(char, char) for char in normalize_radicals(text))


def tokenize_for_fts(text: str) -> str:
    """FTS5 索引串：ASCII 整词 + CJK 单字与相邻 2-gram。"""
    tokens: list[str] = []
    for match in _FTS_RE.finditer(to_simplified(text).lower()):
        token = match.group(0)
        if token[0].isascii():
            tokens.append(token)
        else:
            tokens.extend(token)
            tokens.extend(token[i : i + 2] for i in range(len(token) - 1))
    return " ".join(tokens)


def text_quality(text: str) -> tuple[float, float]:
    """返回 (中文字符占比, 可打印字符占比)。"""
    sample = (text or "")[:20000]
    total = max(len(sample), 1)
    cjk = len(_CJK_RE.findall(sample)) / total
    printable = (len(_PRINTABLE_RE.findall(sample)) + len(_CJK_RE.findall(sample))) / total
    return round(cjk, 4), round(printable, 4)


def classify_page_type(text: str) -> str:
    """页面四态分类：ocr_only / table / mixed / native_text。"""
    cleaned = (text or "").strip()
    if len(cleaned) < 50:
        return "ocr_only"
    lines = [line for line in cleaned.splitlines() if line.strip()]
    ratio = sum(1 for line in lines if _NUMBER_LINE_RE.search(line)) / max(len(lines), 1)
    return "table" if ratio > 0.4 else "mixed" if ratio > 0.15 else "native_text"


def _is_cjk(char: str) -> bool:
    """CJK 汉字或全角标点。"""
    point = ord(char)
    return (
        0x3400 <= point <= 0x4DBF
        or 0x4E00 <= point <= 0x9FFF
        or 0x3000 <= point <= 0x303F
        or 0xFF00 <= point <= 0xFFEF
    )


def estimate_tokens(text: str) -> int:
    """确定性 Token 估算。"""
    if not text:
        return 0
    cjk = sum(1 for char in text if _is_cjk(char))
    return max(1, math.ceil(cjk / 1.5 + (len(text) - cjk) / 4))


def _omission(remainder: str, compact: bool) -> str:
    """构造显式截断提示。"""
    marks = sorted({m.group(0).strip() for m in _PAGE_RE.finditer(remainder)})
    if marks:
        return (
            f"\n…[截断：剩余{len(marks)}页]"
            if compact
            else f"\n\n…[已截断：剩余 {len(marks)} 页未展示]"
        )
    count = len(remainder.splitlines())
    return f"\n…[截断：剩余{count}行]" if compact else f"\n\n…[已截断：剩余 {count} 行未展示]"


def truncate_to_tokens(text: str, max_tokens: int) -> tuple[str, bool]:
    """按行安全截断，返回 (文本, 是否截断)。"""
    if max_tokens <= 0:
        return "…[截断]", True
    if estimate_tokens(text) <= max_tokens:
        return text, False
    lines = text.splitlines(keepends=True)
    for compact in (False, True):
        low, high = 0, len(lines)
        while low < high:
            mid = (low + high + 1) // 2
            if (
                estimate_tokens("".join(lines[:mid]) + _omission("".join(lines[mid:]), compact))
                <= max_tokens
            ):
                low = mid
            else:
                high = mid - 1
        result = "".join(lines[:low]).rstrip() + _omission("".join(lines[low:]), compact)
        if low > 0 and estimate_tokens(result) <= max_tokens:
            return result, True
    note = _omission(text, True)
    return (note, True) if estimate_tokens(note) <= max_tokens else ("…[截断]", True)


def parse_number(text: str | None) -> float | None:
    """会计数值解析：千分位、括号负数、欧元小数与百分号。"""
    if not text:
        return None
    raw = _SPACE_RE.sub("", str(text))
    negative = raw.startswith("(") and raw.endswith(")")
    if negative:
        raw = raw[1:-1]
    raw = (
        _CURRENCY_RE.sub("", raw)
        .replace("%", "")
        .replace("—", "-")
        .replace("–", "-")
        .replace("−", "-")
    )
    if raw.startswith("-"):
        negative, raw = True, raw[1:]
    raw = re.sub(r"[^0-9.,]", "", raw)
    if not raw:
        return None
    if "," in raw and "." in raw:
        decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
        thousands = "." if decimal == "," else ","
        raw = raw.replace(thousands, "").replace(decimal, ".")
    elif "," in raw:
        raw = (
            raw.replace(",", "")
            if re.fullmatch(r"\d{1,3}(,\d{3})+", raw)
            else raw.replace(",", ".")
        )
    elif raw.count(".") > 1:
        raw = raw.replace(".", "")
    try:
        value = float(raw)
    except ValueError:
        return None
    return -value if negative else value


def numbers_compatible(expected: float, actual: float, *, text: str = "") -> bool:
    """数值一致或相差 10 的幂次/百分号两种写法。"""
    if expected == actual or (actual and abs(expected - actual) / abs(actual) <= 1e-6):
        return True
    if expected and actual:
        for exponent in (2, 3, 4, 6, 8, 9):
            if (
                abs(expected / actual / 10**exponent - 1) <= 1e-5
                or abs(expected / actual * 10**exponent - 1) <= 1e-5
            ):
                return True
    return "%" in (text or "") and (
        abs(expected - actual * 100) < 1e-6 or abs(expected * 100 - actual) < 1e-6
    )


__all__ = [
    "classify_page_type",
    "estimate_tokens",
    "normalize_radicals",
    "numbers_compatible",
    "parse_number",
    "text_quality",
    "to_simplified",
    "tokenize_for_fts",
    "truncate_to_tokens",
]
