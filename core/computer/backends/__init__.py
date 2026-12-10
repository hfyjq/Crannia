# -*- coding: utf-8 -*-
"""接管后端 —— 每个平台一个模块，接口由 `core/computer/backend.py` 定义。

后端只做转发与翻译，不实现底层能力：Windows 的实现在 `core/computer/win32.py`，
Linux 的将来在 `linux/`，macOS 目前是占位。
"""

from __future__ import annotations

__all__ = ["win32", "darwin"]
