from __future__ import annotations

from pathlib import Path
from typing import Any

from finreport.db import FinreportDB
from finreport.parse import xbrl as xbrl_module
from finreport.parse.parser import parse_document
from finreport.parse.quality import xbrl_verify
from finreport.parse.xbrl import (
    _build_views,
    _classify_role,
    _concept_label,
    _fact_offsets,
    _role_period_type,
)
from finreport.paths import FinreportPaths
from finreport.read import statements as statements_module

# Task 3 XBRL：字节溯源、三表角色识别、原文一致性校验与入库。


def test_fact_offset_and_role() -> None:
    """expat 精确记录事实字节偏移；权益/附注角色被排除。"""
    raw = (
        b'<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"><body>'
        b'<ix:nonFraction id="f1">100</ix:nonFraction></body></html>'
    )
    offsets, order = _fact_offsets(raw)
    assert "f1" in offsets
    assert raw[offsets["f1"] :].startswith(b"<ix:nonFraction")
    assert order
    assert _classify_role(".../ConsolidatedStatementsOfIncome", set()) == "income_statement"
    assert _classify_role(".../StatementOfStockholdersEquity", set()) is None


def test_xbrl_verify_original_value() -> None:
    """数值事实在原文 offset 附近可验。"""
    raw = b"prefix unitRef 100 suffix"
    fact = {"fact_id": "f1", "file_offset": raw.index(b"100"), "value_numeric": 100.0}
    assert xbrl_verify(raw, [fact])["status"] == "PASS"


def test_parse_document_html_writes_single_db(tmp_path: Path) -> None:
    """HTML 入库只产生 finreport.db，unit 原子可见。"""
    paths = FinreportPaths(tmp_path / "home")
    db = FinreportDB(paths)
    raw = (
        b"<html><body><p>Revenue</p><table><tr><th>Item</th></tr>"
        b"<tr><td>100</td></tr></table></body></html>"
    )
    result = parse_document(
        raw, db=db, paths=paths, ticker="MSFT", market="US", fiscal_period="FY2025"
    )
    assert result["doc_id"].startswith("doc_")
    assert db.list_units(result["doc_id"])
    assert (paths.store / "finreport.db").exists()
    assert not (paths.store / "blobs").exists()


class _QName:
    """测试用 qname。"""

    def __init__(self, local: str) -> None:
        self.localName = local

    def __str__(self) -> str:
        return f"us-gaap:{self.localName}"


class _Concept:
    """测试用 Arelle concept。"""

    def __init__(self, local: str, label: str) -> None:
        self.qname = _QName(local)
        self._label = label
        self.isAbstract = False

    def label(self, *_args: Any, **_kwargs: Any) -> str:
        """返回标准标签。"""
        return self._label


class _Rel:
    """测试用 Presentation 关系。"""

    def __init__(self, parent: _Concept, child: _Concept, order: float) -> None:
        self.linkrole = "http://example.com/StatementOfIncome"
        self.fromModelObject = parent
        self.toModelObject = child
        self.order = order


class _RelSet:
    """测试用关系集合。"""

    def __init__(self, rels: list[_Rel]) -> None:
        self.modelRelationships = rels


class _Model:
    """测试用模型。"""

    def __init__(self, rels: list[_Rel]) -> None:
        self._rels = _RelSet(rels)

    def relationshipSet(self, _arcrole: Any) -> _RelSet:
        """返回关系集合。"""
        return self._rels


def test_concept_label_calls_method() -> None:
    """label 方法被调用；方法对象字符串永不进入输出。"""
    assert _concept_label(_Concept("Revenue", "Revenue"), "x:Revenue") == "Revenue"
    assert "bound method" not in _concept_label(object(), "x:Revenue")


def test_presentation_income_excludes_balance_and_notes() -> None:
    """有 Presentation Linkbase 时利润表不混入留存收益或附注。"""
    root = _Concept("IncomeStatement", "Income Statement")
    revenue = _Concept("Revenues", "Revenue")
    retained = _Concept("RetainedEarningsAccumulatedDeficit", "Retained Earnings")
    note = _Concept("NotesPayable", "Note")
    model = _Model(
        [
            _Rel(root, note, 1),
            _Rel(root, revenue, 2),
            _Rel(root, retained, 3),
        ]
    )
    views, _warnings = _build_views(model, [])
    income = next(view for view in views if view["statement"] == "income_statement")
    labels = [row["label"] for row in income["rows"]]
    assert labels == ["Revenue"]
    assert "Retained Earnings" not in labels
    assert "Note" not in labels


def test_equity_role_excluded_and_balance_role_accepted() -> None:
    """KO 股东权益表被排除；真实资产负债表保留。"""
    equity = ".../CONSOLIDATEDSTATEMENTSOFSHAREOWNERSEQUITY"
    balance = ".../CONSOLIDATEDBALANCESHEETS"
    assert _classify_role(equity, {"stockholdersequity"}) is None
    assert _classify_role(balance, {"assets", "liabilities"}) == "balance_sheet"


def test_role_period_type_requires_expected_timing() -> None:
    """期间类型按事实占比判定，权益表 duration 事实不能冒充资产负债表。"""
    instant = {"us-gaap:Assets": [{"period": {"instant": "2025-12-31"}}]}
    duration = {
        "us-gaap:StockholdersEquity": [{"period": {"start": "2025-01-01", "end": "2025-12-31"}}]
    }
    assert _role_period_type("balance_sheet", {"us-gaap:Assets"}, instant) == "instant"
    assert (
        _role_period_type("balance_sheet", {"us-gaap:StockholdersEquity"}, duration) == "duration"
    )


def test_no_derived_cost_helpers_remain() -> None:
    """推导补丁已彻底删除，不存在伪造销售成本入口。"""
    assert not hasattr(xbrl_module, "_inject_derived_cost")
    assert not hasattr(statements_module, "_with_derived_cost")


__all__: list[str] = []
