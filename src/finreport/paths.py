from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe(value: object) -> str:
    """把外部 ID 收敛成单层安全路径片段。"""
    name = _SAFE_RE.sub("_", str(value or "")).strip("._")
    return name or "unknown"


class FinreportPaths:
    """v2.0 唯一路径出口：一个 SQLite 库、无 CAS 碎文件目录。"""

    def __init__(self, root: Path | str | None = None) -> None:
        raw = root if root is not None else os.environ.get("FINREPORT_HOME")
        self.root = Path(raw).expanduser().resolve() if raw else _PROJECT_ROOT

    @classmethod
    def from_env(cls, root: Path | str | None = None) -> FinreportPaths:
        """显式构造入口，``--home`` 覆盖环境变量。"""
        return cls(root)

    @property
    def store(self) -> Path:
        """唯一状态根目录。"""
        return self.root / "store"

    @property
    def db_path(self) -> Path:
        """唯一 SQLite 数据库。"""
        return self.store / "finreport.db"

    @property
    def downloads(self) -> Path:
        """下载动作输出目录。"""
        return self.store / "downloads"

    @property
    def raw(self) -> Path:
        """按内容哈希保存的原始文件目录。"""
        return self.store / "raw"

    @property
    def vlm_cache(self) -> Path:
        """VLM 原子缓存目录。"""
        return self.store / "vlm_cache"

    @property
    def arelle_cache(self) -> Path:
        """Arelle 独立缓存目录。"""
        return self.store / "arelle_cache"

    @property
    def packs(self) -> Path:
        """brief 首读包目录。"""
        return self.store / "packs"

    @property
    def llm_cache(self) -> Path:
        """LLM 路由与分类本地缓存目录。"""
        return self.store / "llm_cache"

    @property
    def table_cache(self) -> Path:
        """PDF 表格识别（布局分析）结果缓存目录。"""
        return self.store / "table_cache"

    def llm_cache_path(self, cache_key: str) -> Path:
        """按缓存键前两位分桶，返回原子缓存文件。"""
        key = _safe(cache_key)
        return self.llm_cache / key[:2] / f"{key}.json"

    def raw_dir(self, doc_id: str) -> Path:
        """单份原始文件目录。"""
        return self.raw / _safe(doc_id)

    def vlm_cache_path(self, cache_key: str) -> Path:
        """VLM 缓存文件路径，长键折成 SHA256。"""
        name = _safe(cache_key)
        if len(name) > 120:
            name = hashlib.sha256(name.encode("utf-8")).hexdigest()
        return self.vlm_cache / f"{name}.json"

    def pack_dir(self, doc_id: str) -> Path:
        """单份文档的首读包目录。"""
        return self.packs / _safe(doc_id)

    def ensure(self) -> FinreportPaths:
        """幂等创建所有必需目录。"""
        for directory in (
            self.store,
            self.downloads,
            self.raw,
            self.vlm_cache,
            self.arelle_cache,
            self.packs,
            self.llm_cache,
            self.table_cache,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        return self


__all__ = ["FinreportPaths"]
