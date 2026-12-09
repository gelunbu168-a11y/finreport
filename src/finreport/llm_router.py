from __future__ import annotations

# ruff: noqa: E501 —— JSON 载荷与候选描述以单行语义表达为主。
import hashlib
import json
import os
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .db import FinreportDB
from .paths import FinreportPaths
from .text_norm import truncate_to_tokens

# LLM 只做分类/路由/页段定位；数字、期间与区间边界均由确定性代码校验。

LLM_ROUTER_PROMPT_VERSION = "1.1.0"
SECTION_CATEGORIES = (
    "income_statement", "balance_sheet", "cashflow_statement", "equity_statement",
    "financial_summary", "mdna_overview", "revenue_segment", "operating_kpi",
    "risk_factors", "audit_report", "note_accounting_policy", "note_revenue_cost",
    "note_financial_assets_debt", "note_inventory_receivables", "note_tax_equity_other",
    "note_related_party_commitments", "boilerplate_governance_esg",
    "cover_toc_glossary", "uncategorized", "other",
)
_IMPORTANCE = {"high", "medium", "low", "boilerplate"}
_STATEMENT_KEYS = ("income_statement", "balance_sheet", "cash_flow_statement")


@dataclass
class LlmRouteConfig:
    """LLM 路由配置；密钥只来自环境变量。"""

    base_url: str = ""
    api_key: str = ""
    model: str = ""
    timeout_seconds: float = 90.0
    max_retries: int = 2
    reasoning_effort: str = "none"
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(
        cls,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        timeout_seconds: float = 90.0,
        max_retries: int = 2,
    ) -> LlmRouteConfig:
        """显式参数 → FINREPORT_LLM_* → DOCPARSE_VLM_*。"""
        def pick(explicit: str | None, primary: str, fallback: str) -> str:
            return str(explicit or os.environ.get(primary) or os.environ.get(fallback) or "")

        return cls(
            base_url=pick(base_url, "FINREPORT_LLM_BASE_URL", "DOCPARSE_VLM_BASE_URL"),
            api_key=pick(api_key, "FINREPORT_LLM_API_KEY", "DOCPARSE_VLM_API_KEY"),
            model=pick(model, "FINREPORT_LLM_MODEL", "DOCPARSE_VLM_MODEL"),
            reasoning_effort=pick(
                reasoning_effort, "FINREPORT_LLM_REASONING_EFFORT", "DOCPARSE_VLM_REASONING_EFFORT"
            ) or "none",
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
        )


