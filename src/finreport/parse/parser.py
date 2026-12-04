from __future__ import annotations

import hashlib
import shutil
import zipfile
from pathlib import Path
from typing import Any

from ..db import FinreportDB
from ..paths import FinreportPaths
from ..read.note_map import build_note_map
from ..read.statements import build_compact_statements
from ..text_norm import estimate_tokens
from .html import parse_html
from .pdf import parse_pdf
from .quality import build_quality
from .vlm import VlmOcrConfig
from .xbrl import parse_xbrl

# 唯一公开解析入口：哈希存证 → 格式分派 → 质量门禁 → 单库事务写入。

PARSER_VERSION = "1.1.0"
_CONTRACT_VERSION = "1.0.0"
_COMPANION_SUFFIXES = (".xsd", "_cal.xml", "_def.xml", "_lab.xml", "_pre.xml")


def _source_bytes(source: Path | bytes) -> tuple[bytes, Path | None]:
    """返回原始字节与可选源路径。"""
    if isinstance(source, bytes):
        return source, None
    path = Path(source).expanduser().resolve()
    return path.read_bytes(), path


def _detect(raw: bytes, path: Path | None) -> str:
    """按内容优先探测 PDF / HTML / iXBRL / XBRL / ZIP，扩展名仅作兜底。"""
    name = str(path.name).lower() if path else ""
    if raw[:5] == b"%PDF-":
        return "pdf"
    if raw[:2] == b"PK":
        return "zip"
    head = raw[:200000]
    if b"inlineXBRL" in head or b"ix:nonFraction" in head:
        return "inline_xbrl"
    opening = raw[:4096].decode("utf-8", "ignore").lstrip().lower()
    if opening.startswith("<!doctype html") or opening.startswith("<html") or "<body" in opening:
        return "html"
    if name.endswith((".htm", ".html")):
        return "html"
    if name.endswith(".pdf"):
        return "pdf"
    if name.endswith(".zip"):
        return "zip"
    return "xbrl"


def _save_raw(paths: FinreportPaths, doc_id: str, raw: bytes, source: Path | None, fmt: str) -> str:
    """按内容哈希保存原件与 companion taxonomy，绝不覆盖。"""
    directory = paths.raw_dir(doc_id)
    directory.mkdir(parents=True, exist_ok=True)
    filename = source.name if source else f"document.{fmt if fmt != 'inline_xbrl' else 'htm'}"
    target = directory / filename
    if not target.exists():
        target.write_bytes(raw)
    if source is not None and source.exists() and fmt != "pdf":
        for companion in source.parent.iterdir():
            if (
                companion.is_file()
                and companion.name != source.name
                and companion.name.lower().endswith(_COMPANION_SUFFIXES)
            ):
                destination = directory / companion.name
                if not destination.exists():
                    shutil.copy2(companion, destination)
    return f"raw/{doc_id}/{filename}"


def _zip_main(raw: bytes) -> tuple[bytes, str]:
    """ZIP 包中优先取主 HTML，返回字节与实际条目名。"""
    import io
    from pathlib import PurePosixPath

    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = [name for name in archive.namelist() if name.lower().endswith((".htm", ".html"))]
        if not names:
            raise ValueError("ZIP 中未找到 HTML 主文件")
        selected = sorted(names)[0]
        return archive.read(selected), PurePosixPath(selected).name


