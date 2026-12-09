from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..paths import FinreportPaths

try:
    import pymupdf
except ImportError:  # pragma: no cover - 兼容旧安装名
    import fitz as pymupdf  # type: ignore[no-redef]

# 按需 VLM：默认关闭；密钥只来自环境变量；缓存原子写且按 file_hash 隔离。

_API_KEY_ENV = "DOCPARSE_VLM_API_KEY"
Transport = Callable[[str, dict[str, Any], str], str]


@dataclass
class VlmOcrConfig:
    """VLM 调用配置；不保存明文密钥到数据库或输出。"""

    mode: str = "off"
    base_url: str | None = None
    model: str = "Qwen3.8-Flash-Next"
    api_key: str | None = None
    reasoning_effort: str | None = None
    dpi: int = 200
    pages: tuple[int, ...] = ()

    @classmethod
    def from_env(cls) -> VlmOcrConfig:
        """从环境变量构造配置；未设置密钥时 mode=off。"""
        key = os.environ.get(_API_KEY_ENV)
        return cls(
            mode="auto" if key else "off",
            base_url=os.environ.get("DOCPARSE_VLM_BASE_URL"),
            model=os.environ.get("DOCPARSE_VLM_MODEL") or cls.model,
            reasoning_effort=os.environ.get("DOCPARSE_VLM_REASONING_EFFORT"),
            api_key=key,
        )

    def redacted_dict(self) -> dict[str, Any]:
        """脱敏配置输出，绝不返回 key。"""
        return {
            "mode": self.mode,
            "base_url": self.base_url,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "dpi": self.dpi,
            "credential_configured": bool(self.api_key),
        }


@dataclass
class VlmPageResult:
    """单页 VLM 补读结果。"""

    page_number: int
    ok: bool
    markdown: str = ""
    model: str = ""
    cached: bool = False
    error: str = ""


class VlmPermanentError(RuntimeError):
    """不可重试的 VLM 错误。"""


class VlmRateLimitError(RuntimeError):
    """429 限流错误，携带 Retry-After 秒数。"""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"VLM 限流，请 {retry_after:.1f} 秒后重试")
        self.retry_after = retry_after


def parse_page_spec(spec: str) -> tuple[int, ...]:
    """解析 ``270-272,275`` 形式的页码规格。"""
    pages: set[int] = set()
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        match = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if start > end:
                raise ValueError(f"非法页段：{part}")
            pages.update(range(start, end + 1))
        elif part.isdigit():
            pages.add(int(part))
        else:
            raise ValueError(f"非法页码：{part}")
    return tuple(sorted(pages))


