from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .paths import FinreportPaths
from .text_norm import estimate_tokens, tokenize_for_fts

# v2.0 唯一 SQLite 数据库：7 张表，所有解析与读取状态单库原子落盘。

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY, file_hash TEXT UNIQUE NOT NULL, filename TEXT NOT NULL,
    source_format TEXT NOT NULL, market TEXT NOT NULL DEFAULT '', ticker TEXT NOT NULL DEFAULT '',
    fiscal_period TEXT NOT NULL DEFAULT '', report_type TEXT NOT NULL DEFAULT 'annual',
    source_url TEXT, storage_uri TEXT NOT NULL, byte_size INTEGER NOT NULL,
    parser_version TEXT NOT NULL, status TEXT NOT NULL, quality_status TEXT NOT NULL,
    quality_json TEXT NOT NULL, toc_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS units (
    doc_id TEXT NOT NULL, unit_index INTEGER NOT NULL, unit_kind TEXT NOT NULL,
    page_number INTEGER, dom_path TEXT, data_source TEXT NOT NULL,
    is_ocr_placeholder INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL,
    tables_json TEXT NOT NULL DEFAULT '[]', est_tokens INTEGER NOT NULL,
    PRIMARY KEY(doc_id, unit_index)
);
CREATE VIRTUAL TABLE IF NOT EXISTS units_fts USING fts5(
    doc_id UNINDEXED, unit_index UNINDEXED, page_number UNINDEXED, body_tokens
);
CREATE TABLE IF NOT EXISTS xbrl_facts (
    doc_id TEXT NOT NULL, fact_id TEXT NOT NULL, concept TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '', value_raw TEXT, value_numeric REAL, unit TEXT,
    period_key TEXT, period_start TEXT, period_end TEXT, instant TEXT, context_id TEXT,
    dimensions_json TEXT NOT NULL DEFAULT '[]', file_offset INTEGER, dom_path TEXT,
    is_nil INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(doc_id, fact_id)
);
CREATE TABLE IF NOT EXISTS statement_views (
    doc_id TEXT NOT NULL, statement TEXT NOT NULL, role TEXT NOT NULL, title TEXT NOT NULL,
    rows_json TEXT NOT NULL, PRIMARY KEY(doc_id, statement)
);
CREATE TABLE IF NOT EXISTS notes (
    doc_id TEXT NOT NULL, note_id TEXT NOT NULL, title TEXT NOT NULL, level INTEGER NOT NULL,
    kind TEXT NOT NULL, page_start INTEGER, page_end INTEGER, unit_start INTEGER NOT NULL,
    unit_end INTEGER NOT NULL,     est_tokens INTEGER NOT NULL,
    ocr_pages_json TEXT NOT NULL DEFAULT '[]', ocr_status TEXT NOT NULL DEFAULT 'ready',
    category TEXT NOT NULL DEFAULT 'other', importance TEXT NOT NULL DEFAULT 'medium',
    summary TEXT NOT NULL DEFAULT '', source TEXT NOT NULL, PRIMARY KEY(doc_id, note_id)

);
CREATE TABLE IF NOT EXISTS refs (
    doc_id TEXT NOT NULL, short_id TEXT NOT NULL, fact_id TEXT, concept TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '', value_raw TEXT, unit TEXT, context_id TEXT, period_key TEXT,
    file_offset INTEGER, dom_path TEXT, page_number INTEGER,
    data_source TEXT NOT NULL DEFAULT '', extra_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(doc_id, short_id)
);
CREATE INDEX IF NOT EXISTS idx_units_page ON units(doc_id, page_number);
"""
_DOC_COLUMNS = (
    "doc_id",
    "file_hash",
    "filename",
    "source_format",
    "market",
    "ticker",
    "fiscal_period",
    "report_type",
    "source_url",
    "storage_uri",
    "byte_size",
    "parser_version",
    "status",
    "quality_status",
    "quality_json",
    "toc_json",
    "created_at",
    "updated_at",
)
_UNIT_COLUMNS = (
    "doc_id",
    "unit_index",
    "unit_kind",
    "page_number",
    "dom_path",
    "data_source",
    "is_ocr_placeholder",
    "text",
    "tables_json",
    "est_tokens",
)
_NOTE_COLUMNS = (
    "doc_id",
    "note_id",
    "title",
    "level",
    "kind",
    "page_start",
    "page_end",
    "unit_start",
    "unit_end",
    "est_tokens",
    "ocr_pages_json",
    "ocr_status",
    "category",
    "importance",
    "summary",
    "source",
)
_REF_COLUMNS = (
    "doc_id",
    "short_id",
    "fact_id",
    "concept",
    "label",
    "value_raw",
    "unit",
    "context_id",
    "period_key",
    "file_offset",
    "dom_path",
    "page_number",
    "data_source",
    "extra_json",
)
_FACT_COLUMNS = (
    "doc_id",
    "fact_id",
    "concept",
    "label",
    "value_raw",
    "value_numeric",
    "unit",
    "period_key",
    "period_start",
    "period_end",
    "instant",
    "context_id",
    "dimensions_json",
    "file_offset",
    "dom_path",
    "is_nil",
)
_VIEW_COLUMNS = ("doc_id", "statement", "role", "title", "rows_json")
_JSON_FIELDS = {
    "quality_json",
    "toc_json",
    "tables_json",
    "dimensions_json",
    "rows_json",
    "ocr_pages_json",
    "extra_json",
}


def _now() -> str:
    """UTC 秒级时间戳。"""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _dumps(value: Any) -> str:
    """稳定 JSON 序列化。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _serialize_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """把文档 JSON 字段序列化为 SQLite 字符串。"""
    result = dict(doc)
    for key in ("quality_json", "toc_json"):
        if key in result and not isinstance(result[key], str):
            result[key] = _dumps(result[key])
    return result


