"""用户可覆盖的内置提示词。

`data/prompts/system.md` 覆盖核心行为指令；`data/prompts/compaction.md`
覆盖压缩摘要的提示词。文件不存在或为空时用内置的那份，默认行为不变。

覆盖只替换「代码里的那段文本」，不替换动态拼装的块（项目约定、记忆、
git 状态、工具索引）。那些块由各自的来源决定，塞进覆盖文件会让它们
悄悄消失。

每次调用读一次文件：它很小，而按 mtime / 大小缓存会在「同尺寸、同一时间
刻度内改写」时拿到旧内容（Windows 的时间戳分辨率足够粗）。
"""

from __future__ import annotations

from pathlib import Path

__all__ = ["system_core", "compression_prompt", "override_path"]

def override_path(name: str) -> Path:
    # 与其余数据同一条口径：相对当前工作目录的 `data/...`
    #   （安装版 `prepare()` 已经把工作目录切到数据根）。
    return Path("data") / "prompts" / name


def _read(name: str) -> str:
    path = override_path(name)
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def system_core(default: str) -> str:
    """核心行为指令：有覆盖用覆盖，否则用内置。"""
    return _read("system.md") or default


def compression_prompt(default: str) -> str:
    """压缩摘要提示词：有覆盖用覆盖，否则用内置。"""
    return _read("compaction.md") or default
