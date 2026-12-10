# -*- coding: utf-8 -*-
"""YAML 读取的唯一入口（启动热路径用）。

PyYAML 的 `SafeLoader` 是纯 Python 实现；随包运行时带 libyaml，
`CSafeLoader` 的语义相同、解析快 5–6 倍（11 份 manifest：153 ms → 23 ms）。
启动期要读约 200 份 YAML（技能 / 供应商 / 通道 manifest），这一档是秒级的。

没有 libyaml 的机器退回 `SafeLoader` —— 不是另一套解析器，同一份实现。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

#: 能用 C 版就用 C 版；两者都是"safe"档（不构造任意对象）。
Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load(stream: Any) -> Any:
    """解析一段 YAML 文本。"""
    return yaml.load(stream, Loader=Loader)


def load_path(path: Path | str, *, encoding: str = "utf-8") -> Any:
    """读一个文件再解析。"""
    return load(Path(path).read_text(encoding=encoding))
