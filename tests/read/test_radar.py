from __future__ import annotations

from finreport.read.radar import analyze_radar
from finreport.read.statements import StatementLine

# Task 4 纯数学雷达：银行场景、零比率、缺数不伪造同比。


def _line(label: str, current: float, prior: float, *, statement: str = "income") -> StatementLine:
    """构造两期行。"""
    return StatementLine(
        statement, label, values={"2025": current, "2024": prior}, refs={"2025": "f1"}
    )


def test_bank_radar_without_semantic_ratio() -> None:
    """银行无存货/毛利科目也能发现信用减值与非息收入异动。"""
    lines = [
        _line("净利息收入", 100, 95),
        _line("信用减值损失", 80, 20),
        _line("非息收入", 60, 10),
        _line("贷款总额", 1000, 980),
    ]
    report = analyze_radar("doc_bank", lines, material_ratio=0.02)
    labels = {alert.label for alert in report.alerts}
    assert "信用减值损失" in labels and "非息收入" in labels
    assert report.ratios == []
    rendered = str(report.to_dict())
    assert "净利率" not in rendered and "毛利率" not in rendered


def test_missing_and_single_period_do_not_fabricate() -> None:
    """缺数或单期表不抛异常、不生成同比。"""
    lines = [
        StatementLine("income", "收入", values={"2025": 100}),
        StatementLine("income", "成本", values={}),
    ]
    report = analyze_radar("doc_empty", lines)
    assert report.alerts == []
    assert report.metrics["income"]["row_count"] == 2


__all__: list[str] = []
