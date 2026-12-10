# -*- coding: utf-8 -*-
"""技能的后台服务：模块里的 `start(ctx)` 与 `stop(ctx)`。

一个技能可以在 `handler.py` 里定义：

    def start(ctx):
        ...   # 轮询、长连接、订阅

    def stop(ctx):
        ...

`start` 在一个守护线程里跑（它可以直接写循环），每个技能只启动一次。
停用时调用 `stop`，等指定秒数后不再等待。启动失败会记下来并打印，不拖垮启动。
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

__all__ = ["start_for", "stop_all", "running", "errors", "note", "status",
           "status_all", "reset"]

#: 已启动的服务：技能名 -> {thread, stop, ctx, error}。
_SERVICES: dict[str, dict] = {}

_lock = threading.Lock()

#: 停止时等待的秒数。
STOP_TIMEOUT = 10.0


def _default_loader(name: str):
    return importlib.import_module("skills.%s.handler" % name)


def _declares_start(skill_name: str) -> Optional[bool]:
    """这个 skill 的 `handler.py` 顶层有没有 `start` —— 不 import。

    返回 `True` / `False` / `None`（读不到、解析不了、`import *` 从别处带进来
    都可能，一律 `None` = "不知道"，调用方照旧 import 去问）。

    为什么非有不可：`start_for` 在启动期对所有已装载技能 import 一次
    handler —— 那直接把 `on_demand` 的懒加载抵消掉了（`office_parser` 一个
    就把 openpyxl / docx / pptx / reportlab 全拉进来）。而"有没有 `start`"
    是一个纯静态事实，用 `ast.parse` 就够；今天 11 个技能里一个都没有。
    """
    try:
        spec = importlib.util.find_spec("skills.%s.handler" % skill_name)
        origin = getattr(spec, "origin", None)
        if not origin or not Path(origin).is_file():
            return None
        tree = ast.parse(Path(origin).read_text(encoding="utf-8"))
    except (ImportError, OSError, SyntaxError, ValueError):
        return None
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "start":
                return True
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "start"
                   for t in node.targets):
                return True
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "start":
                return True
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    #: `start` 可能从被 star 的那一边带进来 —— 静态不可判。
                    return None
                if alias.name == "start" or alias.asname == "start":
                    return True
        elif isinstance(node, ast.Import):
            if any(a.asname == "start" for a in node.names):
                return True
    return False


def start_for(names: Iterable[str],
              loader: Optional[Callable[[str], object]] = None) -> dict:
    """启动这些技能里声明了 `start` 的服务。返回 `{started, skipped, failed}`。"""
    load = loader or _default_loader
    started, skipped, failed = [], [], []
    for name in names:
        key = str(name or "").strip()
        if not key:
            continue
        with _lock:
            if key in _SERVICES:
                skipped.append(key)
                continue
        #: 默认装载器这条路上，先静态问一句"它到底有没有 start" ——
        #:   没有就不 import（保住 on_demand）。自定义 loader（测试替身）
        #:   不适用这条，照旧 import。
        if loader is None and _declares_start(key) is False:
            skipped.append(key)
            continue
        try:
            module = load(key)
        except Exception as exc:                              # noqa: BLE001
            failed.append((key, "import: %s: %s" % (type(exc).__name__, exc)))
            print("[service] %s load failed: %s: %s" % (key, type(exc).__name__, exc))
            continue
        start = getattr(module, "start", None)
        if start is None:
            skipped.append(key)
            continue
        try:
            from core.extension import get_context
            ctx = get_context(key)
        except Exception as exc:                              # noqa: BLE001
            failed.append((key, "context: %s: %s" % (type(exc).__name__, exc)))
            print("[service] %s context unavailable: %s: %s" % (key, type(exc).__name__, exc))
            continue

        # 数据版本：不兼容就不启动，并把原因说清楚。
        _chk = ctx.check_data(getattr(module, "migrate", None))
        if not _chk.get("ok"):
            failed.append((key, "data: " + str(_chk.get("error") or "")))
            print("[service] %s not started: %s" % (key, _chk.get("error") or ""))
            continue
        if _chk.get("migrated"):
            print("[service] %s data migrated from v%s to v%s"
                  % (key, _chk.get("found"), _chk.get("ours")))

        rec = {
            "stop": getattr(module, "stop", None),
            "ctx": ctx,
            "error": "",
            "started_at": time.time(),
            "last_at": 0.0,
            "last_text": "",
            "level": "info",
        }

        def _run(_start=start, _ctx=ctx, _rec=rec, _key=key) -> None:
            try:
                _start(_ctx)
            except Exception as exc:                          # noqa: BLE001
                _rec["error"] = "%s: %s" % (type(exc).__name__, exc)
                print("[service] %s start failed: %s: %s"
                      % (_key, type(exc).__name__, exc))

        thread = threading.Thread(target=_run, daemon=True,
                                  name="skill-service:%s" % key)
        rec["thread"] = thread
        with _lock:
            _SERVICES[key] = rec
        thread.start()
        started.append(key)
        print("[service] started %s" % key)
    return {"started": started, "skipped": skipped, "failed": failed}


def stop_all(timeout: float = STOP_TIMEOUT) -> list:
    """停止全部服务，返回停下来的技能名。"""
    names = []
    with _lock:
        items = list(_SERVICES.items())
        _SERVICES.clear()
    for name, rec in items:
        stop = rec.get("stop")
        if callable(stop):
            try:
                stop(rec.get("ctx"))
            except Exception as exc:                          # noqa: BLE001
                print("[service] %s stop failed: %s: %s"
                      % (name, type(exc).__name__, exc))
        thread = rec.get("thread")
        if thread is not None:
            thread.join(timeout)
        names.append(name)
        print("[service] stopped %s" % name)
    return names


def note(name: str, text: str, level: str = "info") -> bool:
    """记一条状态，显示在技能卡片上。没有在跑的服务时返回 False。

    只覆盖最近一次状态；不落盘，重启后清空。
    """
    key = str(name or "").strip()
    with _lock:
        rec = _SERVICES.get(key)
        if rec is None:
            return False
        rec["last_text"] = str(text or "")[:200]
        rec["last_at"] = time.time()
        rec["level"] = str(level or "info")
        return True


def status(name: str) -> dict | None:
    key = str(name or "").strip()
    with _lock:
        rec = _SERVICES.get(key)
        if rec is None:
            return None
        return {
            "running": True,
            "started_at": rec.get("started_at", 0.0),
            "last_at": rec.get("last_at", 0.0),
            "text": rec.get("last_text", ""),
            "level": rec.get("level", "info"),
            "error": rec.get("error", ""),
        }


def status_all() -> dict:
    with _lock:
        names = list(_SERVICES)
    out = {}
    for name in names:
        item = status(name)
        if item is not None:
            out[name] = item
    return out


def running() -> list:
    with _lock:
        return sorted(_SERVICES)


def errors() -> dict:
    with _lock:
        return {k: v.get("error") or "" for k, v in _SERVICES.items()
                if v.get("error")}


def reset() -> None:
    """测试用：清空表，不调用 stop。"""
    with _lock:
        _SERVICES.clear()
