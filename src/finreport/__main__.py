from __future__ import annotations

from .cli import main

# 支持 python -m finreport 调用统一 CLI。

if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["main"]
