from __future__ import annotations

# ruff: noqa: E501 —— 表格与事实映射以可读单行表达为主。
import os
import re
import shutil
import sys
import xml.parsers.expat
from pathlib import Path
from typing import Any

from lxml import html as lxml_html

from .html import _detect_encoding, dom_paths

# XBRL/iXBRL：Arelle 隔离缓存、字节溯源、facts 与 Presentation Linkbase 三表视图。

_STRUCTURAL_NS = {"http://www.xbrl.org/2003/instance", "http://www.xbrl.org/2003/linkbase", "http://www.w3.org/1999/xlink", "http://www.xbrl.org/2006/xbrldi", "http://www.xbrl.org/2005/xbrldt", "http://www.w3.org/2001/XMLSchema", "http://www.w3.org/2001/XMLSchema-instance"}
_STRUCTURAL_LOCAL = {"xbrl", "context", "unit", "entity", "identifier", "period", "instant", "startDate", "endDate", "forever", "scenario", "segment", "measure", "divide", "unitNumerator", "unitDenominator", "schemaRef", "roleRef", "arcroleRef", "linkbase", "footnoteLink", "tuple"}
_EXCLUDE = ("parenthetical", "details", "tables", "disclosure", "policies", "note")
_EQUITY_EXCLUDE = ("equity", "shareowner", "shareholder", "stockholder", "股东权益", "所有者权益", "權益變動")
_CASH = ("cashflow", "cash flow", "cashflows", "现金流量", "現金流量")
_BALANCE = ("balancesheet", "balance sheet", "financialposition", "financial position", "资产负债表", "資產負債表")
_INCOME = ("income", "operations", "profit", "earnings", "loss", "利润", "損益", "损益", "收益")
_ANY_STATEMENT = ("statement", "balancesheet", "financial position", "资产负债表", "利润表", "損益表", "现金流量")
_HINTS = {"cash_flow_statement": ("netcashprovidedbyusedinoperatingactivities",), "balance_sheet": ("assets", "liabilities", "stockholdersequity"), "income_statement": ("netincomeloss", "profitloss", "revenues")}
_ROLE_CANDIDATE_LIMIT = 60

def _fact_offsets(raw: bytes) -> tuple[dict[str, int], list[int]]:
    """expat 记录事实元素起始字节位置。"""
    parser = xml.parsers.expat.ParserCreate(namespace_separator=" ")
    by_id: dict[str, int] = {}
    order: list[int] = []

    def start(name: str, attrs: dict[str, str]) -> None:
        uri, _, local = name.partition(" ")
        if "inlinexbrl" in uri.lower():
            fact = local in {"nonFraction", "nonNumeric", "fraction"}
        elif uri not in _STRUCTURAL_NS:
            fact = local not in _STRUCTURAL_LOCAL
        else:
            fact = False
        if not fact:
            return
        order.append(parser.CurrentByteIndex)
        if attrs.get("id"):
            by_id[attrs["id"]] = parser.CurrentByteIndex

    parser.StartElementHandler = start
    try:
        parser.Parse(raw, True)
    except xml.parsers.expat.ExpatError:
        pass
    return by_id, order

def _element_paths(raw: bytes) -> dict[str, str]:
    """单次 DFS 构建 iXBRL 元素 id → dom_path。"""
    try:
        parser = lxml_html.HTMLParser(encoding=_detect_encoding(raw), recover=True)
        root = lxml_html.fromstring(raw, parser=parser)
    except Exception:  # noqa: BLE001
        return {}
    return {
        element.get("id"): path
        for element, path in dom_paths(root).items()
        if element.get("id") and isinstance(element.tag, str)
    }

def _number(fact: Any) -> float | None:
    """从 Arelle fact 提取数值，排除 bool。"""
    value = getattr(fact, "xValue", None)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(getattr(fact, "value", "") or "").replace(",", ""))
    except (TypeError, ValueError):
        return None

def _concept_label(concept: Any, qname: Any) -> str:
    """调用 Arelle label()，绝不把方法对象字符串化。"""
    from arelle import XbrlConst

    label = ""
    if concept is not None:
        try:
            label = str(concept.label(XbrlConst.standardLabel, fallbackToQname=False) or "")
        except Exception:  # noqa: BLE001
            label = ""
    local = str(getattr(qname, "localName", "") or "")
    fallback = _human_label(local) if local else (str(qname) if qname else "")
    result = label or fallback
    return "" if "bound method" in result else result

