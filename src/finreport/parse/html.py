from __future__ import annotations

import heapq
import re
from typing import Any

from lxml import etree
from lxml import html as lxml_html

from ..text_norm import estimate_tokens, normalize_radicals
from .tables import TableBlock, expand_html_table, extract_unit_declaration, flatten_table_headers

# HTML 线性化：单次 DFS 维护 dom_path，表格子树跳过文本块，段落保留内联与 tail。

_SEGMENT_RE = re.compile(r"\[(\d+)\]")
_TEXT_TAGS = {"p", "div", "span", "h1", "h2", "h3", "h4", "h5", "h6", "li", "title"}

def _tag(element: Any) -> str:
    """元素本地标签名。"""
    return str(element.tag).split("}")[-1] if isinstance(element.tag, str) else ""

def element_path(element: Any) -> str:
    """生成稳定的 DOM 路径，同级同名元素带 [n] 序号。"""
    root = element
    while root.getparent() is not None:
        root = root.getparent()
    return dom_paths(root).get(element, "")

def dom_paths(root: Any) -> dict[Any, str]:
    """单次 DFS 生成元素 → dom_path。"""
    paths: dict[Any, str] = {}
    label = _tag(root) or "html"
    stack: list[tuple[Any, str]] = [(root, f"/{label}")]
    while stack:
        node, path = stack.pop()
        paths[node] = path
        counts: dict[str, int] = {}
        for child in node:
            if not isinstance(child.tag, str):
                continue
            child_tag = _tag(child)
            count = counts.get(child_tag, 0) + 1
            counts[child_tag] = count
            child_path = f"{path}/{child_tag}[{count}]" if count > 1 else f"{path}/{child_tag}"
            stack.append((child, child_path))
    return paths

def _dom_sort_key(path: str) -> tuple[int, ...]:
    """按 DOM 数字段自然排序。"""
    return tuple(int(value) for value in _SEGMENT_RE.findall(path or ""))

def _element_text(element: Any, cache: dict[Any, str] | None = None) -> str:
    """归一化元素可见文本；子树结果缓存复用，避免重复 itertext。"""
    if cache is None:
        cache = {}
    cached = cache.get(element)
    if cached is not None:
        return cached
    parts = [str(element.text or "")]
    for child in element:
        if isinstance(child.tag, str):
            parts.append(_element_text(child, cache))
            parts.append(str(child.tail or ""))
    text = normalize_radicals(" ".join(" ".join(parts).split()))
    cache[element] = text
    return text

def _block_text(element: Any, cache: dict[Any, str]) -> str:
    """段落文本包含内联子标签与子 tail，复用子树缓存。"""
    parts = [str(element.text or "")]
    for child in element:
        if isinstance(child.tag, str):
            parts.append(_element_text(child, cache))
            parts.append(str(child.tail or ""))
    return normalize_radicals(" ".join(" ".join(parts).split()))


def _neg_key(path: str) -> tuple[int, ...]:
    """文档顺序的反序键，供有界堆淘汰最靠后的候选。"""
    return tuple(-value for value in _dom_sort_key(path))


def _offer(
    heap: list[tuple[tuple[int, ...], int, dict[str, Any]]],
    block: dict[str, Any],
    counter: int,
    max_units: int,
) -> None:
    """把候选 block 放入至多 max_units 个的有界堆。"""
    if max_units <= 0:
        return
    key = _neg_key(str(block.get("dom_path") or ""))
    item = (key, counter, block)
    if len(heap) < max_units:
        heapq.heappush(heap, item)
    elif key > heap[0][0]:
        heapq.heapreplace(heap, item)

def _scan_dom(
    root: Any, max_units: int
) -> tuple[dict[Any, str], list[dict[str, str]], int]:
    """一次 DFS 返回路径表与有界文本块，跳过嵌套容器重复的同文正文。"""
    paths: dict[Any, str] = {}
    cache: dict[Any, str] = {}
    heap: list[tuple[tuple[int, ...], int, dict[str, Any]]] = []
    counter = 0
    total = 0
    label = _tag(root) or "html"
    stack: list[tuple[Any, str, bool, tuple[str, ...]]] = [(root, f"/{label}", False, ())]
    while stack:
        node, path, in_table, ancestors = stack.pop()
        paths[node] = path
        tag = _tag(node)
        child_in_table = in_table or tag == "table"
        emitted_text = ""
        if not child_in_table and tag in _TEXT_TAGS:
            candidate = _block_text(node, cache)
            if len(candidate) >= 2 and candidate not in ancestors:
                emitted_text = candidate
                total += 1
                _offer(
                    heap,
                    {"kind": "text", "dom_path": path, "text": candidate},
                    counter,
                    max_units,
                )
                counter += 1
        next_ancestors = ancestors + ((emitted_text,) if emitted_text else ())
        counts: dict[str, int] = {}
        for child in node:
            if not isinstance(child.tag, str):
                continue
            child_tag = _tag(child)
            count = counts.get(child_tag, 0) + 1
            counts[child_tag] = count
            child_path = f"{path}/{child_tag}[{count}]" if count > 1 else f"{path}/{child_tag}"
            stack.append((child, child_path, child_in_table, next_ancestors))
    return paths, [item[2] for item in heap], total

