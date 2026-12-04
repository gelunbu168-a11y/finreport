from __future__ import annotations

import hashlib
import time
import urllib.error
import urllib.request

# 统一 HTTP 工具：所有下载器共享请求、退避与哈希能力。
DEFAULT_UA = "ReportResearch/1.0 (contact@example.com; financial-report-archive)"
HTTP_TIMEOUT = 60


def http_get(url: str, ua: str = DEFAULT_UA, retries: int = 3) -> bytes:
    """GET 返回字节；429/5xx 按 Retry-After 或指数退避重试。"""
    last_error: Exception | None = None
    for attempt in range(retries):
        request = urllib.request.Request(url, headers={"User-Agent": ua})
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (429, 500, 502, 503, 504):
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = (
                    float(retry_after)
                    if retry_after and retry_after.isdigit()
                    else 2 ** (attempt * 2)
                )
                time.sleep(min(delay, 120))
                continue
            raise
        except Exception as exc:
            last_error = exc
            time.sleep(2**attempt)
    raise RuntimeError(f"HTTP 重试耗尽: {url} ({last_error})")


def sha256_file(path: str) -> str:
    """分块计算文件 SHA-256。"""
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_of_bytes(payload: bytes) -> str:
    """计算字节串 SHA-256。"""
    return hashlib.sha256(payload).hexdigest()


__all__ = ["DEFAULT_UA", "HTTP_TIMEOUT", "http_get", "sha256_file", "sha256_of_bytes"]
