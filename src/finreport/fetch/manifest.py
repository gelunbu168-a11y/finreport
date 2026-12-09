from __future__ import annotations

# 三家下载器共享的 manifest 台账写入：原子落盘、错误条目兜底、失败时保留旧台账。
import json
import os
from typing import Any


def items_from_results(results: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """按文件名建台账；无 file 的错误条目用稳定合成键，保证 ingest 能看见失败。"""
    items: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(results):
        filename = str(item.get("file") or "")
        if filename:
            key = filename
        else:
            label = str(item.get("type") or item.get("fiscal_period") or "unknown")
            key = f"error_{index}_{label}"
        items[key] = item
    return items


def merge_previous_items(manifest_path: str, items: dict[str, dict[str, Any]]) -> dict:
    """列表获取失败时保留既有台账条目，新条目优先覆盖同名旧条目。"""
    try:
        with open(manifest_path, encoding="utf-8") as stream:
            previous = json.load(stream).get("items") or {}
    except (OSError, ValueError):
        return items
    if not isinstance(previous, dict):
        return items
    merged = dict(previous)
    merged.update(items)
    return merged


def write_manifest(manifest_path: str, manifest: dict[str, Any]) -> None:
    """原子写 manifest，中断不会留下半截 JSON 覆盖旧台账。"""
    os.makedirs(os.path.dirname(manifest_path) or ".", exist_ok=True)
    temporary = f"{manifest_path}.part"
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False, indent=2)
    os.replace(temporary, manifest_path)


__all__ = ["items_from_results", "merge_previous_items", "write_manifest"]
