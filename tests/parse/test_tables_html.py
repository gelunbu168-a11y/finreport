from __future__ import annotations

from finreport.parse.html import parse_html
from finreport.parse.tables import (
    TableBlock,
    can_merge_continued_table,
    expand_html_table,
    extract_unit_declaration,
    flatten_table_headers,
    merge_tables,
    render_markdown_table,
)

# Task 3 表格与 HTML：展开、表头、跨页续表、DOM 线性化与表格去重。


def test_expand_flatten_and_render_table() -> None:
    """colspan 展开、多级表头展平与 Markdown 渲染确定。"""
    rows = [
        [
            {"text": "项目", "colspan": 1, "rowspan": 1},
            {"text": "2025", "colspan": 2, "rowspan": 1},
        ],
        [
            {"text": "收入", "colspan": 1, "rowspan": 1},
            {"text": "100", "colspan": 1, "rowspan": 1},
            {"text": "90", "colspan": 1, "rowspan": 1},
        ],
    ]
    grid = expand_html_table(rows)
    assert grid[0] == ["项目", "2025", ""]
    headers, data = flatten_table_headers(grid)
    assert headers and data == [["收入", "100", "90"]]
    assert "| 收入 | 100 | 90 |" in render_markdown_table(headers, data)


def test_continued_table_merge_chain() -> None:
    """3+ 页续表可链式合并且剔除重复表头。"""
    first = TableBlock(1, None, "", ["Item", "2025"], [["Revenue", "100"]])
    second = TableBlock(2, None, "", ["Item", "2025"], [["Item", "2025"], ["Cost", "40"]])
    third = TableBlock(3, None, "", ["Item", "2025"], [["Item", "2025"], ["Tax", "10"]])
    assert can_merge_continued_table(first, second)
    merged = merge_tables(merge_tables(first, second), third)
    assert merged.page_start == 1
    assert [row[0] for row in merged.data_rows] == ["Revenue", "Cost", "Tax"]


def test_html_linearization_table_dedup() -> None:
    """表格内文本不重复进入正文 unit，表格结构直通。"""
    raw = """<html><body><p>单位：人民币千元</p><table>
    <tr><th>Item</th><th>2025</th></tr><tr><td>Revenue</td><td>100</td></tr>
    </table><p>附註一</p></body></html>""".encode()
    result = parse_html(raw)
    tables = [unit for unit in result["units"] if unit["unit_kind"] == "table"]
    texts = [unit["text"] for unit in result["units"] if unit["unit_kind"] == "text"]
    assert tables and tables[0]["tables_json"][0]["headers"]
    assert "Revenue" not in " ".join(texts)
    assert any("附註一" in text for text in texts)
    assert tables[0]["dom_path"].startswith("/html")


def test_html_text_keeps_inline_and_tail() -> None:
    """段落保留内联标签文本与 tail。"""
    raw = b"<html><body><p>Revenue <b>2025</b> increased</p></body></html>"
    texts = [
        unit["text"] for unit in parse_html(raw)["units"] if unit["unit_kind"] == "text"
    ]
    assert any("Revenue 2025 increased" in text for text in texts)

def test_extract_unit_declaration() -> None:
    """表前单位声明提取。"""
    assert extract_unit_declaration("单位：人民币千元\n项目 2025") == "人民币"


__all__: list[str] = []