def parse_document(
    source: Path | bytes,
    *,
    db: FinreportDB,
    paths: FinreportPaths,
    ticker: str = "",
    market: str = "",
    fiscal_period: str = "",
    report_type: str = "annual",
    source_url: str | None = None,
    force: bool = False,
    online: bool = False,
    llm_route: bool = False,
    llm_config: Any | None = None,
    rebuild_read_cache: bool = True,
) -> dict[str, Any]:
    """解析单份财报并原子写入唯一数据库。"""
    raw, source_path = _source_bytes(source)
    file_hash = hashlib.sha256(raw).hexdigest()
    doc_id = f"doc_{file_hash[:16]}"
    existing = db.get_document(doc_id)
    if existing and existing.get("parser_version") == PARSER_VERSION and not force:
        db.update_document_metadata(
            doc_id,
            ticker=ticker,
            market=market,
            fiscal_period=fiscal_period,
            report_type=report_type,
            source_url=source_url,
        )
        artifact_count = (
            len(db.list_units(doc_id))
            + len(db.list_facts(doc_id))
            + len(db.get_statement_views(doc_id))
        )
        return {
            "doc_id": doc_id,
            "document_id": doc_id,
            "source_format": existing.get("source_format", ""),
            "artifact_count": artifact_count,
            "execution_status": "SUCCESS",
            "cached": True,
        }

    fmt = _detect(raw, source_path)
    archive_uri: str | None = None
    original_name = source_path.name if source_path else "document"
    if fmt == "zip":
        archive_uri = _save_raw(paths, doc_id, raw, source_path, "zip")
        raw, entry_name = _zip_main(raw)
        source_path = Path(entry_name)
        fmt = _detect(raw, source_path)
    storage_uri = _save_raw(paths, doc_id, raw, source_path, fmt)
    effective_path = paths.store / storage_uri
    units: list[dict[str, Any]] = []
    facts: list[dict[str, Any]] = []
    views: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    toc: list[dict[str, Any]] = []
    page_digits: dict[str, list[str]] = {}

    if fmt == "pdf":
        vlm = VlmOcrConfig.from_env()
        vlm.mode = "auto"  # 仅查本地缓存；不发起远程请求
        parsed = parse_pdf(effective_path, paths=paths, file_hash=file_hash, vlm=vlm)
        units = parsed["units"]
        toc = parsed["toc"]
        diagnostics = parsed["diagnostics"]
        page_digits = parsed["page_digits"]
    else:
        parsed = parse_html(raw)
        units = parsed["units"]
        diagnostics = parsed["diagnostics"]
        if fmt in {"inline_xbrl", "xbrl"}:
            xbrl = parse_xbrl(
                effective_path,
                raw,
                paths=paths,
                online=online,
                llm_route=llm_route,
                llm_config=llm_config,
            )
            facts = xbrl["facts"]
            views = xbrl["views"]
            diagnostics.extend(xbrl["diagnostics"])

    quality = build_quality(
        diagnostics,
        page_digits=page_digits,
        units=units,
        raw=raw if facts else None,
        facts=facts or None,
    )
    doc = {
        "doc_id": doc_id,
        "file_hash": file_hash,
        "filename": original_name,
        "source_format": fmt,
        "market": market or "",
        "ticker": ticker or "",
        "fiscal_period": fiscal_period or "",
        "report_type": report_type or "annual",
        "source_url": source_url,
        "storage_uri": storage_uri,
        "byte_size": len(raw),
        "parser_version": PARSER_VERSION,
        "status": "SUCCESS",
        "quality_status": quality["status"],
        "quality_json": quality,
        "toc_json": toc,
    }
    db.replace_parsed_content(doc, units, facts=facts, views=views)
    if rebuild_read_cache:
        build_note_map(db, doc_id)
        build_compact_statements(db, doc_id)
    compact_estimate = sum(int(unit.get("est_tokens") or 0) for unit in units)
    return {
        "doc_id": doc_id,
        "document_id": doc_id,
        "source_format": fmt,
        "archive_uri": archive_uri,
        "artifact_count": len(units) + len(facts) + len(views),
        "execution_status": "SUCCESS",
        "cached": False,
        "quality_status": quality["status"],
        "units": len(units),
        "facts": len(facts),
        "views": len(views),
        "est_tokens": compact_estimate,
        "raw_est_tokens": estimate_tokens(raw.decode("utf-8", "ignore"))
        if fmt != "pdf"
        else compact_estimate,
        "contract_version": _CONTRACT_VERSION,
        "parser_version": PARSER_VERSION,
    }


__all__ = ["PARSER_VERSION", "parse_document"]
