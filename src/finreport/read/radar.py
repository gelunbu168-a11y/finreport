from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from .statements import StatementLine

# 100% 行业无关纯数学异动扫描；任何财务比率均由分析 Agent 用 Python 现场核算。

_TOTAL_RE = re.compile(
    r"资产总计|资产总额|资产合计|负债和所有者权益总计|totalassets|totalliabilitiesandstockholders",
    re.I,
)
_STATEMENTS = ("income", "balance", "cashflow")


@dataclass
class RadarAlert:
    """一条纯数学异动告警。"""

    code: str
    severity: str
    concept: str
    period_key: str
    current_value: str
    prior_value: str
    change_pct: str
    message: str
    source_ref: str
    statement: str
    label: str
    share_of_base: float
    note_ref: str | None
    suggested_cmd: str

    def to_dict(self) -> dict[str, Any]:
        """转 JSON。"""
        return asdict(self)


@dataclass
class RadarReport:
    """雷达结果。"""

    doc_id: str
    periods: list[str]
    currency: str
    metrics: dict[str, dict[str, Any]]
    ratios: list[dict[str, Any]]
    alerts: list[RadarAlert]
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """转 JSON。"""
        return asdict(self)


def _fmt(value: float | None) -> str:
    """数值展示。"""
    return "N/A" if value is None else f"{value:,.0f}" if value == int(value) else f"{value:,.2f}"


def _pct(value: float) -> str:
    """同比展示。"""
    return f"{int(value * 10) / 10:+.1f}%"


def _keyword(label: str) -> str:
    """生成完整词边界检索词。"""
    text = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", " ", label).strip()
    return text[:10] if re.search(r"[\u4e00-\u9fff]", text) else text[:24]


def _two_periods(line: StatementLine) -> tuple[str, str, float | None, float | None]:
    """取最近两期非空数值。"""
    periods = sorted(
        (key for key, value in line.values.items() if value is not None),
        key=lambda key: tuple(int(n) for n in re.findall(r"\d+", key)) or (0,),
        reverse=True,
    )
    return (
        periods[0] if periods else "",
        periods[1] if len(periods) > 1 else "",
        line.values[periods[0]] if periods else None,
        line.values[periods[1]] if len(periods) > 1 else None,
    )


def analyze_radar(
    doc_id: str,
    lines: Sequence[StatementLine],
    *,
    currency: str = "",
    yoy_threshold: float = 0.20,
    material_ratio: float = 0.03,
    max_alerts: int = 15,
) -> RadarReport:
    """按纯数学规则扫描每张表最近两期异动。"""
    warnings: list[str] = []
    metrics: dict[str, dict[str, Any]] = {}
    alerts: list[RadarAlert] = []
    seen: set[tuple[str, str]] = set()

    for statement in _STATEMENTS:
        group = [line for line in lines if line.statement == statement and not line.abstract]
        numeric = [(_two_periods(line), line) for line in group]
        numeric = [
            (pair, line) for pair, line in numeric if pair[2] is not None and pair[3] is not None
        ]
        base = max((abs(float(pair[2])) for pair, _ in numeric), default=0.0)
        max_line = max(
            (line for _, line in numeric),
            key=lambda line: max(abs(value or 0) for value in line.values.values()),
            default=None,
        )
        metrics[statement] = {
            "row_count": len(group),
            "periods": sorted({key for line in group for key in line.values}, reverse=True),
            "max_abs_label": max_line.label if max_line else "",
            "max_abs_value": base,
            "max_abs_ref": max_line.refs.get(_two_periods(max_line)[0], "") if max_line else "",
        }
        if base == 0:
            warnings.append(f"{statement}: 缺少可用基准体量，金额门槛检查已跳过")

        ranked: list[tuple[float, RadarAlert]] = []
        for (current_period, _prior_period, current, prior), line in numeric:
            key = (statement, line.label)
            if key in seen:
                continue
            now, before = float(current), float(prior)
            delta = abs(now - before)
            share = max(abs(now), abs(before)) / base if base else 0.0
            delta_share = delta / base if base else 0.0
            yoy = (now - before) / abs(before) * 100 if before else None
            codes: list[str] = []
            reasons: list[str] = []
            if (
                before != 0
                and yoy is not None
                and abs(yoy) / 100 >= yoy_threshold
                and share >= material_ratio
            ):
                codes.append("YOY_SWING")
                reasons.append(f"同比波动 {_pct(yoy)}")
            if (now > 0 > before or now < 0 < before) and share >= material_ratio * 0.5:
                codes.append("SIGN_FLIP")
                reasons.append("盈亏符号反转")
            if delta_share >= 0.08:
                codes.append("LARGE_DELTA")
                reasons.append(f"绝对变动占基准 {delta_share:.1%}")
            if not codes or (_TOTAL_RE.search(line.label) and abs(now) == base):
                continue
            severity = "high" if "SIGN_FLIP" in codes or delta_share >= 0.10 else "medium"
            note_ref = line.note_ref
            suggested = (
                f"finreport read note {doc_id} {note_ref}"
                if note_ref
                else f'finreport read search {doc_id} "{_keyword(line.label)}"'
            )
            alert = RadarAlert(
                code="+".join(codes),
                severity=severity,
                concept=line.concept,
                period_key=current_period,
                current_value=_fmt(now),
                prior_value=_fmt(before),
                change_pct=_pct(yoy) if yoy is not None else "N/A",
                message="；".join(reasons),
                source_ref=line.refs.get(current_period, ""),
                statement=statement,
                label=line.label,
                share_of_base=share,
                note_ref=note_ref,
                suggested_cmd=suggested,
            )
            seen.add(key)
            ranked.append((delta_share, alert))

        ranked.sort(key=lambda item: (item[1].severity != "high", -item[0]))
        alerts.extend(alert for _, alert in ranked[:max_alerts])

    periods = sorted({alert.period_key for alert in alerts}, reverse=True)
    return RadarReport(doc_id, periods, currency, metrics, [], alerts, warnings)


__all__ = ["RadarAlert", "RadarReport", "analyze_radar"]
