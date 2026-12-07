"""`render_html` —— 本地 HTML 的渲染截图（桌面壳里的隐藏 Chromium）。

## 形状

壳（`apps/desktop/main.cjs`）在启动时开一个只绑 127.0.0.1 的渲染端点，
地址与随机令牌随 env 进后端：`CRANNIA_RENDER_URL` / `CRANNIA_RENDER_TOKEN`。
这里只负责：解析路径 → 安全检查 → POST → 把 PNG 交给图片管道。

## 边界（与工具描述逐字一致）

- 只接受本地文件（`.html/.htm/.xhtml/.svg`）与内联 HTML —— 不接受任意 URL；
- 渲染在壳的沙箱渲染进程里（`sandbox`、无 `nodeIntegration`），页面拿不到
  文件系统与 Electron API；
- 没有桌面壳（TUI / 纯命令行）时，这条 env 不存在 —— 工具如实说不可用，
  不返回一张假图。

## 出网

只请求 `127.0.0.1` 上的那个端点，刻意绕开代理：`urllib` 默认会读
`ALL_PROXY` / `HTTP_PROXY`，而那台代理对 loopback 通常是不通的（症状是
"渲染超时"，看起来像壳没起来）。
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.request
from pathlib import Path

_security = None


def init(security_guard) -> None:
    """与其它 skill 同一个装载入口（`skill_loader` 调它）。"""
    global _security
    _security = security_guard


def _endpoint() -> tuple[str, str]:
    return (os.environ.get("CRANNIA_RENDER_URL") or "",
            os.environ.get("CRANNIA_RENDER_TOKEN") or "")


def _resolve(file_path: str) -> Path:
    """绝对路径直接用；相对路径按「当前工作区 → 默认落点」找。"""
    p = Path(str(file_path)).expanduser()
    if p.is_absolute():
        return p.resolve()
    candidates = [p]
    try:
        from core.workspace import lookup_roots, primary_output_dir
        candidates += [Path(r) / p for r in lookup_roots()]
        candidates.append(primary_output_dir() / p)
    except Exception:                                            # noqa: BLE001
        pass
    for c in candidates:
        try:
            if c.exists():
                return c.resolve()
        except OSError:
            continue
    return p.resolve()


def _post(url: str, token: str, payload: dict) -> dict:
    """本机回环 POST，不经过代理（见模块 docstring 的「出网」）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        url, method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "X-Crannia-Token": token},
    )
    with opener.open(req, timeout=40) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def render_html(file_path: str, width: int = 1280, height: int = 800,
                full_page: bool = True, wait_ms: int = 300):
    """渲染本地 HTML → 截图 + 控制台报错。返回 `ImageToolResult` 或一句人话。"""
    url, token = _endpoint()
    if not url or not token:
        return ("这个工具只在**桌面版**里可用：渲染要借桌面壳自带的 Chromium，"
                "而当前进程没有拿到 `CRANNIA_RENDER_URL` / `CRANNIA_RENDER_TOKEN`。"
                "纯命令行 / TUI / 浏览器调试下都渲染不了。")

    try:
        p = _resolve(file_path)
        if not p.exists() or not p.is_file():
            return "找不到要渲染的文件：%s" % p
        if not re.search(r"\.(html?|xhtml|svg)$", p.name, re.I):
            return "只接受 .html / .htm / .xhtml / .svg 文件：%s" % p.name
        if p.stat().st_size > 4 * 1024 * 1024:
            return "文件超过 4 MiB，渲染端点会拒绝：%s" % p.name
        if _security is not None:
            # 读侧的安全核：FORBIDDEN（`.env` / `data/` / `logs/` 等）在这里被拒。
            p = _security.validate_path_readonly(str(p))

        payload = {
            "path": str(p),
            "width": int(width), "height": int(height),
            "full_page": bool(full_page), "wait_ms": int(wait_ms),
        }
        data = _post(url, token, payload)
        if not data.get("ok"):
            return "渲染失败：%s" % (data.get("error") or "端点没有返回原因")

        png = base64.b64decode(data.get("png") or "")
        if not png:
            return "渲染失败：端点没有返回图片数据。"
        from core.image_input import ImageToolResult, prepare_bytes
        prepared = prepare_bytes(png, media_type="image/png",
                                 source="HTML 预览 %s" % p.name)

        lines = ["已渲染 %s（%d×%d，CSS 像素）。"
                 % (p.name, int(data.get("width") or width),
                    int(data.get("height") or height))]
        errs = data.get("console_errors") or []
        if errs:
            lines.append("控制台 warning / error（%d 条，最多列 10 条）：" % len(errs))
            lines += ["- " + str(e)[:500] for e in errs[:10]]
        else:
            lines.append("控制台没有 warning / error。")
        fails = data.get("failed_requests") or []
        if fails:
            lines.append("加载失败的资源（%d 条，最多列 10 条）：" % len(fails))
            lines += ["- %s：%s" % (str(f.get("url") or "")[:300],
                                    str(f.get("error") or "")[:120])
                      for f in fails[:10] if isinstance(f, dict)]
        return ImageToolResult(text="\n".join(lines), prepared=[prepared])
    except Exception as exc:                                     # noqa: BLE001
        return ("渲染失败（%s: %s）。先确认：① 文件是本地 HTML；"
                "② 桌面版还开着（渲染端点随壳一起退出）；③ 页面没有往远程跳。"
                % (type(exc).__name__, exc))