def _table_rows(table: Any, cache: dict[Any, str]) -> list[list[dict[str, Any]]]:
    """把 tr/th/td 转成带 colspan/rowspan 的二维 cell 结构；嵌套表的行归内层表。"""
    rows: list[list[dict[str, Any]]] = []
    for tr in table.xpath("./tr|./thead/tr|./tbody/tr|./tfoot/tr"):
        cells: list[dict[str, Any]] = []
        for cell in tr.xpath("./th|./td"):
            cells.append(
                {
                    "text": _element_text(cell, cache),
                    "colspan": cell.get("colspan", 1),
                    "rowspan": cell.get("rowspan", 1),
                }
            )
        if cells:
            rows.append(cells)
    return rows

def _detect_encoding(raw: bytes) -> str | None:
    """声明 charset 时交给 lxml 尊重；否则按 UTF-8/GB18030 探测，避免强制 UTF-8 乱码。"""
    if re.search(rb"<meta[^>]+charset", raw[:4096], re.I):
        return None
    for candidate in ("utf-8", "gb18030"):
        try:
            raw.decode(candidate)
            return candidate
        except UnicodeDecodeError:
            continue
    return None


def _empty_result(message: str) -> dict[str, Any]:
    """空文档返回空 units 与诊断，而不是抛 ParserError 中断整篇解析。"""
    return {
        "units": [],
        "diagnostics": [{"code": "HTML-EMPTY-001", "status": "WARNING", "message": message}],
    }


def parse_html(raw: bytes, *, max_units: int = 20000) -> dict[str, Any]:
    """线性化 HTML 全部 DOM block，表格直接输出 tables_json。"""
    if not raw or not raw.strip():
        return _empty_result("HTML 内容为空")
    parser = lxml_html.HTMLParser(encoding=_detect_encoding(raw), recover=True)
    try:
        root = lxml_html.fromstring(raw, parser=parser)
    except etree.ParserError:
        return _empty_result("HTML 无法解析")
    paths, text_blocks, total = _scan_dom(root, max_units)
    cache: dict[Any, str] = {}
    heap: list[tuple[tuple[int, ...], int, dict[str, Any]]] = []
    counter = 0
    for table in root.xpath("//table"):
        path = paths.get(table)
        if path is None:
            path = element_path(table)
        rows = _table_rows(table, cache)
        if not rows:
            continue
        grid = expand_html_table(rows)
        headers, data_rows = flatten_table_headers(grid)
        if not headers:
            continue
        parent = table.getparent()
        context = parent if parent is not None else table
        unit = extract_unit_declaration(_element_text(context, cache)[:1200]) or ""
        total += 1
        _offer(
            heap,
            TableBlock(
                dom_path=path,
                unit=unit,
                headers=headers,
                data_rows=data_rows,
                caption=" ".join(table.xpath(".//caption/text()")),
            ).to_dict(),
            counter,
            max_units,
        )
        counter += 1
    for block in text_blocks:
        _offer(heap, block, counter, max_units)
        counter += 1
    blocks = [item[2] for item in heap]
    blocks.sort(key=lambda block: _dom_sort_key(str(block.get("dom_path") or "")))

    diagnostics: list[dict[str, str]] = []
    truncated = total > max_units
    if truncated:
        dropped = total - len(blocks)
        diagnostics.append(
            {
                "code": "HTML-UNIT-001",
                "status": "WARNING",
                "message": f"DOM block 超过 {max_units}，已截断 {dropped} 个",
            }
        )
    units: list[dict[str, Any]] = []
    for index, block in enumerate(blocks[:max_units]):
        if block.get("headers"):
            unit = {"kind": "table", "dom_path": block.get("dom_path"), "table": block}
        else:
            unit = {
                "kind": "text",
                "dom_path": block.get("dom_path"),
                "text": block.get("text", ""),
            }
        rendered = unit.get("text") or _render_table(unit["table"])
        units.append(
            {
                "unit_index": index,
                "unit_kind": unit["kind"],
                "page_number": None,
                "dom_path": unit["dom_path"],
                "data_source": "html_dom",
                "is_ocr_placeholder": 0,
                "text": rendered,
                "tables_json": [unit["table"]] if unit["kind"] == "table" else [],
                "est_tokens": estimate_tokens(rendered),
            }
        )
    return {"units": units, "diagnostics": diagnostics}

def _render_table(table: dict[str, Any]) -> str:
    """表格 unit 的可读文本。"""
    rows = [" | ".join(str(cell) for cell in row) for row in table.get("rows", [])]
    return "\n".join([" | ".join(table.get("headers", [])), *rows])

__all__ = ["dom_paths", "element_path", "parse_html"]