def cache_key(file_hash: str, page_number: int, vlm: VlmOcrConfig) -> str:
    """稳定缓存键：文档 hash + 页码 + 模型 + effort + dpi。"""
    raw = (
        f"{file_hash}|{page_number}|{vlm.model}|"
        f"{vlm.reasoning_effort}|{vlm.dpi}|{vlm.base_url or ''}"
    )
    import hashlib

    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _default_transport(url: str, payload: dict[str, Any], api_key: str) -> str:
    """OpenAI 兼容 chat completions 请求；不记录请求体。"""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            header = exc.headers.get("Retry-After", "1")
            try:
                raise VlmRateLimitError(float(header)) from None
            except ValueError:
                raise VlmRateLimitError(1.0) from None
        if exc.code >= 500:
            raise
        raise VlmPermanentError(f"VLM HTTP {exc.code}") from None
    try:
        return str(body["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError) as exc:
        raise VlmPermanentError("VLM 返回结构非法") from exc


def _strip_fence(markdown: str) -> str:
    """去掉模型常见 Markdown 代码围栏。"""
    text = (markdown or "").strip()
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3].strip()
        if text.lower().startswith("markdown"):
            text = text[8:].strip()
    return text


def load_cached_vlm_page(
    paths: FinreportPaths, file_hash: str, page_number: int, vlm: VlmOcrConfig
) -> VlmPageResult | None:
    """精确命中本地缓存；无 hash 或文档不符的旧缓存一律忽略。"""
    path = paths.vlm_cache_path(cache_key(file_hash, page_number, vlm))
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (
        str(record.get("file_hash") or "") != file_hash
        or int(record.get("page") or 0) != page_number
    ):
        return None
    return VlmPageResult(
        page_number=page_number,
        ok=True,
        markdown=_strip_fence(str(record.get("markdown") or "")),
        model=str(record.get("model") or vlm.model),
        cached=True,
    )


def _atomic_write(path: Path, record: dict[str, Any]) -> None:
    """原子写 JSON 缓存。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(record, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temp.replace(path)


def parse_vlm_tables(markdown: str) -> list[dict[str, Any]]:
    """从 VLM Markdown 抽取 GFM 表格为 tables_json。"""
    lines = [line.strip() for line in (markdown or "").splitlines()]
    tables: list[dict[str, Any]] = []
    index = 0
    while index < len(lines):
        if not lines[index].startswith("|"):
            index += 1
            continue
        block: list[list[str]] = []
        while index < len(lines) and lines[index].startswith("|"):
            cells = [cell.strip() for cell in lines[index].strip("|").split("|")]
            # GFM 分隔行允许 1 个以上连字符与空对齐单元，否则分隔行会泄漏成数据行。
            if not all(re.fullmatch(r":?-+:?|", cell) for cell in cells):
                block.append(cells)
            index += 1
        if len(block) >= 2:
            tables.append({"headers": block[0], "rows": block[1:], "unit": "", "page": None})
    return tables


def _page_image(page: Any, dpi: int) -> bytes:
    """按 dpi 渲染页面并降采样，避免超大图。"""
    matrix = pymupdf.Matrix(dpi / 72, dpi / 72)
    pix = page.get_pixmap(matrix=matrix)
    if pix.width > 1800:
        ratio = 1800 / pix.width
        matrix = pymupdf.Matrix(dpi * ratio / 72, dpi * ratio / 72)
        pix = page.get_pixmap(matrix=matrix)
    try:
        return pix.tobytes("jpeg")
    except Exception:
        return pix.tobytes("png")


def run_vlm_ocr(
    document: Any,
    *,
    file_hash: str,
    pages: tuple[int, ...] | list[int],
    vlm: VlmOcrConfig,
    paths: FinreportPaths,
    transport: Transport | None = None,
) -> dict[int, VlmPageResult]:
    """仅补读指定页；缓存命中不联网，429 按 Retry-After 重试一次。"""
    if not pages or vlm.mode == "off" or not vlm.api_key or not vlm.base_url:
        return {}
    send = transport or _default_transport
    results: dict[int, VlmPageResult] = {}
    for page_number in pages:
        cached = load_cached_vlm_page(paths, file_hash, page_number, vlm)
        if cached is not None:
            results[page_number] = cached
            continue
        try:
            image = _page_image(document[page_number - 1], vlm.dpi)
            payload: dict[str, Any] = {
                "model": vlm.model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "请无损转录本页财报内容为 Markdown 表格。"},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": "data:image/jpeg;base64,"
                                    + base64.b64encode(image).decode()
                                },
                            },
                        ],
                    }
                ],
            }
            if vlm.reasoning_effort:
                payload["reasoning_effort"] = vlm.reasoning_effort
            try:
                content = send(vlm.base_url, payload, vlm.api_key)
            except VlmRateLimitError as exc:
                time.sleep(min(float(exc.retry_after), 5.0))
                content = send(vlm.base_url, payload, vlm.api_key)
            markdown = _strip_fence(content)
            record = {
                "file_hash": file_hash,
                "page": page_number,
                "model": vlm.model,
                "markdown": markdown,
            }
            _atomic_write(paths.vlm_cache_path(cache_key(file_hash, page_number, vlm)), record)
            results[page_number] = VlmPageResult(page_number, True, markdown, vlm.model)
        except Exception as exc:  # noqa: BLE001 —— 单页失败保留占位，不泄露密钥
            results[page_number] = VlmPageResult(
                page_number, False, error=type(exc).__name__, model=vlm.model
            )
    return results


__all__ = [
    "VlmOcrConfig",
    "VlmPageResult",
    "VlmPermanentError",
    "VlmRateLimitError",
    "cache_key",
    "load_cached_vlm_page",
    "parse_page_spec",
    "parse_vlm_tables",
    "run_vlm_ocr",
]
