# -*- coding: utf-8 -*-
"""工具调用异常账本 —— 本地文件，不是遥测。

## 它收什么

模型给出的 tool 参数解析失败 / 形状与 schema 不符 / 工具名大小写被修正
时，在这里追加一行。用途只有一个：用户遇到问题、想报告时，手上有证据
（哪个工具、什么错、哪个模型、参数多长）。

## 边界

* 不联网、不上传、不读远端配置。这个模块只碰本地磁盘。
* 落点 `data/runtime/tool_calls/tool_calls-YYYY-MM-DD.jsonl`，按天分文件，
  保留 90 天（`core/retention.py` 的 `_RUNTIME_DIRS`）。
* `detail` 只留一句人话 + 路径，原文最多 600 字符；不落完整参数
  ——诊断需要的是"错在哪"，不是用户的整段数据。
* 写不进去静默：记账不许把调用本身搞挂。

## 为什么不用 `core/incidents.py`

那一本是"组件真的坏了"（skill 起不来 / MCP 掉线），会在界面上弹横幅。
模型把 JSON 写坏了不是组件故障，天天弹横幅只会让用户学会无视它。
这一本只给"用户自己去翻、去贴"。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import threading
from pathlib import Path

__all__ = ["note", "path_for"]

#: 测试与诊断可以改落点（`CRANNIA_DIAG_DIR`）—— 让全量测试不往生产
#: `data/` 里写（`tests/_sandbox.py` 与 `scripts/run_tests.py` 都设了它）。
_DIR = (Path(os.environ["CRANNIA_DIAG_DIR"])
        if os.environ.get("CRANNIA_DIAG_DIR")
        else Path("data") / "runtime" / "tool_calls")

#: 单条 `detail` 的上限。诊断要的是错误类与路径，不是整段参数。
_DETAIL_CAP = 600

#: 进程内串行写：六个通道各在自己的线程里跑，一次 `write` 不保证整行原子。
_LOCK = threading.Lock()


def path_for(day: str | None = None) -> Path:
    """当天的账本路径。*day* 形如 `2026-12-12`（测试用）。"""
    d = day or _dt.date.today().isoformat()
    return _DIR / ("tool_calls-%s.jsonl" % d)


def note(event: str, *, tool: str = "", detail: str = "",
         provider: str = "", model: str = "", args_len: int = 0) -> None:
    """记一条。不许抛 —— 记账把自己搞挂，方向就反了。"""
    try:
        item = {
            "ts": _dt.datetime.now().isoformat(timespec="seconds"),
            "event": str(event or "")[:60],
            "tool": str(tool or "")[:120],
            "provider": str(provider or "")[:60],
            "model": str(model or "")[:120],
            "args_len": int(args_len or 0),
            "detail": str(detail or "")[:_DETAIL_CAP],
        }
        p = path_for()
        with _LOCK:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8", newline="") as fh:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    except Exception:                                          # noqa: BLE001
        pass
