from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import pymupdf

from ..paths import FinreportPaths
from ..text_norm import (
    classify_page_type,
    estimate_tokens,
    normalize_radicals,
    text_quality,
)
from .tables import TableBlock, extract_unit_declaration, flatten_table_headers
from .vlm import VlmOcrConfig, load_cached_vlm_page, parse_vlm_tables

# PDF 解析：字体修复、乱码/扫描页门禁、结构化表格、书签与本地 VLM 缓存直通。

_MAX_PDF_SIZE = 200 * 1024 * 1024
_DIGIT_RE = re.compile(r"\d[\d,.]*")
# 布局分析（find_tables 的 ONNX 通道）是 PDF 解析热点；缓存最终表格结果，不改变提取规则。
# 前缀是提取逻辑版本：改动 tables.py / text_norm.py 的表格语义时必须手动递增，否则旧缓存永久回放。
_TABLE_EXTRACT_VERSION = "2"
_TABLE_CACHE_VERSION = f"{_TABLE_EXTRACT_VERSION}|{getattr(pymupdf, 'VersionBind', 'unknown')}"


def _load_table_cache(paths: FinreportPaths, file_hash: str) -> tuple[dict[str, Any], Path]:
    """读取按内容哈希隔离的表格缓存；版本不符时从头计算。"""
    target = paths.table_cache / f"{file_hash[:16]}.json"
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, target
    if payload.get("version") != _TABLE_CACHE_VERSION or not isinstance(
        payload.get("pages"), dict
    ):
        return {}, target
    return payload["pages"], target


