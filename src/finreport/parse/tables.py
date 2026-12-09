from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# 表格原语：展开、表头展平、跨页续表合并与 Markdown 渲染；无审计耦合。

_UNIT_RE = re.compile(
    r"(?:unit|units|单位|單位)\s*[:：]?\s*([A-Za-z]{3}|人民币|人民幣|美元|港元|元|千元|万元|百万元|亿元)",
    re.I,
)
_NUM_RE = re.compile(r"\d")


def _cell_text(cell: Any) -> str:
    """从 HTML cell 字典或原生字符串读取文本。"""
    if isinstance(cell, dict):
        return " ".join(str(cell.get("text") or "").split())
    return " ".join(str(cell or "").split())


def _cell_span(cell: Any, key: str) -> int:
    """读取 colspan / rowspan，非法值按 1 处理。"""
    value = _cell_text(cell) if not isinstance(cell, dict) else cell.get(key, 1)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def extract_unit_declaration(lines: list[str] | str) -> str | None:
    """从表前若干行提取单位声明。"""
    text = "\n".join(lines) if isinstance(lines, list) else lines
    match = _UNIT_RE.search(text[:1200])
    return match.group(1) if match else None


def _consume_pending(
    pending: dict[int, tuple[str, int, int]], current: list[str], column: int
) -> int:
    """回填挂起的 rowspan 单元格，宽度按其 colspan 展开，返回下一列号。

    续行必须占满 colspan 列，否则后续单元格整体左移、数值与表头错位。
    """
    text, remaining, span = pending[column]
    for offset in range(span):
        current.append(text if offset == 0 else "")
    if remaining > 1:
        pending[column] = (text, remaining - 1, span)
    else:
        del pending[column]
    return column + span


def expand_html_table(rows: list[list[Any]]) -> list[list[str]]:
    """按 colspan/rowspan 展开 HTML 表格为矩形网格。"""
    grid: list[list[str]] = []
    pending: dict[int, tuple[str, int, int]] = {}
    for row in rows:
        current: list[str] = []
        column = 0
        while column in pending:
            column = _consume_pending(pending, current, column)
        for cell in row:
            text = _cell_text(cell)
            colspan = _cell_span(cell, "colspan")
            rowspan = _cell_span(cell, "rowspan")
            while column in pending:
                column = _consume_pending(pending, current, column)
            for offset in range(colspan):
                current.append(text if offset == 0 else "")
                if rowspan > 1 and offset == 0:
                    pending[column] = (text, rowspan - 1, colspan)
                column += 1
        grid.append(current)
    width = max((len(row) for row in grid), default=0)
    return [row + [""] * (width - len(row)) for row in grid]


def _slim_grid(grid: list[list[str]]) -> list[list[str]]:
    """删除全空行列，压缩表格体量。"""
    if not grid:
        return []
    width = max(len(row) for row in grid)
    grid = [row + [""] * (width - len(row)) for row in grid]
    kept_columns = [index for index in range(width) if any(row[index].strip() for row in grid)]
    if not kept_columns:
        return []
    result = [[row[index] for index in kept_columns] for row in grid]
    return [row for row in result if any(cell.strip() for cell in row)]


def _numeric_ratio(row: list[str]) -> float:
    """行内数字单元格占比。"""
    cells = [cell for cell in row if cell.strip()]
    if not cells:
        return 0.0
    return sum(1 for cell in cells if _NUM_RE.search(cell)) / len(cells)


def _looks_like_header(row: list[str]) -> bool:
    """表头行启发式：含期间/项目词，且数字占比低。"""
    text = " ".join(row).lower()
    return (
        bool(re.search(r"(项目|項目|科目|item|20\d{2}|quarter|年度|period|附注|附註|note)", text))
        and _numeric_ratio(row) < 0.5
    )


def flatten_table_headers(grid: list[list[str]]) -> tuple[list[str], list[list[str]]]:
    """把多级表头展平成单行列名；找不到表头时首行作为表头。"""
    grid = _slim_grid(grid)
    if not grid:
        return [], []
    header_end = 0
    for index, row in enumerate(grid[:4]):
        if _looks_like_header(row):
            header_end = index + 1
    if header_end == 0:
        header_end = 1
    headers: list[str] = []
    width = len(grid[0])
    for column in range(width):
        parts: list[str] = []
        for row in grid[:header_end]:
            value = row[column].strip() if column < len(row) else ""
            if value and value not in parts:
                parts.append(value)
        headers.append(" / ".join(parts) or f"col{column + 1}")
    return headers, [row for row in grid[header_end:] if any(cell.strip() for cell in row)]


@dataclass
class TableBlock:
    """一页上的结构化表格块。"""

    page_number: int | None = None
    dom_path: str | None = None
    unit: str = ""
    headers: list[str] = field(default_factory=list)
    data_rows: list[list[str]] = field(default_factory=list)
    caption: str = ""

    @property
    def page_start(self) -> int | None:
        """页段起点。"""
        return self.page_number

    @property
    def page_end(self) -> int | None:
        """页段终点。"""
        return self.page_number

    def to_dict(self) -> dict[str, Any]:
        """转 JSON 兼容字典。"""
        return {
            "page": self.page_number,
            "dom_path": self.dom_path,
            "unit": self.unit,
            "headers": self.headers,
            "rows": self.data_rows,
            "caption": self.caption,
        }


def _similarity(left: list[str], right: list[str]) -> float:
    """表头重合度。"""
    if not left or not right:
        return 0.0
    return len(set(left) & set(right)) / max(len(set(left)), len(set(right)))


def contains_major_heading(texts: list[str]) -> bool:
    """文本块中是否出现独立主标题，用于阻断续表合并。"""
    pattern = re.compile(
        r"^(?:合并|合併|综合|綜合)?(?:资产|資產|利润|利潤|损益|損益|现金|現金)|statements?\s+of",
        re.I,
    )
    return any(pattern.match(str(text).strip()) for text in texts)


def can_merge_continued_table(previous: TableBlock, current: TableBlock) -> bool:
    """判断相邻表是否为跨页续表（含 3+ 页链式场景）。"""
    if previous.page_number is None or current.page_number is None:
        return False
    if (
        current.page_number <= previous.page_number
        or current.page_number - previous.page_number > 2
    ):
        return False
    if contains_major_heading([current.caption]):
        return False
    similar = _similarity(previous.headers, current.headers)
    repeated = any(row and row[0] in previous.headers for row in current.data_rows[:1])
    return similar >= 0.5 or repeated


def merge_tables(previous: TableBlock, current: TableBlock) -> TableBlock:
    """合并续表并剔除重复表头行。"""
    repeated = set(previous.headers)
    rows = [row for row in current.data_rows if not (row and row[0] in repeated)]
    return TableBlock(
        page_number=previous.page_number,
        dom_path=previous.dom_path,
        unit=previous.unit or current.unit,
        headers=previous.headers,
        data_rows=previous.data_rows + rows,
        caption=previous.caption,
    )


def render_markdown_table(
    headers: list[str], rows: list[list[str]], caption: str | None = None
) -> str:
    """渲染成确定性 GFM 表格。"""
    if not headers:
        return ""
    lines = [f"> {caption}"] if caption else []
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("|" + "|".join("---" for _ in headers) + "|")
    lines.extend("| " + " | ".join(row[: len(headers)]) + " |" for row in rows)
    return "\n".join(lines)


__all__ = [
    "TableBlock",
    "can_merge_continued_table",
    "contains_major_heading",
    "expand_html_table",
    "extract_unit_declaration",
    "flatten_table_headers",
    "merge_tables",
    "render_markdown_table",
]
