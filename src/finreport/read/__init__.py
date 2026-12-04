from __future__ import annotations

from .brief import BriefSummary, build_brief
from .compare import CompareResult, compare_filings
from .drill import DrillResult, read_note, read_pages, search_filing
from .note_map import build_note_map, resolve_note
from .radar import RadarAlert, RadarReport, analyze_radar
from .statements import CompactStatementsResult, StatementLine, build_compact_statements, trace_ref

# 精简 read 子包：全部直连 finreport.db，零重复 store/models。

__all__ = [
    "BriefSummary",
    "CompactStatementsResult",
    "CompareResult",
    "DrillResult",
    "RadarAlert",
    "RadarReport",
    "StatementLine",
    "analyze_radar",
    "build_brief",
    "build_compact_statements",
    "build_note_map",
    "compare_filings",
    "read_note",
    "read_pages",
    "resolve_note",
    "search_filing",
    "trace_ref",
]