def _save_table_cache(target: Path, pages: dict[str, Any]) -> None:
    """原子写回表格缓存。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(
            {"version": _TABLE_CACHE_VERSION, "pages": pages},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    temporary.replace(target)


def _has_cmap(buffer: bytes) -> bool:
    """内嵌 SFNT 是否含 cmap 表。"""
    if len(buffer) < 12:
        return False
    count = int.from_bytes(buffer[4:6], "big")
    for index in range(count):
        offset = 12 + index * 16
        if offset + 4 <= len(buffer) and buffer[offset : offset + 4] == b"cmap":
            return True
    return False


def is_unrecoverable_font(document: Any, xref: int, font_type: str, cache: dict[int, bool]) -> bool:
    """Type0 字体缺少 ToUnicode 且内嵌字体无 cmap 时不可恢复。"""
    if xref in cache:
        return cache[xref]
    result = False
    if font_type == "Type0":
        try:
            if document.xref_get_key(xref, "ToUnicode")[1] == "null":
                result = not _has_cmap(document.extract_font(xref)[3])
        except Exception:  # noqa: BLE001
            result = False
    cache[xref] = result
    return result


def open_pdf_repaired(source: Path) -> tuple[Any, int]:
    """修复损坏的 ToUnicode 流并返回文档与修复数。"""
    document = pymupdf.open(str(source))
    if document.needs_pass or document.page_count == 0:
        return document, 0
    xrefs: set[int] = set()
    for index in range(document.page_count):
        try:
            xrefs.update(font[0] for font in document.get_page_fonts(index))
        except Exception:  # noqa: BLE001
            continue
    repaired = 0
    for xref in xrefs:
        try:
            match = re.search(r"/ToUnicode\s+(\d+)\s+0\s+R", document.xref_object(xref))
            if not match:
                continue
            stream = document.xref_stream(int(match.group(1)))
            if stream and b"begincmap" in stream:
                continue
            document.xref_set_key(xref, "ToUnicode", "null")
            repaired += 1
        except Exception:  # noqa: BLE001
            continue
    if not repaired:
        return document, 0
    fd, temporary = tempfile.mkstemp(prefix="finreport-repair-", suffix=".pdf")
    os.close(fd)
    try:
        document.save(temporary)
        document.close()
        return pymupdf.open(temporary), repaired
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def _mojibake_ratio(text: str) -> float:
    """乱码字符占比。"""
    if not text:
        return 0.0
    bad = sum(
        1
        for char in text
        if char == "\ufffd"
        or 0xE000 <= ord(char) <= 0xF8FF
        or (ord(char) < 32 and char not in "\n\r\t")
    )
    return bad / len(text)


def _image_area_ratio(page: Any, rects: list[Any]) -> float:
    """图片覆盖页面面积比例。"""
    area = page.rect.width * page.rect.height
    if area <= 0:
        return 0.0
    covered = 0.0
    for rect in rects:
        width = max(0.0, min(rect.x1, page.rect.x1) - max(rect.x0, page.rect.x0))
        height = max(0.0, min(rect.y1, page.rect.y1) - max(rect.y0, page.rect.y0))
        covered += width * height
    return min(1.0, covered / area)


def _should_skip_table_page(
    page: Any, text: str, document: Any, font_cache: dict[int, bool]
) -> bool:
    """用已提取文本判定扫描页或不可恢复字体页是否跳过表格提取。"""
    if len(text.strip()) < 50:
        rects: list[Any] = []
        try:
            for image in page.get_images(full=True):
                rects.extend(page.get_image_rects(image[0]))
        except Exception:  # noqa: BLE001
            rects = []
        if _image_area_ratio(page, rects) > 0.8:
            return True
    _, printable = text_quality(text)
    try:
        page_fonts = page.get_fonts(full=True)
    except Exception:  # noqa: BLE001 —— 损坏字体字典不能让整篇 PDF 解析失败
        page_fonts = []
    unrecoverable = any(
        is_unrecoverable_font(document, int(font[0]), str(font[2]), font_cache)
        for font in page_fonts
    )
    return (_mojibake_ratio(text) > 0.02 or printable < 0.6) and unrecoverable


def _tables_for_page(page: Any, page_number: int, unit: str) -> list[dict[str, Any]]:
    """用 PyMuPDF 的 find_tables 提取结构化表格。"""

    tables: list[dict[str, Any]] = []
    for found in page.find_tables():
        grid = [
            [normalize_radicals(" ".join(str(cell or "").split())) for cell in row]
            for row in found.extract()
        ]
        headers, rows = flatten_table_headers(grid)
        if not headers:
            continue
        tables.append(
            TableBlock(
                page_number=page_number,
                unit=unit,
                headers=headers,
                data_rows=rows,
            ).to_dict()
        )
    return tables


def _strip_running_lines(pages: list[str]) -> list[str]:
    """移除跨页重复的页眉页脚。"""
    if len(pages) < 3:
        return pages
    heads = Counter(page.splitlines()[0].strip() for page in pages if page.splitlines())
    tails = Counter(page.splitlines()[-1].strip() for page in pages if page.splitlines())
    common = {text for text, count in heads.items() if count >= 3 and text} | {
        text for text, count in tails.items() if count >= 3 and text
    }
    return [
        "\n".join(line for line in page.splitlines() if line.strip() not in common)
        for page in pages
    ]


def _dedup_table_text(text: str, tables: list[dict[str, Any]]) -> str:
    """只删除与表格整行完全一致的正文行，避免挖空正文段落。"""
    repeated = set()
    for table in tables:
        for row in table.get("rows") or []:
            line = " | ".join(" ".join(str(cell or "").split()) for cell in row).strip()
            if line:
                repeated.add(line)
    return "\n".join(
        line for line in text.splitlines() if line.strip() not in repeated
    )


def _toc_entries(document: Any, page_count: int) -> list[dict[str, Any]]:
    """把 PDF 原生书签转成附注地图可读的 TOC 条目。"""
    entries: list[dict[str, Any]] = []
    try:
        raw_toc = document.get_toc() or []
    except Exception:  # noqa: BLE001
        return entries
    for index, item in enumerate(raw_toc):
        level, title, start = item[0], str(item[1]), int(item[2])
        end = int(raw_toc[index + 1][2]) - 1 if index + 1 < len(raw_toc) else page_count
        entries.append(
            {
                "note_id": f"TOC-{index + 1}",
                "title": title,
                "level": level,
                "kind": "toc",
                "page_start": start,
                "page_end": max(start, end),
                "unit_start": start - 1,
                "unit_end": max(start, end) - 1,
                "source": "pdf_toc",
            }
        )
    return entries


def parse_pdf(
    source: Path,
    *,
    paths: FinreportPaths,
    file_hash: str,
    vlm: VlmOcrConfig | None = None,
) -> dict[str, Any]:
    """完整解析 PDF，返回 units / toc / diagnostics / page_digits。"""
    if source.stat().st_size > _MAX_PDF_SIZE:
        raise ValueError(f"PDF 超过大小限制：{source}")
    document, repaired = open_pdf_repaired(source)
    diagnostics: list[dict[str, Any]] = []
    if repaired:
        diagnostics.append(
            {
                "code": "PDF-REPAIR-000",
                "status": "PASS",
                "message": f"修复 {repaired} 个 ToUnicode 流",
            }
        )
    font_cache: dict[int, bool] = {}
    pages: list[str] = []
    digits: dict[str, list[str]] = {}
    tables_by_page: dict[int, list[dict[str, Any]]] = {}
    sources: dict[int, str] = {}
    raw_texts: dict[int, str] = {}
    skipped_pages: set[int] = set()
    units: list[dict[str, Any]] = []
    cache_paths = paths if isinstance(paths, FinreportPaths) else FinreportPaths(paths)
    cached_tables, cache_target = _load_table_cache(cache_paths, file_hash)
    cache_dirty = False

    for index in range(document.page_count):
        page_number = index + 1
        page = document[index]
        raw_text = normalize_radicals(str(page.get_text("text") or ""))
        raw_texts[page_number] = raw_text
        digits[str(page_number)] = _DIGIT_RE.findall(raw_text)
        skip_page = _should_skip_table_page(page, raw_text, document, font_cache)
        if skip_page:
            skipped_pages.add(page_number)
        page_text = raw_text
        tables: list[dict[str, Any]] = []
        data_source = "pdf_text"
        tables_by_page[page_number] = []
        likely_table = (
            classify_page_type(page_text) in {"table", "mixed"}
            or "statement" in page_text.lower()
            or "表" in page_text
        )
        if not skip_page and likely_table:
            cache_key = str(page_number)
            if cache_key in cached_tables:
                # 深拷贝：后续 VLM 合并会 extend tables，绝不能污染缓存对象。
                tables = copy.deepcopy(cached_tables[cache_key])
            else:
                try:
                    tables = _tables_for_page(
                        page, page_number, extract_unit_declaration(page_text[:1200]) or ""
                    )
                    cached_tables[cache_key] = copy.deepcopy(tables)
                    cache_dirty = True
                except Exception as exc:  # noqa: BLE001
                    diagnostics.append(
                        {
                            "code": "PDF-TABLE-001",
                            "status": "WARNING",
                            "message": f"p{page_number}: {type(exc).__name__}",
                        }
                    )
        if vlm is not None:
            cached = load_cached_vlm_page(paths, file_hash, page_number, vlm)
            if cached is not None and cached.ok:
                vlm_tables = parse_vlm_tables(cached.markdown)
                degraded = (
                    skip_page
                    or len(raw_text.strip()) < 10
                    or text_quality(raw_text)[1] < 0.6
                )
                if degraded:
                    page_text = cached.markdown
                    tables = vlm_tables
                else:
                    page_text += "\n" + cached.markdown
                    tables.extend(vlm_tables)
                data_source = "vlm_ocr"
        tables_by_page[page_number] = tables
        sources[page_number] = data_source
        pages.append(page_text)

    pages = _strip_running_lines(pages)
    for index, text in enumerate(pages):
        page_number = index + 1
        tables = tables_by_page.get(page_number, [])
        text = _dedup_table_text(text, tables)
        page_source = sources.get(page_number, "pdf_text")
        if tables or page_source == "vlm_ocr":
            placeholder = False
        else:
            page_raw = raw_texts.get(page_number, "")
            placeholder = (
                page_number in skipped_pages
                or len(page_raw.strip()) < 10
                or text_quality(page_raw)[1] < 0.6
            )
        units.append(
            {
                "unit_index": index,
                "unit_kind": "pdf_page",
                "page_number": page_number,
                "dom_path": None,
                "data_source": "pdf_partial_missing" if placeholder else page_source,
                "is_ocr_placeholder": int(placeholder),
                "text": text or f"> [!WARNING] 第 {page_number} 页：OCR 占位，未开启 VLM OCR。",
                "tables_json": tables,
                "est_tokens": estimate_tokens(text),
            }
        )
        if page_number in skipped_pages:
            diagnostics.append(
                {
                    "code": "PDF-TABLE-SKIP-001",
                    "status": "WARNING",
                    "message": f"p{page_number} 跳过表格提取",
                }
            )
    toc = _toc_entries(document, document.page_count)
    document.close()
    if cache_dirty:
        _save_table_cache(cache_target, cached_tables)
    return {"units": units, "toc": toc, "diagnostics": diagnostics, "page_digits": digits}


__all__ = ["is_unrecoverable_font", "open_pdf_repaired", "parse_pdf"]