def _digest(payload: Any) -> str:
    """稳定 JSON 摘要。"""
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_int(value: Any) -> int | None:
    """把模型返回的分段边界安全转成整数，坏值返回 None。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _content(data: Any) -> str:
    """提取 OpenAI 兼容响应正文。"""
    if isinstance(data, (bytes, bytearray)):
        data = json.loads(data.decode("utf-8"))
    if isinstance(data, str):
        data = json.loads(data)
    return str(data["choices"][0]["message"]["content"])


def _json_object(text: str) -> Any:
    """从回答中截取首个 JSON 对象或数组：以最靠前的开括号定界，
    避免对象内含数组时被误截成数组（如 {"rows": [...]}）。"""
    text = text.strip()
    starts = [
        (text.find(left), left, right)
        for left, right in (("{", "}"), ("[", "]"))
        if left in text and right in text
    ]
    if starts:
        index, _left, right = min(starts)
        return json.loads(text[index : text.rindex(right) + 1])
    return json.loads(text)


def _ask(
    config: LlmRouteConfig,
    payload: dict[str, Any],
    paths: FinreportPaths,
    task: str,
    doc_id: str,
    input_data: Any,
    transport: Any | None,
) -> Any:
    """带本地缓存的纯 JSON 请求；transport 仅供 Mock 使用。"""
    key = _digest({
        "task": task, "doc_id": doc_id, "input_hash": _digest(input_data),
        "model": config.model, "prompt_version": LLM_ROUTER_PROMPT_VERSION,
        "base_url": config.base_url or "",
        "reasoning_effort": config.reasoning_effort or "",
    })
    cache_path = paths.llm_cache_path(key)
    if cache_path.exists():
        try:
            return json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # 损坏缓存不得永久阻断请求：删除后重新请求并覆盖。
            try:
                cache_path.unlink(missing_ok=True)
            except OSError:
                pass
    if not config.api_key or not config.base_url:
        raise ValueError("LLM 未授权：缺少 base_url 或 api_key")
    body = {
        "model": config.model,
        "temperature": 0.0,
        "reasoning_effort": config.reasoning_effort,
        "messages": [
            {"role": "system", "content": "只输出严格 JSON，不解释，不调用工具。"},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
    }
    request = urllib.request.Request(
        f"{config.base_url.rstrip('/')}/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {config.api_key}"},
        method="POST",
    )
    last_error: Exception | None = None
    for _ in range(max(1, config.max_retries)):
        try:
            response = transport(request, config.timeout_seconds) if transport else urllib.request.urlopen(
                request, timeout=config.timeout_seconds
            ).read()
            result = _json_object(_content(response))
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temp = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.json.tmp")
            temp.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(temp, cache_path)
            return result
        except Exception as exc:  # noqa: BLE001
            last_error = exc
    raise RuntimeError(f"LLM 请求失败：{type(last_error).__name__}")


def route_xbrl_roles(
    candidates: list[dict[str, Any]],
    *,
    doc_id: str,
    config: LlmRouteConfig,
    paths: FinreportPaths,
    transport: Any | None = None,
) -> tuple[dict[str, str], list[str]]:
    """LLM 只选 role ID，代码硬校验 ID、唯一性与期间类型。"""
    by_id = {str(item.get("id") or ""): item for item in candidates}
    payload = {
        "task": "route_xbrl_roles",
        "allowed_ids": sorted(by_id),
        "candidates": candidates,
        "schema": {"income_statement": "R*|null", "balance_sheet": "R*|null", "cash_flow_statement": "R*|null"},
    }
    raw = _ask(config, payload, paths, "route_xbrl_roles", doc_id, candidates, transport)
    selected: dict[str, str] = {}
    warnings: list[str] = []
    used: set[str] = set()
    for key in _STATEMENT_KEYS:
        role_id = str(raw.get(key) or "")
        if not role_id:
            continue
        candidate = by_id.get(role_id)
        if candidate is None:
            warnings.append(f"{key} LLM 返回未知 Role ID：{role_id}")
            continue
        period_type = str(candidate.get("period_type") or "")
        expected = "instant" if key == "balance_sheet" else "duration"
        if period_type not in {"mixed", expected}:
            warnings.append(f"{key} 候选期间类型 {period_type} 不符合 {expected}")
            continue
        if role_id in used:
            warnings.append(f"{key} 与其他主表复用 Role ID：{role_id}")
            continue
        selected[key] = role_id
        used.add(role_id)
    return selected, warnings


_SKELETON_MAX_LINES = 400


def _skeleton(db: FinreportDB, doc_id: str) -> str:
    """确定性浓缩全书骨架，行数与 Token 双层限流。"""
    doc = db.get_document(doc_id) or {}
    units = db.list_units(doc_id)
    lines: list[str] = []
    if "pdf" in str(doc.get("source_format") or ""):
        for note in db.list_notes(doc_id)[:80]:
            if note.get("kind") == "toc":
                lines.append(f"TOC|p{note.get('page_start')}|{str(note.get('title') or '')[:60]}")
        for unit in units:
            if len(lines) >= _SKELETON_MAX_LINES:
                break
            tables = unit.get("tables_json") or []
            text = " ".join(str(unit.get("text") or "").split())[:70]
            lines.append(
                f"u{unit.get('unit_index')}|p{unit.get('page_number')}|tbl:{len(tables)}|"
                f"tok:{unit.get('est_tokens')}|ocr:{unit.get('is_ocr_placeholder')}|{text}"
            )
    else:
        for unit in units:
            if len(lines) >= _SKELETON_MAX_LINES:
                break
            raw_text = " ".join(str(unit.get("text") or "").split())
            if len(raw_text) > 120 and not any(
                token in raw_text.upper()
                for token in ("ITEM", "NOTE", "PART", "CONSOLIDATED", "附注")
            ):
                continue
            lines.append(
                f"u{unit.get('unit_index')}|tok:{unit.get('est_tokens')}|{raw_text[:80]}"
            )
    skeleton = "\n".join(lines)
    return truncate_to_tokens(skeleton, 12000)[0]


def classify_document_sections(
    db: FinreportDB,
    doc_id: str,
    *,
    config: LlmRouteConfig,
    paths: FinreportPaths,
    transport: Any | None = None,
) -> dict[str, Any]:
    """LLM 输出语义块，代码硬校验并 100% 覆盖补洞后落库。"""
    units = db.list_units(doc_id)
    total = len(units)
    if total == 0:
        return {"doc_id": doc_id, "count": 0, "warnings": ["无 unit 可分类"]}
    skeleton = _skeleton(db, doc_id)
    payload = {
        "task": "classify_document_sections",
        "categories": SECTION_CATEGORIES,
        "importance": sorted(_IMPORTANCE),
        "output_schema": {
            "type": "array",
            "items": {
                "unit_start": "int, 起始 unit_index（含）",
                "unit_end": "int, 结束 unit_index（含）",
                "title": "string, 区块标题",
                "category": f"enum: {', '.join(SECTION_CATEGORIES)}",
                "importance": f"enum: {', '.join(sorted(_IMPORTANCE))}",
                "summary": "string, 一句话摘要",
            },
        },
        "rule": (
            "只输出严格 JSON 数组，不要 id/page 等其它字段；必须按连续区间合并相邻 unit，"
            "每块 1-5 页或 500-2500 tokens，全书控制在 25-40 块；"
            "unit_start/unit_end 来自骨架里的 u 编号，不得发明内容；套话标 boilerplate。"
        ),
        "skeleton": skeleton,
    }
    raw = _ask(config, payload, paths, "classify_document_sections", doc_id, skeleton, transport)
    rows = raw if isinstance(raw, list) else []
    warnings: list[str] = []
    normalized: list[tuple[int, int, dict[str, Any]]] = []
    for item in rows:
        if not isinstance(item, dict):
            warnings.append("分类器返回非对象项，已跳过该块")
            continue
        start, end = _safe_int(item.get("unit_start")), _safe_int(item.get("unit_end"))
        if start is None or end is None:
            warnings.append("分类器返回非法 unit_start/unit_end，已跳过该块")
            continue
        normalized.append((start, end, item))
    normalized.sort(key=lambda item: item[0])
    entries: list[dict[str, Any]] = []
    covered: set[int] = set()
    previous_end = -1
    for start, end, item in normalized:
        start, end = max(0, start), min(total - 1, end)
        if start > end or start <= previous_end:
            continue
        previous_end = end
        covered.update(range(start, end + 1))
        entries.append(_entry(item, start, end, units, len(entries) + 1, warnings))
    for start in range(total):
        if start in covered:
            continue
        end = start
        while end + 1 < total and end + 1 not in covered:
            end += 1
        covered.update(range(start, end + 1))
        entries.append(_entry({}, start, end, units, len(entries) + 1, warnings, gap=True))
    db.replace_notes(doc_id, entries)
    return {
        "doc_id": doc_id,
        "count": len(entries),
        "categories": sorted({str(item["category"]) for item in entries}),
        "boilerplate_pages": sum(
            max(0, int(item["page_end"]) - int(item["page_start"]) + 1)
            if item["importance"] == "boilerplate" and item.get("page_start") and item.get("page_end")
            else 1
            for item in entries
            if item["importance"] == "boilerplate"
        ),
        "warnings": warnings,
        "entries": entries,
    }


def _entry(
    item: dict[str, Any],
    start: int,
    end: int,
    units: list[dict[str, Any]],
    order: int,
    warnings: list[str],
    *,
    gap: bool = False,
) -> dict[str, Any]:
    """把单个语义块补全为 notes 行。"""
    category = str(item.get("category") or "other")
    if category not in SECTION_CATEGORIES:
        category = "other"
        warnings.append(f"块 {order} 分类非法，已归 other")
    importance = str(item.get("importance") or "medium")
    if importance not in _IMPORTANCE:
        importance = "medium"
        warnings.append(f"块 {order} 重要性非法，已归 medium")
    title = str(item.get("title") or ("未归类区间" if gap else "未命名语义块"))
    ocr_pages = [
        int(unit.get("page_number") or 0)
        for unit in units[start : end + 1]
        if unit.get("is_ocr_placeholder") and unit.get("page_number")
    ]
    return {
        "note_id": f"S{order:02d}",
        "title": title[:120],
        "level": 1,
        "kind": "section",
        "page_start": units[start].get("page_number"),
        "page_end": units[end].get("page_number"),
        "unit_start": start,
        "unit_end": end,
        "est_tokens": sum(int(unit.get("est_tokens") or 0) for unit in units[start : end + 1]),
        "ocr_pages_json": ocr_pages,
        "ocr_status": "missing" if ocr_pages else "ready",
        "category": "uncategorized" if gap else category,
        "importance": "medium" if gap else importance,
        "summary": str(item.get("summary") or "")[:50],
        "source": "llm_semantic",
    }


__all__ = [
    "LLM_ROUTER_PROMPT_VERSION", "SECTION_CATEGORIES", "LlmRouteConfig",
    "classify_document_sections", "route_xbrl_roles",
]
