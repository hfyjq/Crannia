"""插件包的安装、更新与卸载。

安装只做三件事：浅克隆到一个临时目录、按目录约定列出将贡献的组件、
等用户确认后移动到停用区。不执行包里的任何代码；装好也不启用。

两个目录：
  `data/plugins/`           已启用（发现器会扫它）
  `data/plugins-disabled/`  已安装但未启用（默认落这里）

启用 / 停用只是移动目录；技能、钩子、MCP 的装载发生在启动时，
所以移动之后重启才生效（与其余配置同一条口径）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import time
from pathlib import Path

__all__ = ["preview_package", "install", "enable", "disable", "update",
           "uninstall", "list_installed", "enabled_dir", "disabled_dir",
           "discard"]

_ENABLED = Path("data") / "plugins"
_DISABLED = Path("data") / "plugins-disabled"
_STAGE = Path("data") / "runtime" / "plugin_install"
_GIT_TIMEOUT_S = 120.0
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PROVENANCE = ".crannia-install.json"


def enabled_dir() -> Path:
    return _ENABLED


def disabled_dir() -> Path:
    return _DISABLED


def _fail(msg: str) -> dict:
    return {"success": False, "error": msg}


def _arg_ok(value, what: str) -> str:
    text = str(value or "").strip()
    if not text:
        return "%s不能为空。" % what
    if text.startswith("-"):
        return "%s不能以 - 开头。" % what
    if any(ord(c) < 32 for c in text):
        return "%s里有控制字符。" % what
    if len(text) > 500:
        return "%s太长。" % what
    return ""


def _git(args, cwd: Path) -> tuple[int, str]:
    from core.shell import run_quiet
    argv = ["git", "--no-pager"] + [str(a) for a in args]
    return run_quiet(argv, str(cwd), timeout_s=_GIT_TIMEOUT_S)


def _package_root(base: Path) -> Path | None:
    from core.plugin_packages import _looks_like_package
    if _looks_like_package(base):
        return base
    try:
        entries = [p for p in base.iterdir() if p.is_dir()]
    except OSError:
        return None
    for entry in entries:
        if _looks_like_package(entry):
            return entry
    return None


def _package_name(root: Path) -> str:
    from core.plugin_packages import _package_name
    return _package_name(root)


def _names(folder: Path, suffix: str) -> list[str]:
    if not folder.is_dir():
        return []
    try:
        return sorted(p.stem for p in folder.glob(suffix))
    except OSError:
        return []


def _skill_names(root: Path) -> list[str]:
    base = root / "skills"
    if not base.is_dir():
        return []
    out = []
    try:
        for entry in sorted(base.iterdir()):
            if not entry.is_dir():
                continue
            if (entry / "SKILL.md").exists() or (entry / "manifest.yaml").exists():
                out.append(entry.name)
    except OSError:
        pass
    return out


def _hook_events(root: Path) -> list[str]:
    for rel in ("hooks/hooks.json", "hooks.json"):
        path = root / rel
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:                                     # noqa: BLE001
            continue
        hooks = data.get("hooks") if isinstance(data, dict) else None
        if isinstance(hooks, dict):
            return sorted(str(k) for k in hooks)
    return []


def _mcp_servers(root: Path) -> list[str]:
    path = root / ".mcp.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:                                         # noqa: BLE001
        return []
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return sorted(str(k) for k in servers) if isinstance(servers, dict) else []


def describe(root: Path) -> dict:
    """按目录约定列出这个包会贡献什么。不执行代码。"""
    return {
        "name": _package_name(root),
        "path": str(root),
        "skills": _skill_names(root),
        "hooks": _hook_events(root),
        "mcp_servers": _mcp_servers(root),
        "agents": _names(root / "agents", "*.md"),
        "commands": _names(root / "commands", "*.md"),
    }


def _clone(url: str, dest: Path, ref: str = "") -> str:
    bad = _arg_ok(url, "地址")
    if bad:
        return bad
    if ref:
        bad = _arg_ok(ref, "ref")
        if bad:
            return bad
    args = ["clone", "--depth", "1"]
    if ref:
        args += ["--branch", str(ref)]
    args += [str(url), str(dest)]
    rc, out = _git(args, Path.cwd())
    if rc != 0:
        return "克隆失败：git 返回 %d：%s" % (rc, str(out or "").strip()[:600])
    return ""


def _commit(path: Path) -> str:
    rc, out = _git(["-C", str(path), "rev-parse", "--short", "HEAD"],
                   Path.cwd())
    return str(out or "").strip() if rc == 0 else ""


def _existing(name: str) -> Path | None:
    for base in (_ENABLED, _DISABLED):
        path = base / name
        if path.exists():
            return path
    return None


def preview_package(url: str, ref: str = "") -> dict:
    """克隆到临时目录并列出贡献；不安装、不执行。调用方负责清理。"""
    bad = _arg_ok(url, "地址")
    if bad:
        return _fail(bad)
    _STAGE.mkdir(parents=True, exist_ok=True)
    dest = _STAGE / ("preview-%d" % int(time.time() * 1000))
    why = _clone(url, dest, ref)
    if why:
        _rmtree(dest)
        return _fail(why)
    root = _package_root(dest)
    if root is None:
        _rmtree(dest)
        return _fail("这个仓库不像插件包（没有 plugin.json / skills / hooks / .mcp.json）。")
    try:
        info = describe(root)
        info["commit"] = _commit(dest)
        info["preview_dir"] = str(dest)
        return {"success": True, **info}
    except Exception as exc:                                  # noqa: BLE001
        _rmtree(dest)
        return _fail("读取插件包失败：%s: %s" % (type(exc).__name__, exc))


def _rmtree(path) -> None:
    """删目录。Windows 上 git 的对象文件是只读的，先去掉只读位再删。"""
    def _retry(func, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_retry)


def discard(preview_dir: str) -> None:
    """删掉一次预览留下的临时目录。只认自己的暂存区。"""
    if not preview_dir:
        return
    try:
        path = Path(preview_dir).resolve()
        base = _STAGE.resolve()
    except OSError:
        return
    if base == path or base not in path.parents:
        return
    _rmtree(path)


def install(url: str, ref: str = "", confirm: bool = False) -> dict:
    """先预览；`confirm=True` 时移动到停用区（不启用）。"""
    got = preview_package(url, ref)
    if not got.get("success"):
        return got
    if not confirm:
        discard(got.get("preview_dir") or "")
        return {"success": True, "installed": False, "preview": got,
                "note": "还没安装。确认上面这些贡献后，再带 confirm 调一次。"}
    name = str(got.get("name") or "").strip()
    if not _NAME_RE.match(name):
        name = re.sub(r"[^A-Za-z0-9_.-]", "-", name)[:64] or "plugin"
    if _existing(name) is not None:
        _rmtree(got.get("preview_dir") or "")
        return _fail("已经有一个叫 %r 的插件包；先移除或换一个名字。" % name)
    _DISABLED.mkdir(parents=True, exist_ok=True)
    target = _DISABLED / name
    try:
        shutil.move(got["preview_dir"], target)
    except Exception as exc:                                  # noqa: BLE001
        _rmtree(got.get("preview_dir") or "")
        return _fail("移动到插件目录失败：%s: %s" % (type(exc).__name__, exc))
    try:
        (target / _PROVENANCE).write_text(json.dumps({
            "url": url, "ref": ref, "commit": got.get("commit", ""),
            "installed_at": int(time.time()),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return {"success": True, "installed": True, "name": name,
            "enabled": False, "path": str(target),
            "note": "已安装到停用区。用 /plugins enable %s 启用，重启后生效。"
                    % name}


def _find(name: str) -> tuple[Path | None, bool]:
    key = str(name or "").strip()
    if not _NAME_RE.match(key):
        return None, False
    for base, enabled in ((_ENABLED, True), (_DISABLED, False)):
        path = base / key
        if path.is_dir():
            return path, enabled
    return None, False


def enable(name: str) -> dict:
    path, enabled = _find(name)
    if path is None:
        return _fail("没有这个插件包：%r" % name)
    if enabled:
        return {"success": True, "name": name, "enabled": True,
                "note": "已经是启用状态。"}
    _ENABLED.mkdir(parents=True, exist_ok=True)
    target = _ENABLED / path.name
    if target.exists():
        return _fail("启用区已有同名目录：%s" % target)
    shutil.move(str(path), str(target))
    return {"success": True, "name": name, "enabled": True,
            "note": "已启用；重启后技能 / 钩子 / MCP 才会装载。"}


def disable(name: str) -> dict:
    path, enabled = _find(name)
    if path is None:
        return _fail("没有这个插件包：%r" % name)
    if not enabled:
        return {"success": True, "name": name, "enabled": False,
                "note": "已经是停用状态。"}
    _DISABLED.mkdir(parents=True, exist_ok=True)
    target = _DISABLED / path.name
    if target.exists():
        return _fail("停用区已有同名目录：%s" % target)
    shutil.move(str(path), str(target))
    return {"success": True, "name": name, "enabled": False,
            "note": "已停用；重启后生效。"}


def update(name: str) -> dict:
    path, enabled = _find(name)
    if path is None:
        return _fail("没有这个插件包：%r" % name)
    before = _commit(path)
    rc, out = _git(["-C", str(path), "pull", "--ff-only"], Path.cwd())
    if rc != 0:
        return _fail("更新失败：git 返回 %d：%s"
                     % (rc, str(out or "").strip()[:600]))
    after = _commit(path)
    return {"success": True, "name": name, "enabled": enabled,
            "before": before, "after": after,
            "note": "已更新%s。" % ("；重启后生效" if enabled else "")}


def uninstall(name: str, confirm: bool = False) -> dict:
    path, enabled = _find(name)
    if path is None:
        return _fail("没有这个插件包：%r" % name)
    if confirm is not True:
        return _fail("移除会删掉整个插件目录；确认时带 confirm=True。")
    parent = path.parent.resolve()
    allowed = {_ENABLED.resolve(), _DISABLED.resolve()}
    if parent not in allowed:
        return _fail("目标不在插件目录里，已拒绝。")
    _rmtree(path)
    return {"success": True, "name": name, "enabled": enabled,
            "note": "已移除。"}


def list_installed() -> list[dict]:
    out: list[dict] = []
    for base, enabled in ((_ENABLED, True), (_DISABLED, False)):
        if not base.is_dir():
            continue
        try:
            entries = sorted(p for p in base.iterdir() if p.is_dir())
        except OSError:
            continue
        for entry in entries:
            root = _package_root(entry) or entry
            row = describe(root)
            row["path"] = str(entry)
            row["enabled"] = enabled
            row["commit"] = _commit(entry)
            out.append(row)
    return out
