from __future__ import annotations

from .parser import PARSER_VERSION, parse_document
from .tables import TableBlock, expand_html_table, flatten_table_headers, render_markdown_table
from .vlm import VlmOcrConfig, VlmPageResult, load_cached_vlm_page, parse_page_spec, run_vlm_ocr

# 精简 parse 子包：对外只暴露解析入口、表格原语与 VLM 接口。

__all__ = [
    "PARSER_VERSION",
    "TableBlock",
    "VlmOcrConfig",
    "VlmPageResult",
    "expand_html_table",
    "flatten_table_headers",
    "load_cached_vlm_page",
    "parse_document",
    "parse_page_spec",
    "render_markdown_table",
    "run_vlm_ocr",
]