def _human_label(local: str) -> str:
    """无标准标签时把 CamelCase 概念转成可读短标签。"""
    words = re.findall(r"[A-Z]+(?=[A-Z][a-z]|[0-9]|$)|[A-Z][a-z0-9]*|[a-z0-9]+", local)
    text = " ".join(words)
    return (text[:1].upper() + text[1:].lower()).strip() if text else local

def _period(context: Any) -> dict[str, str | None]:
    """Arelle context 转稳定期间字典。"""
    if getattr(context, "isInstantPeriod", False):
        instant = getattr(context, "instantDatetime", None)
        return {"instant": instant.isoformat() if instant else None}
    start = getattr(context, "startDatetime", None)
    end = getattr(context, "endDatetime", None)
    return {"start": start.isoformat() if start else None, "end": end.isoformat() if end else None}

def _period_key(period: dict[str, Any]) -> str:
    """期间稳定短键；开区间 end 回退 1 天。"""
    if period.get("instant"):
        return str(period["instant"])[:10]
    end = str(period.get("end") or "")
    if end.endswith("T00:00:00"):
        from datetime import datetime, timedelta

        end = (datetime.fromisoformat(end) - timedelta(days=1)).date().isoformat()
    start = str(period.get("start") or "")
    return f"{start[:10]}~{end[:10]}" if start and end else (end[:10] or start[:10] or "unknown")

def _dimensions(context: Any) -> list[dict[str, Any]]:
    """显式维度成员。"""
    result: list[dict[str, Any]] = []
    for dimension, value in (getattr(context, "qnameDims", None) or {}).items():
        typed = getattr(value, "typedMember", None)
        result.append(
            {
                "dimension": str(dimension),
                "member": None if typed else str(getattr(value, "memberQname", "") or ""),
                "type": "typed" if typed else "explicit",
            }
        )
    return result

def _unit_text(unit: Any) -> str:
    """单位 qname 文本。"""
    try:
        numerator, denominator = unit.measures
    except (AttributeError, TypeError, ValueError):
        return ""
    text = "*".join(str(item) for item in numerator)
    return f"{text}/{'*'.join(str(i) for i in denominator)}" if denominator else text

def _prewarmed_cache_dir() -> Path | None:
    """本机预热的 Arelle taxonomy 缓存目录。"""
    if sys.platform == "darwin":
        candidate = Path.home() / "Library/Caches/Arelle"
    elif os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        candidate = Path(local) / "Arelle/Cache" if local else None
    else:
        base = os.environ.get("XDG_CACHE_HOME")
        candidate = Path(base) / "arelle" if base else Path.home() / ".cache/arelle"
    return candidate if candidate is not None and candidate.is_dir() else None

def _arelle_config_home(paths: Any) -> Path:
    """显式缓存优先；否则复制预热 taxonomy 到隔离缓存。"""
    configured = os.environ.get("DOCPARSE_ARELLE_CACHE")
    cache_dir = Path(configured).expanduser().resolve() if configured else Path(paths.arelle_cache).expanduser().resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    if not configured and not (cache_dir / "cache").exists():
        prewarmed = _prewarmed_cache_dir()
        if prewarmed is not None:
            shutil.copytree(prewarmed, cache_dir / "cache", dirs_exist_ok=True)
    return cache_dir

def _run_arelle(source: Path, paths: Any, *, online: bool) -> tuple[list[Any], str]:
    """在隔离缓存目录内运行 Arelle，返回 models 与 XML 日志。"""
    from arelle.api.Session import Session
    from arelle.logging.handlers.LogToXmlHandler import LogToXmlHandler
    from arelle.RuntimeOptions import RuntimeOptions

    config_home = _arelle_config_home(paths)
    config_home.mkdir(parents=True, exist_ok=True)
    previous = os.environ.get("XDG_CONFIG_HOME")
    os.environ["XDG_CONFIG_HOME"] = str(config_home)
    try:
        options = RuntimeOptions(
            entrypointFile=str(source),
            internetConnectivity="online" if online else "offline",
            keepOpen=True,
            logPropagate=False,
        )
        with Session() as session:
            session.run(options, logHandler=LogToXmlHandler())
            return list(session.get_models()), str(session.get_logs("xml"))
    finally:
        if previous is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = previous