class FinreportDB:
    """单库事务性 CRUD 与 FTS5 检索。"""

    def __init__(self, paths: FinreportPaths | Path) -> None:
        self.paths = paths if isinstance(paths, FinreportPaths) else FinreportPaths(paths)
        self.db_path = self.paths.db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        bootstrap = sqlite3.connect(str(self.db_path), timeout=30.0)
        try:
            bootstrap.execute("PRAGMA journal_mode=WAL")
        finally:
            bootstrap.close()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            self._migrate_notes(conn)

    @staticmethod
    def _migrate_notes(conn: sqlite3.Connection) -> None:
        """旧库幂等补齐 notes 语义字段。"""
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(notes)")}
        additions = {
            "category": "TEXT NOT NULL DEFAULT 'other'",
            "importance": "TEXT NOT NULL DEFAULT 'medium'",
            "summary": "TEXT NOT NULL DEFAULT ''",
        }
        for name, definition in additions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE notes ADD COLUMN {name} {definition}")

    @contextmanager
    def _connect(self):  # type: ignore[no-untyped-def]
        """打开连接并设置 busy_timeout（WAL 为库级状态，初始化时设置一次）。"""
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _decode(row: sqlite3.Row | None) -> dict[str, Any] | None:
        """把 JSON 字段还原为对象。"""
        if row is None:
            return None
        data = dict(row)
        for key in list(data):
            if key in _JSON_FIELDS and isinstance(data[key], str):
                try:
                    data[key] = json.loads(data[key])
                except json.JSONDecodeError:
                    data[key] = None
        return data

    def upsert_document(self, doc: dict[str, Any]) -> None:
        """插入或更新文档登记行。"""
        now = _now()
        values = {
            "market": "",
            "ticker": "",
            "fiscal_period": "",
            "report_type": "annual",
            "source_url": None,
            "parser_version": "1.0.6",
            "created_at": now,
            "updated_at": now,
            "quality_json": "{}",
            "toc_json": "[]",
            "status": "SUCCESS",
            "quality_status": "PASS",
            **_serialize_doc(doc),
        }
        columns = ",".join(_DOC_COLUMNS)
        updates = ",".join(f"{name}=excluded.{name}" for name in _DOC_COLUMNS if name != "doc_id")
        placeholders = ",".join("?" for _ in _DOC_COLUMNS)
        with self._connect() as conn:
            conn.execute(
                f"INSERT INTO documents({columns}) VALUES({placeholders}) "
                f"ON CONFLICT(doc_id) DO UPDATE SET {updates}",
                [values.get(name) for name in _DOC_COLUMNS],
            )

    def update_document_metadata(
        self,
        doc_id: str,
        *,
        ticker: str = "",
        market: str = "",
        fiscal_period: str = "",
        report_type: str | None = None,
        source_url: str | None = None,
    ) -> None:
        """仅补写检索元数据，不触碰解析产物、创建时间与质量结果。"""
        with self._connect() as conn:
            current = conn.execute(
                "SELECT ticker, market, fiscal_period, report_type, source_url "
                "FROM documents WHERE doc_id=?",
                (doc_id,),
            ).fetchone()
            if current is None:
                return
            conn.execute(
                "UPDATE documents SET ticker=?, market=?, fiscal_period=?, report_type=?, "
                "source_url=?, updated_at=? WHERE doc_id=?",
                (
                    ticker or current[0] or "",
                    market or current[1] or "",
                    fiscal_period or current[2] or "",
                    report_type or current[3] or "annual",
                    source_url or current[4],
                    _now(),
                    doc_id,
                ),
            )

    def get_document(self, doc_id: str) -> dict[str, Any] | None:
        """按 doc_id 读取文档。"""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
        return self._decode(row)

    def list_documents(
        self, *, ticker: str | None = None, market: str | None = None
    ) -> list[dict[str, Any]]:
        """列出文档，可按 ticker / 市场过滤。"""
        sql, params = "SELECT * FROM documents WHERE 1=1", []
        if ticker:
            sql += " AND ticker=?"
            params.append(ticker)
        if market:
            sql += " AND market=?"
            params.append(market)
        sql += " ORDER BY updated_at DESC"
        with self._connect() as conn:
            return [self._decode(row) for row in conn.execute(sql, params)]  # type: ignore[misc]

    def resolve_doc_id(self, target: str, *, period: str | None = None) -> str:
        """doc_xxx 直通；否则按 ticker + period 解析最新 doc_id。"""
        if target.startswith("doc_"):
            return target
        sql = "SELECT doc_id FROM documents WHERE ticker=?"
        params: list[str] = [target]
        if period:
            sql += " AND fiscal_period=?"
            params.append(period)
        sql += " ORDER BY updated_at DESC, doc_id DESC LIMIT 1"
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
        if row is None:
            raise KeyError(f"未找到 ticker={target!r} period={period!r} 对应文档")
        return str(row["doc_id"])

    def resolve_doc_id_by_year(self, target: str, year: int | str) -> str:
        """按 ticker + 财年解析 doc_id：精确 FY{year} 优先，其次同年年报变体（FY2024_10K 等），
        最后才接受同年的季度/半年变体（FY2024_Q1、FY2024H1）。"""
        prefix = f"FY{year}"
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT doc_id, fiscal_period FROM documents"
                " WHERE ticker=? AND (fiscal_period=? OR fiscal_period LIKE ?)"
                " ORDER BY updated_at DESC, doc_id DESC",
                (target, prefix, f"{prefix}%"),
            ).fetchall()
        candidates = [
            (doc_id, str(period))
            for doc_id, period in rows
            if period == prefix or not str(period)[len(prefix) : len(prefix) + 1].isdigit()
        ]
        if not candidates:
            raise KeyError(f"未找到 ticker={target!r} 财年={year!r} 对应文档")

        def rank(item: tuple[str, str]) -> tuple[int, int]:
            period = item[1]
            tail = period[len(prefix) :]
            return (period != prefix, 1 if re.search(r"[QH]\d", tail) else 0)

        return sorted(candidates, key=rank)[0][0]

    def replace_parsed_content(
        self,
        doc: dict[str, Any],
        units: Sequence[dict[str, Any]],
        *,
        facts: Sequence[dict[str, Any]] = (),
        views: Sequence[dict[str, Any]] = (),
    ) -> None:
        """一次事务原子写入文档、units、FTS、facts 与三表视图。"""
        doc_id = str(doc["doc_id"])
        now = _now()
        doc_values = {
            "market": "",
            "ticker": "",
            "fiscal_period": "",
            "report_type": "annual",
            "source_url": None,
            "parser_version": "1.0.6",
            "quality_json": "{}",
            "toc_json": "[]",
            "status": "SUCCESS",
            "quality_status": "PASS",
            "created_at": now,
            "updated_at": now,
            **_serialize_doc(doc),
        }
        with self._connect() as conn:
            conn.execute(
                f"INSERT OR REPLACE INTO documents({','.join(_DOC_COLUMNS)}) "
                f"VALUES({','.join('?' for _ in _DOC_COLUMNS)})",
                [doc_values.get(name) for name in _DOC_COLUMNS],
            )
            for table in ("units", "units_fts", "xbrl_facts", "statement_views", "notes", "refs"):
                conn.execute(f"DELETE FROM {table} WHERE doc_id=?", (doc_id,))
            unit_rows: list[list[Any]] = []
            fts_rows: list[list[Any]] = []
            for unit in units:
                row = {**unit, "doc_id": doc_id}
                row["tables_json"] = _dumps(row.get("tables_json") or [])
                if "est_tokens" not in row:
                    row["est_tokens"] = estimate_tokens(str(row.get("text") or ""))
                unit_rows.append([row.get(name) for name in _UNIT_COLUMNS])
                fts_rows.append(
                    [
                        doc_id,
                        row.get("unit_index"),
                        row.get("page_number"),
                        tokenize_for_fts(str(row.get("text") or "")),
                    ]
                )
            if unit_rows:
                conn.executemany(
                    f"INSERT INTO units({','.join(_UNIT_COLUMNS)}) "
                    f"VALUES({','.join('?' for _ in _UNIT_COLUMNS)})",
                    unit_rows,
                )
                conn.executemany(
                    "INSERT INTO units_fts(doc_id,unit_index,page_number,body_tokens) "
                    "VALUES(?,?,?,?)",
                    fts_rows,
                )
            fact_rows: list[list[Any]] = []
            for fact in facts:
                row = {**fact, "doc_id": doc_id}
                row["dimensions_json"] = _dumps(row.get("dimensions_json") or [])
                fact_rows.append([row.get(name) for name in _FACT_COLUMNS])
            if fact_rows:
                conn.executemany(
                    f"INSERT OR REPLACE INTO xbrl_facts({','.join(_FACT_COLUMNS)}) "
                    f"VALUES({','.join('?' for _ in _FACT_COLUMNS)})",
                    fact_rows,
                )
            view_rows: list[list[Any]] = []
            for view in views:
                row = {**view, "doc_id": doc_id}
                row["rows_json"] = _dumps(row.get("rows") or row.get("rows_json") or [])
                view_rows.append([row.get(name) for name in _VIEW_COLUMNS])
            if view_rows:
                conn.executemany(
                    f"INSERT OR REPLACE INTO statement_views({','.join(_VIEW_COLUMNS)}) "
                    f"VALUES({','.join('?' for _ in _VIEW_COLUMNS)})",
                    view_rows,
                )

    def update_unit_after_vlm(
        self,
        doc_id: str,
        unit_index: int,
        text: str,
        tables_json: Any,
        data_source: str = "vlm_ocr",
    ) -> None:
        """VLM 补读后同步回写 units 与 units_fts。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT page_number FROM units WHERE doc_id=? AND unit_index=?",
                (doc_id, unit_index),
            ).fetchone()
            if row is None:
                raise KeyError(f"unit 不存在: {doc_id}:{unit_index}")
            conn.execute(
                "UPDATE units SET text=?,tables_json=?,data_source=?,"
                "is_ocr_placeholder=0,est_tokens=? WHERE doc_id=? AND unit_index=?",
                (
                    text,
                    _dumps(tables_json or []),
                    data_source,
                    estimate_tokens(text),
                    doc_id,
                    unit_index,
                ),
            )
            conn.execute(
                "DELETE FROM units_fts WHERE doc_id=? AND unit_index=?", (doc_id, unit_index)
            )
            conn.execute(
                "INSERT INTO units_fts(doc_id,unit_index,page_number,body_tokens) VALUES(?,?,?,?)",
                (doc_id, unit_index, row["page_number"], tokenize_for_fts(text)),
            )

    def list_units(self, doc_id: str) -> list[dict[str, Any]]:
        """列出全部 unit。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM units WHERE doc_id=? ORDER BY unit_index", (doc_id,)
            ).fetchall()
        return [self._decode(row) for row in rows]  # type: ignore[misc]

    def get_units_by_pages(self, doc_id: str, pages: Sequence[int]) -> list[dict[str, Any]]:
        """按页码取 unit。"""
        if not pages:
            return []
        marks = ",".join("?" for _ in pages)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM units WHERE doc_id=? AND page_number IN ({marks}) "
                "ORDER BY page_number,unit_index",
                [doc_id, *pages],
            ).fetchall()
        return [self._decode(row) for row in rows]  # type: ignore[misc]

    def get_units_range(self, doc_id: str, start: int, end: int) -> list[dict[str, Any]]:
        """按 unit_index 闭区间取 unit。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM units WHERE doc_id=? AND unit_index BETWEEN ? AND ? "
                "ORDER BY unit_index",
                (doc_id, start, end),
            ).fetchall()
        return [self._decode(row) for row in rows]  # type: ignore[misc]

    def search_fts(self, doc_id: str, query: str, top_k: int = 8) -> list[dict[str, Any]]:
        """繁简通用 FTS5 检索。"""
        terms = tokenize_for_fts(query).split()
        if not terms:
            return []
        match = " ".join(f'"{term}"' for term in terms)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT u.*, bm25(units_fts) AS score FROM units_fts JOIN units u "
                "ON u.doc_id=units_fts.doc_id AND u.unit_index=units_fts.unit_index "
                "WHERE units_fts MATCH ? AND units_fts.doc_id=? ORDER BY score LIMIT ?",
                (match, doc_id, top_k),
            ).fetchall()
        return [self._decode(row) for row in rows]  # type: ignore[misc]

    def _replace(
        self, table: str, columns: tuple[str, ...], doc_id: str, rows: Iterable[dict[str, Any]]
    ) -> None:
        """通用事务替换某张表的文档数据。"""
        with self._connect() as conn:
            conn.execute(f"DELETE FROM {table} WHERE doc_id=?", (doc_id,))
            for row in rows:
                item = {**row, "doc_id": doc_id}
                for key in list(item):
                    if key in _JSON_FIELDS and not isinstance(item[key], str):
                        item[key] = _dumps(item[key])
                conn.execute(
                    f"INSERT OR REPLACE INTO {table}({','.join(columns)}) "
                    f"VALUES({','.join('?' for _ in columns)})",
                    [item.get(name) for name in columns],
                )

    def replace_notes(self, doc_id: str, notes: Sequence[dict[str, Any]]) -> None:
        """原子替换附注地图，并补齐语义字段默认值。"""
        rows = [
            {"category": "other", "importance": "medium", "summary": "", **note} for note in notes
        ]
        self._replace("notes", _NOTE_COLUMNS, doc_id, rows)

    def list_notes(
        self,
        doc_id: str,
        *,
        importance: str | None = None,
        category: str | None = None,
        only_notes: bool = False,
    ) -> list[dict[str, Any]]:
        """按 unit_start 顺序列出附注，可按语义分类与重要性过滤。"""
        sql = "SELECT * FROM notes WHERE doc_id=?"
        params: list[Any] = [doc_id]
        if category:
            sql += " AND category=?"
            params.append(category)
        if only_notes:
            sql += " AND kind='note'"
        levels = {
            "high": {"high"},
            "medium": {"high", "medium"},
            "low": {"high", "medium", "low"},
            "boilerplate": {"boilerplate"},
        }.get(str(importance or ""))
        if levels:
            sql += f" AND importance IN ({','.join('?' for _ in levels)})"
            params.extend(sorted(levels))
        sql += " ORDER BY unit_start,note_id"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._decode(row) for row in rows]  # type: ignore[misc]

    def replace_refs(self, doc_id: str, refs: Sequence[dict[str, Any]]) -> None:
        """原子替换短引用。"""
        self._replace("refs", _REF_COLUMNS, doc_id, refs)

    def get_ref(self, doc_id: str, short_id: str) -> dict[str, Any] | None:
        """精确反查短引用。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM refs WHERE doc_id=? AND short_id=?", (doc_id, short_id)
            ).fetchone()
        return self._decode(row)

    def list_refs(self, doc_id: str) -> list[dict[str, Any]]:
        """列出全部短引用。"""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM refs WHERE doc_id=?", (doc_id,)).fetchall()
        return [self._decode(row) for row in rows]  # type: ignore[misc]

    def list_facts(self, doc_id: str) -> list[dict[str, Any]]:
        """列出全部 XBRL facts。"""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM xbrl_facts WHERE doc_id=?", (doc_id,)).fetchall()
        return [self._decode(row) for row in rows]  # type: ignore[misc]

    def get_statement_views(self, doc_id: str) -> dict[str, Any]:
        """返回三表视图字典。"""
        views: dict[str, Any] = {}
        for row in self._select_views(doc_id):
            views[str(row["statement"])] = row
        return views

    def _select_views(self, doc_id: str) -> list[dict[str, Any]]:
        """内部查询三表视图。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM statement_views WHERE doc_id=?", (doc_id,)
            ).fetchall()
        return [self._decode(row) for row in rows]  # type: ignore[misc]

    def close(self) -> None:
        """连接均为短连接，无需额外状态。"""
        return None


__all__ = ["FinreportDB"]