def _classify_role(role: str, concepts: set[str]) -> str | None:
    """Presentation role 归类；真实资产负债表优先，股东权益表一律排除。"""
    text = role.lower()
    if any(token in text for token in _EXCLUDE) or "comprehensive" in text:
        return None
    if any(token in text for token in _BALANCE):
        return "balance_sheet"
    if any(token in text for token in _EQUITY_EXCLUDE):
        return None
    if not any(token in text for token in _ANY_STATEMENT):
        return None
    if any(token in text for token in _CASH):
        return "cash_flow_statement"
    if any(token in text for token in _INCOME):
        return "income_statement"
    for key, hints in _HINTS.items():
        if concepts & set(hints):
            return key
    return None

def _role_period_type(key: str, concepts: set[str], by_concept: dict[str, list[dict[str, Any]]]) -> str:
    """按角色事实的时点/期间占比确认主表语义。"""
    values = [item for concept in concepts for item in by_concept.get(concept, [])]
    if not values:
        return "unknown"
    instants = sum(1 for item in values if item.get("period", {}).get("instant"))
    ratio = instants / len(values)
    if key == "balance_sheet":
        return "instant" if ratio >= 0.5 else "duration"
    return "duration" if ratio < 0.5 else "instant"

def _role_candidates(model: Any, facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把官方 role 浓缩成 LLM 路由候选，不含任何原始数值。"""
    from arelle import XbrlConst

    by_concept: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        if fact.get("dimensions_json"):
            continue
        period = {"start": fact.get("period_start"), "end": fact.get("period_end"), "instant": fact.get("instant")}
        by_concept.setdefault(str(fact.get("concept") or ""), []).append({"period": period})
    rel_set = model.relationshipSet(XbrlConst.parentChild)
    candidates: list[dict[str, Any]] = []
    grouped = _group_roles(rel_set.modelRelationships)
    for role, rels in grouped.items():
        qnames = {str(getattr(getattr(rel, "toModelObject", None), "qname", "")) for rel in rels if getattr(rel, "toModelObject", None) is not None}
        concepts = {name.split(":")[-1].lower() for name in qnames}
        key = _classify_role(role, concepts) or "other"
        candidates.append({
            "id": f"R{len(candidates) + 1}", "role": role, "title": role.rstrip("/").rsplit("/", 1)[-1],
            "rule_key": key,
            "row_count": len(rels), "period_type": _role_period_type(key, qnames, by_concept),
            "sample_concepts": sorted(name.split(":")[-1] for name in qnames)[:10],
        })
    candidates.sort(key=lambda item: (-int(item["row_count"]), str(item["role"])))
    return candidates[:_ROLE_CANDIDATE_LIMIT]

def _group_roles(relationships: Any) -> dict[str, list[Any]]:
    """按 role 聚合 Presentation 关系。"""
    result: dict[str, list[Any]] = {}
    for rel in relationships:
        result.setdefault(str(rel.linkrole), []).append(rel)
    return result

def _build_views(model: Any, facts: list[dict[str, Any]], warnings: list[dict[str, Any]] | None = None, selected_roles: dict[str, str] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """从 Presentation Linkbase 重建三表视图并显式告警。"""
    from arelle import XbrlConst

    warnings = warnings if warnings is not None else []

    by_concept: dict[str, list[dict[str, Any]]] = {}
    seen: dict[str, set[tuple[Any, ...]]] = {}
    for fact in facts:
        if fact.get("dimensions_json"):
            continue
        concept = str(fact["concept"])
        period = {
            "start": fact.get("period_start"),
            "end": fact.get("period_end"),
            "instant": fact.get("instant"),
        }
        identity = (fact.get("value_numeric"), period["start"], period["end"], period["instant"], fact.get("unit"))
        if identity in seen.setdefault(concept, set()):
            continue
        seen[concept].add(identity)
        by_concept.setdefault(concept, []).append(
            {"fact_id": fact["fact_id"], "value": fact.get("value_numeric"), "period": period, "unit": fact.get("unit")}
        )
    rel_set = model.relationshipSet(XbrlConst.parentChild)
    by_role: dict[str, list[Any]] = {}
    for rel in rel_set.modelRelationships:
        by_role.setdefault(str(rel.linkrole), []).append(rel)

    views: list[dict[str, Any]] = []
    for role, relationships in by_role.items():
        qnames = {
            str(getattr(getattr(rel, "toModelObject", None), "qname", ""))
            for rel in relationships
            if getattr(rel, "toModelObject", None) is not None
        }
        concepts = {name.split(":")[-1].lower() for name in qnames}
        key = _classify_role(role, concepts)
        llm_key = next(
            (
                statement
                for statement, selected_role in (selected_roles or {}).items()
                if selected_role == role
            ),
            "",
        )
        if llm_key:
            key = llm_key
        elif key is None:
            continue
        if selected_roles and not llm_key and selected_roles.get(key) and selected_roles[key] != role:
            continue
        period_type = _role_period_type(key, qnames, by_concept)
        expected = "instant" if key == "balance_sheet" else "duration"
        if period_type not in ("unknown", expected):
            warnings.append({"code": "XBRL-ROLE-WARN", "status": "WARNING", "message": f"{key} role {role} 期间类型 {period_type} 不符合 {expected}"})
            continue
        children: dict[Any, list[Any]] = {}
        for rel in relationships:
            parent, child = rel.fromModelObject, rel.toModelObject
            if parent is not None and child is not None:
                children.setdefault(parent, []).append(rel)
        for rels in children.values():
            rels.sort(key=lambda item: float(getattr(item, "order", 0) or 0))
        targets = {rel.toModelObject for rel in relationships}
        rows: list[dict[str, Any]] = []

        def walk(
            concept: Any,
            depth: int,
            stack: set[Any],
            children: dict[Any, list[Any]] = children,
            rows: list[dict[str, Any]] = rows,
            statement_key: str = key,
        ) -> None:
            if concept in stack:
                return
            stack.add(concept)
            for rel in children.get(concept, []):
                child = rel.toModelObject
                local = str(child.qname.localName)
                lower = local.lower()
                if local.endswith(("Table", "Axis", "Domain", "Member", "LineItems")):
                    walk(child, depth, stack)
                    continue
                if statement_key == "income_statement" and any(
                    token in lower for token in ("retainedearnings", "note", "disclosure", "policies")
                ):
                    continue
                rows.append(
                    {
                        "concept": str(child.qname),
                        "local_name": local,
                        "label": _concept_label(child, child.qname),
                        "depth": depth,
                        "abstract": bool(getattr(child, "isAbstract", False)),
                        "values": by_concept.get(str(child.qname), [])[:6],
                    }
                )
                walk(child, depth + 1, stack)
            stack.discard(concept)

        roots = {
            rel.fromModelObject
            for rel in relationships
            if rel.fromModelObject is not None and rel.fromModelObject not in targets
        }
        for parent in roots:
            walk(parent, 0, set())
        if rows:
            views.append(
                {
                    "statement": key,
                    "role": role,
                    "title": role.rstrip("/").rsplit("/", 1)[-1],
                    "rows": rows,
                }
            )
    best: dict[str, dict[str, Any]] = {}
    for view in views:
        current = best.get(view["statement"])
        if current is None or len(view["rows"]) > len(current["rows"]):
            best[view["statement"]] = view
    views = list(best.values())
    existing = {view["statement"] for view in views}
    fallback = [view for view in _fallback_views(facts) if view["statement"] not in existing]
    for view in fallback:
        warnings.append({"code": "XBRL-ROLE-WARN", "status": "WARNING", "message": f"{view['statement']} 未命中官方 Presentation Linkbase，使用 fallback"})
    views.extend(fallback)
    return views, warnings

_FALLBACK_HINTS = {
    "cash_flow_statement": (*_HINTS["cash_flow_statement"], "cashflow", "netcash", "cashandcashequivalents"),
    "balance_sheet": (*_HINTS["balance_sheet"], "asset", "liabilit", "equity", "deposit", "loan", "debtsecurity", "investment"),
    "income_statement": (*_HINTS["income_statement"], "revenue", "expense", "income", "profit", "earning", "sales", "interest", "noninterest", "creditloss", "provision", "fee", "commission"),
}

def _fallback_views(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """关系树不可用时，用事实本身按概念线索重建三表兜底视图。"""
    groups: dict[str, list[dict[str, Any]]] = {key: [] for key in _FALLBACK_HINTS}
    concepts: dict[str, dict[str, Any]] = {}
    for fact in facts:
        concept = str(fact.get("concept") or "")
        if fact.get("dimensions_json") or fact.get("value_numeric") is None or not concept:
            continue
        local = concept.split(":")[-1].lower()
        label = str(fact.get("label") or "") or _human_label(local)
        bucket = concepts.setdefault(
            concept,
            {"concept": concept, "label": label, "abstract": False, "depth": 0, "values": []},
        )
        if len(bucket["values"]) < 6:
            period = {"start": fact.get("period_start"), "end": fact.get("period_end"), "instant": fact.get("instant")}
            bucket["values"].append({"fact_id": fact.get("fact_id"), "value": fact.get("value_numeric"), "period": period, "unit": fact.get("unit")})
        key = next((name for name, hints in _FALLBACK_HINTS.items() if any(hint in local for hint in hints)), "")
        if key == "income_statement" and any(
            token in local for token in ("retainedearnings", "note", "disclosure", "policies")
        ):
            continue
        if key and bucket not in groups[key]:
            groups[key].append(bucket)
    return [{"statement": key, "role": f"fallback:{key}", "title": key, "rows": rows[:60]} for key, rows in groups.items() if rows]

def parse_xbrl(source: Path, raw: bytes, *, paths: Any, online: bool = False, llm_route: bool = False, llm_config: Any | None = None) -> dict[str, Any]:
    """Arelle 解析返回 facts / views / diagnostics。"""
    diagnostics: list[dict[str, Any]] = []
    try:
        models, log_text = _run_arelle(source, paths, online=online)
    except Exception as exc:  # noqa: BLE001
        return {
            "facts": [],
            "views": [],
            "diagnostics": [
                {
                    "code": "XBRL-PARSE-001",
                    "status": "FAIL",
                    "message": f"{type(exc).__name__}: {exc}",
                }
            ],
        }
    if not models:
        return {
            "facts": [],
            "views": [],
            "diagnostics": [
                {"code": "XBRL-PARSE-001", "status": "FAIL", "message": "Arelle 未返回模型"}
            ],
        }
    if "error" in log_text.lower():
        diagnostics.append(
            {"code": "XBRL-PARSE-001", "status": "WARNING", "message": "Arelle 报告解析警告"}
        )
    model = models[0]
    offsets, order = _fact_offsets(raw)
    dom_paths = _element_paths(raw)
    used: set[int] = set()
    cursor = 0
    facts: list[dict[str, Any]] = []
    for index, fact in enumerate(getattr(model, "facts", []) or []):
        fact_id = str(getattr(fact, "id", "") or f"f{index}")
        offset = offsets.get(fact_id)
        if offset is None:
            while cursor < len(order) and order[cursor] in used:
                cursor += 1
            if cursor < len(order):
                offset = order[cursor]
                cursor += 1
        if offset is not None:
            used.add(offset)
        context = getattr(fact, "context", None)
        period = _period(context) if context is not None else {}
        unit = _unit_text(
            (getattr(model, "units", {}) or {}).get(str(getattr(fact, "unitID", "") or ""))
        )
        facts.append(
            {
                "fact_id": fact_id,
                "concept": str(getattr(fact, "qname", "") or ""),
                "label": _concept_label(
                    getattr(fact, "concept", None), getattr(fact, "qname", "")
                ),
                "value_raw": str(getattr(fact, "value", "") or ""),
                "value_numeric": None if getattr(fact, "isNil", False) else _number(fact),
                "unit": unit or None,
                "period_key": _period_key(period),
                "period_start": period.get("start"),
                "period_end": period.get("end"),
                "instant": period.get("instant"),
                "context_id": str(getattr(fact, "contextID", "") or ""),
                "dimensions_json": _dimensions(context),
                "file_offset": offset,
                "dom_path": dom_paths.get(fact_id),
                "is_nil": int(bool(getattr(fact, "isNil", False))),
            }
        )
    selected_roles: dict[str, str] | None = None
    router_warnings: list[dict[str, Any]] = []
    if llm_route:
        try:
            from ..llm_router import LlmRouteConfig, route_xbrl_roles

            config = llm_config or LlmRouteConfig.from_env()
            candidates = _role_candidates(model, facts)
            if candidates:
                selected, prompts = route_xbrl_roles(candidates, doc_id=str(source), config=config, paths=paths)
                role_by_id = {str(item["id"]): str(item["role"]) for item in candidates}
                selected_roles = {key: role_by_id[value] for key, value in selected.items() if value in role_by_id}
                router_warnings = [{"code": "XBRL-ROLE-WARN", "status": "WARNING", "message": item} for item in prompts]
            else:
                router_warnings.append({"code": "XBRL-ROLE-WARN", "status": "WARNING", "message": "无官方 role 候选，LLM 路由未启用"})
        except Exception as exc:  # noqa: BLE001
            router_warnings.append({"code": "XBRL-ROLE-WARN", "status": "WARNING", "message": f"LLM 路由失败，回退确定性规则：{type(exc).__name__}"})
    views, role_warnings = _build_views(model, facts, selected_roles=selected_roles)
    diagnostics.extend(router_warnings)
    diagnostics.extend(role_warnings)
    return {"facts": facts, "views": views, "diagnostics": diagnostics}

__all__ = ["parse_xbrl"]
