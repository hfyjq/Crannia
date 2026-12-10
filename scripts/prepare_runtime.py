#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""自带 Python 运行时 —— 下载 / 校验 / 组装 / 事务落地。

    .venv/Scripts/python.exe scripts/prepare_runtime.py --target linux-x64
    .venv/Scripts/python.exe scripts/prepare_runtime.py --smoke    # 只跑冒烟
    .venv/Scripts/python.exe scripts/prepare_runtime.py --no-smoke # 备好但不跑

## 一句话

把锁文件里锁住的那个解释器，逐字节核对哈希之后，组装到
`apps/desktop/runtime/primary-runtime/`，并写一份 `runtime.json`
（谁在里面 + `payloadDigest`）。

一个 target 一把锁（`--target` 选；`win-x64` 沿用旧名
`primary-runtime-lock.json`，别的加后缀）。判 `target` 不判
`os.name` —— 包的布局是"给谁的"，不是"在哪台机器上组装的"。

## 八条判据（逐条落在这里）

| # | 判据 | 落在哪 |
|---|---|---|
| 1 | 锁文件钉解释器（换版本只改锁，不改代码） | `load_lock` / `asset_*` |
| 2 | 内容寻址下载缓存（键 = sha256，命中就不重下） | `download` |
| 3 | 无执行组装（从不跑 pip / 从不 exec 任何东西） | `assemble` 全程只有解包与写文件 |
| 4 | `runtime.json` + `payloadDigest` | `payload_digest` / `assemble` |
| 5 | 事务式落地（`.previous` 回滚） | `land` |
| 6 | `extraResources`（asar 之外） | 归桌面壳（本脚本只管产出那个目录） |
| 7 | 拒符号链接 | `_tar_filter` |
| 8 | 只读工具 | 全程 `urllib` / `tarfile` / `json`，没有第三方依赖 |

## 两条下载路（都是官方源，不碰第三方代理）

`github.com` 不可达，而 `api.github.com` 与
`release-assets.githubusercontent.com` 可达。-> 先试常规的
`github.com/.../releases/download/...`，不行再走 release-assets API
（`api.github.com/.../releases/assets/<id>` + `Accept: application/octet-stream`，
它 302 到 `release-assets.githubusercontent.com`）。两条路拿的是同一个字节，
而哈希是唯一的验收判据 —— 所以走哪条都不影响正确性。

## 两处如实记

1. 锁里的 wheel 表（条数以锁文件为准；2026-11-28 是 157 / 155）：
   同一条内容寻址 + 同一个无执行解包装出 `site-packages`，`runtime.json` 里
   记着逐包的 `pythonPackages`。表空了就打不出能跑的包（只有解释器，
   没有 `flask` / `mcp` / `openpyxl` 那些）—— 脚本会出声。
2. 本机开发环境是 3.13.6，而 standalone 只出最新补丁（锁里是 3.13.16）——
   跟大版本对齐、不跟补丁号对齐。这一处差异是有意的。

ASCII-only 输出（Windows 控制台默认 GBK）。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import marshal
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_LOCK = _ROOT / "apps" / "desktop" / "primary-runtime-lock.json"
#: 组装产物（桌面壳的 `extraResources` 就指这里）。
RUNTIME_DIR = _ROOT / "apps" / "desktop" / "runtime" / "primary-runtime"
#: 内容寻址下载缓存（键 = sha256）。
CACHE_DIR = _ROOT / "apps" / "desktop" / ".runtime-cache"

_RELEASE_BASE = "https://github.com/astral-sh/python-build-standalone/releases/download"

#: `锁["target"]` → `runtime.json` 里的 `(platform, arch)`。
#:
#: 只列真有产物的那几格。此前这里是
#: `"win32" if "windows" in pythonTarget else "darwin"` —— 一个 `else` 把
#: 任何未知目标（包括 linux）都标成 `darwin`，而这份 `runtime.json`
#: 只在装好的机器上才被看见（平台矩阵与实际不一致）。
#:
#: 加一格的前提是同时有那三样：`vendor/ripgrep/<平台>-<架构>/` 的二进制 ·
#: 该平台的 Electron 构建 · 该平台的安装器。差一样就别加 ——
#: 说不出来的支持等于没支持，而说了却做不到的东西会一路绿灯发出去。
_TARGET_PLATFORM = {
    "win-x64": ("win32", "x64"),
    "linux-x64": ("linux", "x64"),
}

#: 每个 target 的解释器包内部布局（一处定义）。
#:
#: 为什么不能拿构建机的 `os.name` 判：在 Windows 上给 Linux 组装时
#:   `os.name` 是 `nt`，而包里是 POSIX 布局 —— 判据必须是"包是给谁的"。
#: `python-build-standalone` 的两种布局：
#:   Windows: `<root>/python.exe` + `<root>/Lib/site-packages` + `<root>/Scripts`
#:   POSIX:   `<root>/bin/python3` + `<root>/lib/python3.X/site-packages` + `<root>/bin`
_TARGETS: dict[str, dict] = {
    "win-x64": {
        "platform": "win32", "arch": "x64",
        "exe": "python.exe",
        "site": "Lib/site-packages",
        "scripts": "Scripts",
        "py_tag": "",                      # Windows 布局不带版本号
        "prune_dirs": (
            ("Lib/idlelib", "IDLE 是编辑器，运行期不加载（1.2 MB / 90 文件）"),
            ("Lib/turtledemo", "Turtle 的演示脚本"),
            ("Lib/ensurepip", "自带一份 pip 的 wheel，只有『首次引导虚拟环境』用"),
            ("Lib/venv", "我们不创建虚拟环境"),
            ("Lib/pydoc_data", "`pydoc` 的文档数据"),
            ("Lib/test", "CPython 自带测试套件"),
            ("include", "C 头文件 —— 只有编译扩展才要（1.8 MB / 264 文件）"),
            ("libs", "Windows 的 .lib 导入库，同理"),
            ("Lib/site-packages/pythonwin", "pywin32 的 IDE；我们要的是它的 `win32*` API"),
            # Tcl/Tk：壳是 Electron，后端与 TUI 都没有 tkinter 读者
            #   （后端那条 `browse-folder` 已删；绘图是 Agg）。
            ("Lib/tkinter", "Tk 界面库 —— 没有读者"),
            ("tcl", "Tcl/Tk 的运行期数据（1270 个文件）—— 没有读者"),
        ),
        "prune_files": ("Scripts/magika.exe",),
        #: 版本号跟着 Python 走（3.13 是 tcl86t / tk86t），用通配不写死。
        "prune_globs": ("DLLs/_tkinter*.pyd",
                        "DLLs/tcl8*.dll", "DLLs/tk8*.dll",
                        "DLLs/tcl9*.dll", "DLLs/tk9*.dll"),
    },
    "linux-x64": {
        "platform": "linux", "arch": "x64",
        "exe": "bin/python3",
        "site": "",                        # 带版本号，组装时按实际目录认（见 _site_dir）
        "scripts": "bin",
        "py_tag": "",                      # 同上；`lib/python3.X` 组装时探出来
        "prune_dirs": (
            ("lib/python3.13/idlelib", "IDLE 是编辑器，运行期不加载"),
            ("lib/python3.13/turtledemo", "Turtle 的演示脚本"),
            ("lib/python3.13/ensurepip", "自带一份 pip 的 wheel"),
            ("lib/python3.13/venv", "我们不创建虚拟环境"),
            ("lib/python3.13/pydoc_data", "`pydoc` 的文档数据"),
            ("lib/python3.13/test", "CPython 自带测试套件"),
            ("include", "C 头文件 —— 只有编译扩展才要"),
        ),
        "prune_files": (),                 # Windows 的 magika.exe 在 Linux 布局里是 bin/magika
        #: Tcl/Tk 与 Windows 同一条判据；目录名随版本走，用通配。
        "prune_globs": ("lib/python3.*/tkinter",
                        "lib/python3.*/lib-dynload/_tkinter*.so",
                        "lib/tcl8*", "lib/tk8*", "lib/tcl9*", "lib/tk9*",
                        "lib/libtcl*.so*", "lib/libtk*.so*"),
    },
}

#: 锁文件名：一个 target 一把锁（`win-x64` 沿用旧名，别的加后缀）。
def lock_path(target: str) -> Path:
    if target == "win-x64":
        return _LOCK
    return _LOCK.with_name(_LOCK.stem + ".%s.json" % target)


def target_platform(target: str) -> tuple[str, str]:
    """`target` → `(platform, arch)`；不认识就当场拒，不猜。"""
    got = _TARGET_PLATFORM.get(target)
    if got is None:
        raise SystemExit(
            "锁里的 target=%r 没有平台映射（已知：%s）—— 不许猜："
            "猜错的 platform 只会写在装好那台机器的 runtime.json 里。"
            % (target, ", ".join(sorted(_TARGET_PLATFORM))))
    return got


# ----------------------------------------------------------------------
# 1. 锁
# ----------------------------------------------------------------------

def load_lock(path: Path = _LOCK) -> dict:
    """读锁。校验它是这个脚本认得的形状（`format`），别拿一份陌生的当自己的。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    #: 2 = 2026-12-09 的瘦身规则变了（Tcl/Tk + jieba 可选子模块）；
    #:   读法没变，所以 1 也继续认 —— 但别拿一份陌生的当自己的。
    if raw.get("format") not in (1, 2):
        raise SystemExit("锁文件 format=%r —— 这个脚本只认 1 / 2" % raw.get("format"))
    for key in ("target", "pythonVersion", "pythonRelease", "pythonTarget",
                "flavor", "sha256"):
        if not raw.get(key):
            raise SystemExit("锁文件缺 %r" % key)
    return raw


def asset_filename(lock: dict) -> str:
    return "cpython-%s+%s-%s-%s.tar.gz" % (
        lock["pythonVersion"], lock["pythonRelease"],
        lock["pythonTarget"], lock["flavor"])


def asset_urls(lock: dict) -> list[str]:
    """两条官方路，按顺序试（第一条不成再第二条）。"""
    name = asset_filename(lock)
    urls = ["%s/%s/%s" % (_RELEASE_BASE, lock["pythonRelease"], name)]
    if lock.get("assetId"):
        urls.append("https://api.github.com/repos/astral-sh/"
                    "python-build-standalone/releases/assets/%s" % lock["assetId"])
    return urls


# ----------------------------------------------------------------------
# 2. 下载（内容寻址 + 逐字节核对）
# ----------------------------------------------------------------------

def _fetch(url: str, *, accept: str | None = None, timeout: int = 180) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "crannia-prepare-runtime"})
    if accept:
        req.add_header("Accept", accept)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def download(lock: dict, cache_dir: Path = CACHE_DIR) -> Path:
    """把锁住的那个资产交出来（必要时先下）。

    内容寻址：缓存文件名就是它的 sha256 -> 命中即用，且照样再核对一遍
    （缓存被谁改过、被磁盘坏了，都当场现形）。
    哈希是唯一的验收判据 —— 走哪条路、经过谁，都不影响正确性。
    """
    want = lock["sha256"]
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache_dir / want
    if dest.exists():
        got = _sha256_of(dest.read_bytes())
        if got == want:
            print("[runtime] 缓存命中：%s" % dest.name[:16])
            return dest
        print("[runtime] 缓存内容与锁不符（%s）—— 丢掉重下" % got[:16])
        dest.unlink()

    last_err = None
    for url in asset_urls(lock):
        host = url.split("/")[2]
        try:
            print("[runtime] 下载 %s …" % host)
            accept = ("application/octet-stream" if "api.github.com" in host else None)
            data = _fetch(url, accept=accept)
        except Exception as exc:                                # noqa: BLE001
            last_err = "%s: %s" % (host, exc)
            print("[runtime]   %s 不成（%s）" % (host, type(exc).__name__))
            continue
        got = _sha256_of(data)
        if got != want:
            raise SystemExit("[runtime] **哈希不符**！\n  想要 %s\n  拿到 %s\n"
                             "（来源：%s）—— 这一份不许用。" % (want, got, url))
        tmp = dest.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        print("[runtime] 下好并核对通过：%.1f MB" % (len(data) / 1048576.0))
        return dest

    raise SystemExit("[runtime] 两条官方路都下不来：%s" % last_err)


# ----------------------------------------------------------------------
# 3. 无执行组装
# ----------------------------------------------------------------------

def _tar_filter(member, dest: str):
    """链接只许指在包内（判据 7）。

    组装阶段没有执行任何东西，链接是这条路线上唯一能翻出围栏的动作。
    原来这里"链接一律拒"—— 那是把 Windows 包当成了全貌：POSIX 布局的
    `bin/` 里 `python3 -> python3.13` 这类包内链接是发行的标准形态，
    一律拒等于 Linux 根本组装不出来。判据收紧成它本来的意图：

    - 目标是绝对路径 -> 拒（指到盘上去）；
    - 目标解出来越出包根 -> 拒（`../../..` 那一族）；
    - 指在包内的 -> 放行。

    放行的依据是 tar 头里声明的 `linkname`（没解包就判了），
    不是解出来再查 —— 拒要发生在"落地"之前。
    `..` 与绝对路径成员本身由 `tarfile` 的 `data` 过滤器挡（Python 3.12+），
      这里只补它不挡的那一格。
    """
    if member.issym() or member.islnk():
        name = member.linkname or ""
        if name.startswith("/"):
            raise SystemExit("[runtime] 压缩包里的链接指向绝对路径，拒：%s -> %s"
                             % (member.name, name))
        root = Path(dest).resolve()
        here = (root / member.name).parent
        if not (here / name).resolve().is_relative_to(root):
            raise SystemExit("[runtime] 压缩包里的链接越出包根，拒：%s -> %s"
                             % (member.name, name))
    if member.name.startswith("/") or ".." in Path(member.name).parts:
        raise SystemExit("[runtime] 压缩包里的成员路径越界，拒：%s" % member.name)
    member = tarfile.data_filter(member, dest)
    return member


def extract_python(archive: Path, dest: Path, target: str) -> Path:
    """把解释器解到 *dest*。返回包内根目录（`python/` 的上一层）。"""
    spec = _TARGETS[target]
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tf:
        tf.extractall(dest, filter=_tar_filter)
    roots = [p for p in dest.iterdir() if p.is_dir()]
    if len(roots) != 1:
        raise SystemExit("[runtime] 压缩包里应当**恰好一个**顶层目录，实得 %d 个"
                         % len(roots))
    exe = roots[0] / spec["exe"]
    if not exe.exists():
        raise SystemExit("[runtime] 解出来的目录里没有解释器：%s" % exe)
    return roots[0]


#: wheel 里 `*.data/<scheme>/` 那几种安装路径 -> 各自该落到哪儿。
#:
#: 不能只认 `scripts`：把 161 个 wheel 摆出来一看，
#:   **`fonttools` 带 `*.data/data/share/man/man1/ttx.1`**
#:「拒」的那条路会当场拦住整条组装链。
#: 判据是先数分支（161 个 wheel 里只有两种 scheme：`scripts` 6 处 · `data` 1 处）
#:   —— 而不是"把规则放宽到能过为止"。所以这里是把 wheel 规范里那四种补齐，
#:   而且各自落到它该去的地方（`sys.prefix` 那几个标准位置），
#:   不认识的 scheme 仍然拒（那才是"装它要执行点什么"的那一类）。
#:
#: `scripts` 必须落到 `sys.prefix/Scripts` —— 丢进 `site-packages`
#:   会变成 `…data/scripts/x` 这样的垃圾路径。
#:   这条语义进 `payload_digest`（有读者钉着）。
_WHEEL_SCHEMES = ("purelib", "platlib", "scripts", "data")


def _wheel_dest(scheme: str, rest: str, site_packages: Path, prefix: Path,
                target: str) -> Path:
    """wheel 里那一段该落到哪儿（一处定义）。判 target 不判 `os.name` ——
    在 Windows 上给 Linux 组装时 `os.name` 会说谎。"""
    spec = _TARGETS[target]
    if scheme in ("purelib", "platlib"):
        return site_packages / rest
    if scheme == "scripts":
        return prefix / spec["scripts"] / rest
    return prefix / rest                      # `data` -> 相对 `sys.prefix`


def unpack_wheel(path: Path, site_packages: Path, prefix: Path | None = None,
                 target: str = "win-x64") -> None:
    """把一个 wheel 解到 *site-packages* —— 不跑 pip、不 exec（判据 3）。

    三种成员分别落位（见 `_WHEEL_SCHEMES`）：
      普通成员 -> `site-packages`；`*.data/{purelib,platlib}/` -> `site-packages`；
      `*.data/scripts/` -> `prefix/Scripts`；`*.data/data/` -> `prefix/`。
    认不出的 scheme 一律拒 —— 别的方案意味着"装它要执行点什么"，
      而这条路从不执行任何东西。拒，而不是装作没看见。

    *prefix* 不给就按 `site_packages` 推（`<prefix>/Lib/site-packages` -> `<prefix>`）。
    """
    prefix = prefix or site_packages.parent.parent
    site_packages.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue                  # 目录条目没有安装路径可言（fonttools 4.68 起带）
            parts = info.filename.split("/")
            if len(parts) > 1 and parts[0].endswith(".data") and parts[1]:
                if parts[1] not in _WHEEL_SCHEMES:
                    raise SystemExit("[runtime] wheel 要求不支持的安装路径：%s"
                                     % info.filename)
            if (info.external_attr >> 16) & 0xA000 == 0xA000:    # 符号链接
                raise SystemExit("[runtime] wheel 里带链接，拒：%s" % info.filename)
        for info in zf.infolist():
            if info.is_dir():
                continue
            parts = info.filename.split("/")
            if len(parts) > 1 and parts[0].endswith(".data"):
                dest = _wheel_dest(parts[1], "/".join(parts[2:]), site_packages,
                                   prefix, target)
            else:
                dest = site_packages / info.filename
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)


def unpack_sdist(path: Path, site_packages: Path, packages: list[str]) -> None:
    """把一个 sdist 里点名的那几个顶层目录取进 *site-packages*。

    为什么是"点名"而不是"通用地解"：通用地解一个 sdist 等于跑它的构建脚本
      （`setup.py`），而这条路从不执行任何东西（判据 3），那就只能靠声明：
      锁里那一条自带 `"packages": [...]`，说的是"这个压缩包里哪几个目录是 import 包"。
      没声明就拒（不是猜、不是跳过）—— 猜错的症状是"打包之后某个功能才崩"。

    取的时候剥掉第一层目录（sdist 的约定：`jieba-0.42.1/jieba/...`），
      并且只搬声明过的那几个（`setup.py` / `test/` / `PKG-INFO` 一律不要 ——
      它们不是运行期需要的东西，进 site-packages 只会被 `import` 撞上）。
    同 `unpack_wheel`：带链接就拒。
    """
    if not packages:
        raise SystemExit("[runtime] sdist 那一条没有声明 `packages`：%s" % path.name)
    site_packages.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path) as tf:
        members = tf.getmembers()
        for m in members:
            if m.issym() or m.islnk():
                raise SystemExit("[runtime] sdist 里带链接，拒：%s" % m.name)
        tops = {m.name.split("/")[0] for m in members if m.name}
        if len(tops) != 1:
            raise SystemExit("[runtime] sdist 的第一层不是一个目录：%r" % sorted(tops))
        root = tops.pop() + "/"
        picked = [m for m in members
                  if m.name.startswith(root)
                  and m.name[len(root):].split("/")[0] in packages]
        found = {m.name[len(root):].split("/")[0] for m in picked if m.name != root}
        missing = sorted(set(packages) - found)
        if missing:
            #: 声明的目录在包里不存在，拒。装上了而少一个包 =
            #:   运行期 `ImportError`，而那时已经离出错点很远了。
            raise SystemExit("[runtime] sdist 里没有声明的那几个目录：%r（有：%r）"
                             % (missing, sorted(found)))
        for m in picked:
            tf.extract(m, site_packages, filter="data")
            moved = site_packages / m.name
            dest = site_packages / m.name[len(root):]
            dest.parent.mkdir(parents=True, exist_ok=True)
            if moved != dest:
                os.replace(moved, dest)
        #: 剥完第一层之后那个空壳（`jieba-0.42.1/`）—— 留着它也没有害处，
        #: 但 site-packages 里多一个不是包名的目录会让人以为"少装了什么"。
        shutil.rmtree(site_packages / root.rstrip("/"), ignore_errors=True)


def payload_digest(lock: dict) -> str:
    """这份产物是什么的哈希 —— 由锁住的输入算出来（不是结果目录的哈希）。

    为什么不用"结果目录的哈希"：那样每次重建都会变（mtime / 顺序），
      而它要回答的是"输入变了没有" -> 变了就该重装。
    蓝本逐字：改了组装方式但锁没变时，要把 `format` 加一。

    摘要必须覆盖两处容易漏掉的输入，漏了会让摘要变假：
      ① 每一条不再只取 `sha256` —— 连 `kind` / `packages` / `url` 一起进摘要。
         只取哈希的话，「把一条从 wheel 改成 sdist（或反过来）」摘要不变，
         而产物的字节已经不同了（`payloadDigest` 就成了一句假话）。
      ② 加 `pythonPackages`（那张人读的版本表）—— 它是锁的一部分，
         进摘要才能保证"锁里写的版本"与"装进去的字节"是同一次事实。
    """
    return hashlib.sha256(json.dumps({
        "format": lock["format"],
        "target": lock["target"],
        "pythonVersion": lock["pythonVersion"],
        "pythonRelease": lock["pythonRelease"],
        "pythonTarget": lock["pythonTarget"],
        "flavor": lock["flavor"],
        "sha256": lock["sha256"],
        "wheels": [{k: w.get(k) for k in ("sha256", "kind", "packages", "url")}
                   for w in (lock.get("wheels") or [])],
        "pythonPackages": lock.get("pythonPackages") or {},
    }, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def fetch_wheels(lock: dict, cache_dir: Path = CACHE_DIR) -> int:
    """把 `wheels` 表里那些字节取进缓存（键 = sha256）—— 回新下几个。

    与解释器那条同一台机器：内容寻址 + 逐字节核对 + 命中也再核一遍。
      走哪条路、经过谁都不影响正确性 —— 哈希是唯一的验收判据。

    只认官方主机（`files.pythonhosted.org`）—— 一个第三方镜像的地址进了锁，
      就等于把供应链换成它了。这条在取的那一侧再判一次（不只靠
      `scripts/pin_wheels.py` 那一侧判）：锁是可以被人手改的，
      而"手改过的锁"正是这条判据要防的那一种。
    """
    wheels = lock.get("wheels") or []
    if not wheels:
        print("[runtime] wheel 表是空的 —— 跳过（先跑 `scripts/pin_wheels.py`）")
        return 0
    cache_dir.mkdir(parents=True, exist_ok=True)
    fetched = 0
    for w in wheels:
        want = str(w.get("sha256") or "")
        url = str(w.get("url") or "")
        if not want or not url:
            raise SystemExit("[runtime] 锁里这一条缺 sha256/url：%r" % (w,))
        host = url.split("/")[2] if "://" in url else ""
        if host not in _ALLOWED_WHEEL_HOSTS:
            raise SystemExit("[runtime] **wheel 地址不是官方主机**（%s）：%s"
                             % (host, url))
        dest = cache_dir / want
        if dest.exists():
            if _sha256_of(dest.read_bytes()) == want:
                continue
            print("[runtime] 缓存内容与锁不符（%s）—— 丢掉重下" % w.get("name"))
            dest.unlink()
        data = _fetch(url)
        got = _sha256_of(data)
        if got != want:
            raise SystemExit("[runtime] **哈希不符**！%s\n  想要 %s\n  拿到 %s\n"
                             "（来源：%s）—— 这一份不许用。"
                             % (w.get("name"), want, got, url))
        tmp = dest.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        fetched += 1
    print("[runtime] wheel 缓存：%d 条（这次新下 %d 条）" % (len(wheels), fetched))
    return fetched


def _site_dir(py_root: Path, target: str) -> Path:
    """包内根 -> `site-packages` 的实际路径。

    Windows 布局是写死的（`Lib/site-packages`）；POSIX 的 `lib/python3.X`
    带版本号，按解出来的实况认 —— 认不出就拒（猜错的症状是依赖全落错层，
    而冒烟那一关过不了，但离出错点已经隔了一整次打包）。
    """
    if target == "win-x64":
        return py_root / "Lib" / "site-packages"
    cands = sorted(py_root.glob("lib/python3.*/site-packages"))
    if len(cands) != 1:
        raise SystemExit("[runtime] POSIX 布局里 site-packages 认不出（实得 %d 个）：%s"
                         % (len(cands), [str(c) for c in cands]))
    return cands[0]


def assemble(lock: dict, archive: Path, out_dir: Path = RUNTIME_DIR,
             *, prune: bool = True, tiktoken: bool = True,
             aggregate: bool = True) -> dict:
    """组装到临时目录，再事务式落地（判据 5）。返回那份 `runtime.json`。"""
    target = lock["target"]
    spec = _TARGETS[target]
    staging = Path(tempfile.mkdtemp(prefix="lv-runtime-"))
    try:
        root = extract_python(archive, staging / "unpacked", target)
        payload = staging / "payload"
        payload.mkdir(parents=True)
        py_root = payload / "python"
        shutil.move(str(root), str(py_root))
        site = _site_dir(py_root, target)

        wheels = lock.get("wheels") or []
        n_sdist = 0
        for w in wheels:
            blob = CACHE_DIR / w["sha256"]
            if not blob.exists():
                #: 出声且拒 —— 静默跳过会让产物少文件而看不出来
                #:   （静默少一个 = 让人以为装上了）。缺的先跑一次下载。
                raise SystemExit("[runtime] 锁里的 wheel 不在缓存里：%s(%s)"
                                 % (w.get("name"), w["sha256"][:16]))
            if w.get("kind") == "sdist":
                unpack_sdist(blob, site, w.get("packages") or [])
                n_sdist += 1
            else:
                unpack_wheel(blob, site, py_root, target)
        if wheels:
            print("[runtime] 解包 %d 个依赖（无执行；其中 sdist %d 条）"
                  % (len(wheels), n_sdist))

        #: 两件都在落地之前做（`prune_runtime` 判据 ②）：
        #:   ① 词表随包走（否则安装版第一次用模型要联网下载）
        #:   ② 瘦身（装出来的包因此少三成文件 —— 安装速度按文件数付费）
        token_info = vendor_tiktoken_cache(payload) if tiktoken else {"skipped": True}
        prune_info = prune_runtime(payload, target) if prune else {"skipped": True}
        #: 聚合在瘦身后（测试目录 / .pyc 已经删掉，zip 里不会带它们）。
        aggregate_info = (aggregate_pure_python(payload, target, lock=lock)
                          if aggregate else {"skipped": True})

        plat, arch = target_platform(lock["target"])
        manifest = {
            "format": lock["format"],
            "target": lock["target"],
            "platform": plat,
            "arch": arch,
            "pythonVersion": lock["pythonVersion"],
            "pythonRelease": lock["pythonRelease"],
            "flavor": lock["flavor"],
            "payloadDigest": payload_digest(lock),
            "pythonPackages": lock.get("pythonPackages") or {},
            #: 这张表空着是个事实，不是没写 —— 下游（桌面壳 / 冒烟）据此出声。
            "wheelCount": len(wheels),
            "readyToRunFramework": bool(wheels),
            #: 「这个包里删掉了什么、为什么」—— 没有这一格，下一次有人问
            #:   "包里怎么少了个 idlelib" 就没人答得上来。
            "prune": prune_info,
            #: 「哪些纯 Python 包被收进了 zip、省了多少文件」—— 文件数是安装耗时的
            #:   主因，所以这份读数要写进产物，下一次有人问"为什么少了 15k 文件"能答。
            "aggregate": aggregate_info,
            "tiktokenCache": token_info,
        }
        (payload / "runtime.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        land(payload, out_dir)
        return manifest
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _replace_with_retry(src: Path, dst: Path, *, attempts: int = 20,
                        delay: float = 1.5) -> None:
    """改名，拿不到就等一会儿再试。

    Windows 上刚写完/正在被扫描的大目录会被短暂占用（`PermissionError: WinError 5`）。
    判据不是"永不失败"：试满还拿不到就照抛 —— 不许把失败当成成功。
    """
    last: OSError | None = None
    for _ in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last = exc
            time.sleep(delay)
    assert last is not None
    raise last


def land(payload: Path, out_dir: Path) -> None:
    """事务式落地（判据 5）—— 旧的那份改名成 `.previous`，不是删掉。

    判据是"换到一半失败时不许两边都没有"：先 `rm -rf` 再拷的话，
      中途断电/报错就什么都没有了（而用户那边正开着一个应用）。
    天上掉下来的好处：运行中的 exe 不能删、但能改名（Windows）——
      这正是桌面壳那边"应用在跑也换得掉"的同一条判据。
    """
    prev = out_dir.with_name(out_dir.name + ".previous")
    if prev.exists():
        shutil.rmtree(prev)
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    if out_dir.exists():
        _replace_with_retry(out_dir, prev)
    try:
        shutil.move(str(payload), str(out_dir))
    except Exception:
        if prev.exists() and not out_dir.exists():
            _replace_with_retry(prev, out_dir)   # 回滚
        raise
    #: 成了才清（失败那条路上它是唯一的一份）。
    if prev.exists():
        shutil.rmtree(prev, ignore_errors=True)


# ----------------------------------------------------------------------
# 4. 瘦身（构建期删；落地前跑，所以装出来的包从一开始就少这些文件）
# ----------------------------------------------------------------------

#: 点名的二进制等 per-target 清单进了 `_TARGETS[target]["prune_files"]`。
#: 两种布局共用的一条：包自带的测试目录整个删。
PRUNE_PKG_SUBDIRS = ("tests", "test")

#: 嵌套的 `tests/` 也删 —— 旧规则只到 `site/<包>/tests` 这一层，
#:   `numpy/lib/tests` 这类漏在包里（普查：499 个文件）。
#:   `testing/` 不在此列：`numpy/testing` / `matplotlib/testing` 是运行时模块，
#:   只删它里面的 `tests/`，不删它自己。
NESTED_TEST_DIRS = ("tests", "test")

#: 只服务「构建 / 编译 / 类型检查」的文件，运行期没有读者
#:   （普查：`.pyi` 648 · `py.typed` 117 · 构建产物 260）。
#:   判据不是"看着没用"，是"运行期没有任何一条路会打开它"：
#:   类型桩只给类型检查器；头文件 / 导入库 / Fortran / Cython 源只给编译。
PRUNE_DEV_SUFFIXES = (".pyi", ".h", ".lib", ".f90", ".pxi",
                      ".c", ".cpp", ".pyx")
PRUNE_DEV_NAMES = ("py.typed",)

#: 站点包里的可选子模块 —— 判据是「我们只调这一条 API，它不 import 其余」。
#:   jieba：全仓只用 `jieba.cut`（`core/retriever.py` / `bus/registry.py`），
#:   词性标注 / 关键词 / LAC 模型都没有读者，却占 29 MB。
PRUNE_SITE_DIRS = (
    ("jieba/lac_small", "jieba 的 LAC 模型 —— 只用 jieba.cut"),
    ("jieba/posseg", "jieba 的词性标注 —— 没有读者"),
    ("jieba/analyse", "jieba 的关键词/摘要 —— 没有读者"),
)
#: pip 不删：`run_command` 允许模型跑 `pip install`（服务端有专门的审批规则），
#:   而装进自带运行时是它唯一的一条路。874 个文件（10.7 MB）买这个能力，值。


def _measure(path: Path) -> tuple[int, int]:
    n = s = 0
    if path.is_file():
        try:
            return 1, path.stat().st_size
        except OSError:
            return 0, 0
    for dp, dn, fn in os.walk(path):
        for f in fn:
            try:
                s += os.path.getsize(os.path.join(dp, f))
                n += 1
            except OSError:
                pass
    return n, s


def prune_runtime(payload: Path, target: str) -> dict:
    """删掉运行期用不到的东西，回一份读数（进了 `runtime.json`）。

    三条判据：
      ① 只删"说得清谁不用它"的 —— 说不出理由的先留着。清单按 target 走
         （`_TARGETS[target]["prune_dirs"]`），因为两种布局的路径本来就不同。
         反例是"看着没 import、其实是别的包的声明依赖"那一类：先查反向依赖再动。
         `kubernetes` / `scipy` / `scikit-learn` 今天不在 `requirements.txt` 里，
         是因为没人用它们 —— 不是因为体积。
      ② 在落地之前删 —— 删完的东西不经过 `land()` 的事务，少一次失败面。
      ③ 删了什么要写进产物（`runtime.json.prune`）—— 否则下一次有人问
         "包里怎么少了个 idlelib"，没人答得上来。
    """
    py = payload / "python"
    spec = _TARGETS[target]
    detail: list[dict] = []
    removed_files = removed_bytes = 0

    def _rm(path: Path, why: str) -> None:
        nonlocal removed_files, removed_bytes
        if not path.exists():
            return
        n, s = _measure(path)
        try:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink()
        except OSError:
            return
        removed_files += n
        removed_bytes += s
        detail.append({"path": str(path.relative_to(payload)).replace("\\", "/"),
                       "files": n, "bytes": s, "why": why})

    for rel, why in spec["prune_dirs"]:
        _rm(py / rel, why)
    for rel in spec["prune_files"]:
        _rm(py / rel, "命令行二进制，运行期不走它")
    #: 通配删除（目录名 / DLL 名带版本，写死会随 Python 升级失配）。
    for pattern in spec.get("prune_globs", ()):
        for hit in sorted(py.glob(pattern)):
            _rm(hit, "与 Tcl/Tk 有关 —— 没有读者（见 prune_dirs 那条）")

    site = _site_dir(py, target)
    if site.is_dir():
        for rel, why in PRUNE_SITE_DIRS:
            _rm(site / rel, why)
        for pkg in sorted(site.iterdir()):
            if not pkg.is_dir():
                continue
            for name in PRUNE_PKG_SUBDIRS:
                _rm(pkg / name, "包自带的测试")
            #: 嵌套测试目录（`numpy/lib/tests` / `win32comext/*/test` 这一层）——
            #:   只认名字恰好是 `tests` / `test` 的目录；`testing/` 是运行时
            #:   模块（`numpy/testing`），不能动。
            for nested in sorted({p for name in NESTED_TEST_DIRS
                                  for p in pkg.rglob(name)}):
                if nested.is_dir():
                    _rm(nested, "包自带的嵌套测试")

        #: 开发期文件（类型桩 / 头文件 / 构建源）—— 按规则聚合计数，
        #:   不逐条写 `runtime.json`（同下面 `.pyc` 那一块）。
        dev_slots: dict[str, list[int]] = {}
        for dp, _dn, fn in os.walk(site):
            for f in fn:
                low = f.lower()
                if low in PRUNE_DEV_NAMES:
                    label = "**/" + low
                elif low.endswith(PRUNE_DEV_SUFFIXES):
                    label = "**/*" + low[low.rfind("."):]
                else:
                    continue
                p = Path(dp) / f
                try:
                    size = p.stat().st_size
                    p.unlink()
                except OSError:
                    continue
                slot = dev_slots.setdefault(label, [0, 0])
                slot[0] += 1
                slot[1] += size
        for label, (n, s) in sorted(dev_slots.items()):
            removed_files += n
            removed_bytes += s
            detail.append({"path": label, "files": n, "bytes": s,
                           "why": "开发期文件，运行期没有读者"})

    #: `.pyc` 单独数（一万多个，逐条进 detail 会把 runtime.json 撑成大文件）。
    pyc_n = pyc_s = 0
    for dp, dn, fn in os.walk(py):
        for f in fn:
            if f.endswith(".pyc"):
                p = Path(dp) / f
                try: pyc_s += p.stat().st_size; pyc_n += 1
                except OSError: pass
    if pyc_n:
        for dp, dn, fn in os.walk(py, topdown=False):
            for f in fn:
                if f.endswith(".pyc"):
                    try: (Path(dp) / f).unlink()
                    except OSError: pass
            if Path(dp).name == "__pycache__":
                try: Path(dp).rmdir()
                except OSError: pass
        removed_files += pyc_n
        removed_bytes += pyc_s
        detail.append({"path": "**/*.pyc", "files": pyc_n, "bytes": pyc_s,
                       "why": "编译缓存，首次 import 会自己生成"})

    print("[runtime] 瘦身：删 %d 个文件 / %.1f MB"
          % (removed_files, removed_bytes / 1e6))
    return {"files": removed_files, "bytes": removed_bytes, "rules": detail}


# ----------------------------------------------------------------------
# 4b. 聚合：纯 Python 包收进一个 zip（zipimport）
# ----------------------------------------------------------------------
#
# 判据（2026-11-29）：安装耗时由文件数主导，不由字节数主导。
#   实测（出处见 `更新链改进-设计-2026-11-15.md` §3）：一份同类桌面版
#   1.37 GB / 7,234 个文件；我们 923 MB / 29,667 个；一份单文件 CLI 403 MB
#   一个文件。
#   我们 site-packages 的 26,715 个文件里，22,066 个是纯 Python 包 ——
#   其中 lark_oapi（11,116）· anthropic（2,294）· openai（1,820）三个就占 15,230；
#   再加 tzdata / openpyxl / pypdf / dns / pygments / pydantic / rich / telegram，
#   共约 17,400 个文件。打进一个 deflated zip 后只有十几 MB，且从 zip 里
#   import 成功（2026-11-29 当场用自带 3.13 运行时验证过，含
#   `lark_oapi.ws` / `lark_oapi.api.im.v1` /
#   `zoneinfo.ZoneInfo("Asia/Shanghai")` / `openpyxl.Workbook()` 四个真实入口）。
#
# 两个坑（都在这条函数里处理）：
#   ① zipimport 不认 namespace package（目录没有 `__init__.py`）——
#      anthropic 有 `_decoders` / `lib/_parse` 两个，构建时补一个空的。
#   ② zipimport 不认 `.pyd` / `.so`，有本地扩展的包整包跳过，
#      不是硬失败（跳过要出声）。
#: 收进来的前提不是"看着像纯 Python"，而是两条都成立：
#:   ① 目录里没有任何 `.pyd/.so/.dll`（函数里还再查一遍，兜底）；
#:   ② 在自带运行时里从 zip 真 import 过（2026-11-29 当场验过，含
#:      `lark_oapi.ws` / `lark_oapi.api.im.v1` / `zoneinfo.ZoneInfo("Asia/Shanghai")` /
#:      `openpyxl.Workbook()` 这些真实入口）。
#: 刻意不含 `textual`：它在 `_text_area.py` 里用 `Path(__file__).parent`
#:   找 tree-sitter 语法目录 —— 现在没装 tree-sitter 所以不炸，但一旦装了就是
#:   一个只在 zip 下坏、只在用到 TextArea 时才炸的坑。`docx` / `pptx` /
#:   `reportlab` / `pdfminer` 同理（读包内模板/字体数据）—— 都不收。
ZIP_SAFE_PACKAGES = (
    "lark_oapi", "anthropic", "openai",
    "tzdata", "openpyxl", "pypdf", "dns",
    "pygments", "pydantic", "rich", "telegram",
)
ZIP_NAME = "site-packages.zip"
ZIP_PTH_NAME = "_crannia_pkgs.pth"
_NATIVE_SUFFIXES = (".pyd", ".so", ".dylib", ".dll")


def _pyc_bytes(source: bytes, arcname: str) -> bytes | None:
    """把一段源码编成 zip 里能直接 import 的 `.pyc`（只放字节码）。

    zipimport 不会为 zip 里的 `.py` 生成缓存 —— 每次启动都把
    `lark_oapi` / `openai` / `pydantic` 那几千个模块重新编译一遍。
    实测：`import openai` 1.38 s，其中约 1.1 s 是 zipimport 里的 `compile`。
    预先编好（用构建时的 3.13，与目标运行时同一个 minor）后，启动只解 marshal。

    头里的 mtime/size 填 0：zip 里不再放源码，zipimport 不拿它做新鲜度比对
    （放源码反而可能因为 zip 的 DOS 时间对不上而退回源码、重新编译）。
    """
    try:
        code = compile(source, arcname, "exec", dont_inherit=True)
    except Exception:                                         # noqa: BLE001
        return None
    header = (importlib.util.MAGIC_NUMBER
              + struct.pack("<I", 0)      # flags（0 = timestamp 型）
              + struct.pack("<I", 0)      # mtime
              + struct.pack("<I", 0))     # source size
    try:
        return header + marshal.dumps(code)
    except Exception:                                         # noqa: BLE001
        return None


def aggregate_pure_python(payload: Path, target: str,
                          lock: dict | None = None) -> dict:
    """把 `ZIP_SAFE_PACKAGES` 收成 `<python>/site-packages.zip`。

    只在构建期做：落地之前、瘦身之后。`runtime.json.aggregate` 记读数。
    新增一个包的前提：先把它加进 `SMOKE_IMPORTS` 并真跑一次冒烟 ——
    「能 import」与「运行期不读 `__file__` 旁边的数据」是两件事。
    """
    py = payload / "python"
    site = _site_dir(py, target)
    if not site.is_dir():
        return {"skipped": True, "why": "no site-packages", "packages": []}

    picked: list[Path] = []
    skipped: list[dict] = []
    for name in ZIP_SAFE_PACKAGES:
        pkg = site / name
        if not pkg.is_dir():
            continue
        native = [p for p in pkg.rglob("*")
                  if p.is_file() and p.suffix.lower() in _NATIVE_SUFFIXES]
        if native:
            skipped.append({"package": name, "why": "has native extension",
                            "sample": native[0].relative_to(site).as_posix()})
            continue
        picked.append(pkg)
    if not picked:
        return {"skipped": True, "why": "nothing eligible",
                "packages": [], "skipped": skipped}

    #: 目标运行时与构建解释器必须同一个 minor —— `.pyc` 的 magic 只认这个。
    #:   不同就退回源码（启动慢一点，但不装一个 import 不起来的包）。
    #: 没有锁就不猜目标版本（单元测试那条路）—— 退回源码，保证 zip 一定 import 得动。
    precompile = False
    if lock is not None:
        want = ".".join(str(lock.get("pythonVersion") or "").split(".")[:2])
        have = "%d.%d" % sys.version_info[:2]
        precompile = (want == have)
        if not precompile:
            print("[runtime] 聚合：构建解释器 %s 与目标 %s 不同 —— 不预编译，退回源码"
                  % (have, want or "?"))

    zip_path = py / ZIP_NAME
    files_before = bytes_before = 0
    compiled = fallback = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED,
                         compresslevel=6) as zf:
        for pkg in picked:
            for p in pkg.rglob("*"):
                if not p.is_file():
                    continue
                arc = p.relative_to(site).as_posix()
                data = p.read_bytes()
                if precompile and p.suffix.lower() == ".py":
                    pyc = _pyc_bytes(data, arc)
                    if pyc is not None:
                        zf.writestr(arc + "c", pyc)
                        compiled += 1
                        continue
                    fallback += 1
                zf.writestr(arc, data)
            #: ① namespace 目录补空 `__init__`（zipimport 不认 PEP 420）。
            for d in sorted(pkg.rglob("*")):
                if not d.is_dir() or "__pycache__" in d.parts:
                    continue
                if not (d / "__init__.py").exists():
                    arc = d.relative_to(site).as_posix() + "/__init__"
                    if precompile:
                        pyc = _pyc_bytes(b"", arc + ".py")
                        if pyc is not None:
                            zf.writestr(arc + ".pyc", pyc)
                            compiled += 1
                            continue
                    zf.writestr(arc + ".py", b"")

    #: `.pth` 里的相对路径，基准是 `.pth` 自己所在的目录（= site-packages）。
    rel = os.path.relpath(zip_path, site).replace(os.sep, "/")
    (site / ZIP_PTH_NAME).write_text(rel + "\n", encoding="utf-8")

    for pkg in picked:
        n, s = _measure(pkg)
        files_before += n
        bytes_before += s
        shutil.rmtree(pkg, ignore_errors=True)

    zip_bytes = zip_path.stat().st_size if zip_path.exists() else 0
    print("[runtime] 聚合：%d 个包 / %d 个文件 / %.1f MB -> %s（%.1f MB）"
          % (len(picked), files_before, bytes_before / 1e6,
             ZIP_NAME, zip_bytes / 1e6))
    if precompile:
        print("[runtime] 聚合：预编译 %d 个模块（源码兜底 %d 个）"
              % (compiled, fallback))
    for item in skipped:
        print("[runtime] 聚合跳过 %s：%s（%s）"
              % (item["package"], item["why"], item["sample"]))
    return {
        "packages": [p.name for p in picked],
        "files_before": files_before,
        "bytes_before": bytes_before,
        "zip": ZIP_NAME,
        "zip_bytes": zip_bytes,
        "pth": ZIP_PTH_NAME,
        "precompiled": precompile,
        "compiled": compiled,
        "source_fallback": fallback,
        "skipped": skipped,
    }


# ----------------------------------------------------------------------
# 4c. tiktoken 词表（随包走，否则装出来的应用第一次用模型要联网下载）
# ----------------------------------------------------------------------

#: `tiktoken.get_encoding("cl100k_base")` 第一次会去这里取 BPE 文件。
#:   安装版必须自带 —— 断网/被墙的机器上，少了它 provider 构造那一刻就抛。
#:   消费者是 `core/tokenizer.py`（它把 `TIKTOKEN_CACHE_DIR` 指到 `<runtime>/tiktoken-cache`）。
#: 这是第二条外部主机（第一条是 `files.pythonhosted.org`）。加它的理由：
#:   这个词表不在任何 wheel 里，而锁住的 sha256 使它仍是内容寻址（哈希是验收判据）。
_TIKTOKEN_URL = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
_TIKTOKEN_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"
#: tiktoken `load.py::read_file_cached` 的缓存键 = sha1(URL)（不是文件名）。
_TIKTOKEN_CACHE_KEY = hashlib.sha1(_TIKTOKEN_URL.encode()).hexdigest()


def vendor_tiktoken_cache(payload: Path, cache_dir: Path = CACHE_DIR) -> dict:
    """把词表放进 `payload/tiktoken-cache/<sha1(url)>`，回一份读数。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    blob = cache_dir / _TIKTOKEN_SHA256
    if not blob.exists():
        data = _fetch(_TIKTOKEN_URL)
        got = _sha256_of(data)
        if got != _TIKTOKEN_SHA256:
            raise SystemExit("[runtime] tiktoken 词表哈希对不上：期望 %s，实得 %s"
                             % (_TIKTOKEN_SHA256[:16], got[:16]))
        blob.write_bytes(data)
    data = blob.read_bytes()
    if _sha256_of(data) != _TIKTOKEN_SHA256:
        raise SystemExit("[runtime] 缓存里的 tiktoken 词表被改过：%s" % blob)
    out = payload / "tiktoken-cache"
    out.mkdir(parents=True, exist_ok=True)
    (out / _TIKTOKEN_CACHE_KEY).write_bytes(data)
    print("[runtime] tiktoken 词表：%.1f MB -> tiktoken-cache/%s"
          % (len(data) / 1e6, _TIKTOKEN_CACHE_KEY))
    return {"url": _TIKTOKEN_URL, "sha256": _TIKTOKEN_SHA256,
            "cacheKey": _TIKTOKEN_CACHE_KEY, "bytes": len(data)}


# ----------------------------------------------------------------------
# 4. 冒烟（真跑一次，不是"装上了就算"）
# ----------------------------------------------------------------------

#: 这几样是逐个 import + 真算一次 ——
#:   只 import 不算的话，一个"装上了但算不出来"的解释器照样能过。
SMOKE_CODE = (
    "import decimal, xml.parsers.expat, lzma, uuid, sqlite3, json, ssl; "
    "assert sum(range(5)) == 10; "
    "assert decimal.Decimal('1.1') + decimal.Decimal('2.2') == decimal.Decimal('3.3'); "
    #: `ZoneInfo` 在 Windows 上没有 tzdata 就直接抛 ——
    #:   import 得过不代表能用（`tzdata` 是数据包，不是模块）。
    "from zoneinfo import ZoneInfo; "
    "ZoneInfo('Asia/Shanghai'); "
    "print('smoke ok')"
)

#: 框架真用得到的那些，逐个 import。
#:
#: 为什么非要有这一条：只用标准库那一段过得了一个什么依赖都没装的运行时
#:   —— 而那种运行时跑不起框架。表填上之后，"装上了"与"真能用"是两件事
#:   （一个解包错层、缺 `.pyd`、或者少一层目录的 wheel，都能让 import 当场炸）。
#: 名字取的是import 名不是发行名（`PIL` / `pypdf` / `docx` / `yaml`）。
#: 换掉 PDF 栈之后必须同步这一行：这里曾写着 `fitz`（PyMuPDF），
#:   换栈后它让冒烟假红了一次 —— 冒烟清单自己也是「会腐坏的锚点」。
#: 这几样故意挑的是"框架启动就要用、或常驻工具就要用"的：
#:   太长的全量清单会让冒烟变成一次完整启动（那是另一个更贵的验收）。
SMOKE_IMPORTS = ("flask", "waitress", "yaml", "httpx", "openai", "anthropic",
                 #: 被聚合进 zip 的那个飞书 SDK（11,116 个文件）—— 冒烟同时是
                 #:   zipimport 的验收：它读不到，说明聚合把包打坏了。
                 "lark_oapi",
                 "openpyxl", "docx", "pptx", "pypdf", "pdfplumber", "jieba",
                 "tiktoken", "rank_bm25", "numpy", "PIL", "dotenv", "psutil",
                 "resvg_py",
                 #:  补的几条 —— 它们正是"开发机有、锁里没有"的那一类：
                 #:   `matplotlib`（`plot_excel_data`）· `curl_cffi`（`web_search`
                 #:   传输层）· `tzdata`（`ZoneInfo` 的数据，见上面 `SMOKE_CODE`）·
                 #:   `graph_layout`（diagram 的两种布局）。
                 "matplotlib", "curl_cffi", "graph_layout",
                 #: 2026-11-28：这三家此前一个都不在清单里 ——
                 #: `mcp` / `paramiko` / `dns` 都是"装上了但没人验过"。
                 #: `textual` / `rich` 是 TUI 的运行依赖（同一个运行时）。
                 "mcp", "paramiko", "dns", "textual", "rich")

#: 框架真的 import 的那几个符号（不是"包能 import"就算）。
#:
#: 2026-11-28 的真现场：`import mcp` 在 2.x 上照样成功，而
#: `from mcp.client.streamable_http import streamablehttp_client` 已经不存在 ——
#: 冒烟只查包名，于是随包运行时带着 2.x 一路绿灯发出去，MCP 的
#: streamable HTTP 传输在装机版里直接 ImportError。锁里钉的是 1.28.1，
#: 这条把「代码用的是哪个入口」也钉进冒烟。
SMOKE_SYMBOLS = (
    ("mcp.client.streamable_http", "streamablehttp_client"),
    ("mcp.client.session", "ClientSession"),
    ("mcp.client.stdio", "stdio_client"),
    ("mcp.shared._httpx_utils", "MCP_DEFAULT_TIMEOUT"),
    ("dns", "resolver"),
    ("paramiko", "SSHClient"),
    ("textual.app", "App"),
    ("rich", "print"),
)


def runtime_dir(target: str) -> Path:
    """组装产物落哪儿。两种 target 共用这一个目录（桌面壳的
    `extraResources` 按它找，改了名字两边的包都会静默缺运行时）。

    混装的代价有人兜着：`electron-builder.config.mjs::beforePack` 在打包前
    校验 `runtime.json.platform` 与打包目标平台；`main.cjs::pythonExe()`
    在启动时再校验一次。真发生了"后组装的顶掉先组装的"，
    两道闸都会当场出声，不会把别人的解释器静默发出去。
    """
    return RUNTIME_DIR


def python_exe(out_dir: Path, target: str) -> Path:
    return out_dir / "python" / _TARGETS[target]["exe"]


def _run_child(exe: Path, code: str, timeout: int = 300):
    """在随包那个解释器上跑一段代码，回 `(rc, 输出)`。

    两处都不是好看的，是判据：

    ① `-X utf8` —— **`-I` 自己带 `-E`，所以 `PYTHONIOENCODING` 在子进程里是被忽略的**
想让子进程按 UTF-8 说话，只能用命令行开关。少了它，子进程的
       `SyntaxWarning` 里那串含中文的路径会按 GBK 打出来。
    ② `errors="replace"` —— 少了它，上面那串 GBK 字节会让父进程的读取线程抛异常
       并静默死掉（`subprocess` 的 `_readerthread` 不把异常传出来）
我们丢掉的是子进程的 stderr，而失败路径上那段正是唯一的线索。
       （`UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb8`，
        而那一趟照样报"冒烟通过" —— 因为 stdout 是干净的。）
    """
    return subprocess.run(
        [str(exe), "-I", "-X", "utf8", "-B", "-c", code],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout)


def _host_can_run(target: str) -> bool:
    """构建机跑不跑得了这个 target 的解释器（冒烟的前提）。"""
    if target == "win-x64":
        return os.name == "nt"
    return os.name != "nt"          # POSIX 布局在 Windows 上没法 exec


def smoke(out_dir: Path, target: str) -> None:
    """在刚组装出来的那个解释器上真跑一次。

    构建机与 target 不同平台时（如在 Windows 上给 Linux 组装）跑不了，
    只能明说跳过 —— 别让"没跑"长得像"通过"。
    """
    if not _host_can_run(target):
        print("[runtime] [!] 冒烟跳过：构建机（%s）执行不了 target=%s 的解释器 "
              "—— 组装与解包都验过了，但「能跑」这一档没人验。"
              % (os.name, target))
        return
    exe = python_exe(out_dir, target)
    if not exe.exists():
        raise SystemExit("[runtime] 冒烟：没有解释器 %s（先跑一次组装）" % exe)
    r = _run_child(exe, SMOKE_CODE, timeout=120)
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    if r.returncode != 0 or "smoke ok" not in out:
        raise SystemExit("[runtime] 冒烟**没过**：\n%s" % out[-500:])
    print("[runtime] 冒烟通过（%s）" % out.splitlines()[-1])

    manifest = json.loads((out_dir / "runtime.json").read_text(encoding="utf-8"))
    if not manifest.get("readyToRunFramework"):
        #: 出声，不装作好了（跑了 / 有变化 / 缺了什么，三件事都要说）。
        print("[runtime] [!] 注意：**wheel 表是空的**（wheelCount=%d）"
              "-> 这个运行时**跑不起框架**（没有 flask / mcp / openpyxl 那些）。"
              "先跑 `scripts/pin_wheels.py` 把表填上。"
              % manifest.get("wheelCount", 0))
        return
    smoke_imports(out_dir, target)


def smoke_imports(out_dir: Path, target: str) -> None:
    """真 import 一遍框架要用的那些。

    判据是"装上了"与"真能用"是两件事：一个解包错层、少一层目录、
      或者缺 `.pyd` 的 wheel，解包那一步全都成功，而 `import` 当场炸。
只报 `wheelCount` 是没有验收到的。

    `-I`（隔离）是承重的：它同时屏蔽 `PYTHONPATH` 与用户 site-packages
这几行 import 只可能来自随包那份运行时自己的 `site-packages`。
      少了它，冒烟会借用开发机上装好的包，"通过"是一句假话。
    """
    exe = python_exe(out_dir, target)
    code = ("import %s; " % ", ".join(SMOKE_IMPORTS)
            + "".join("from %s import %s; " % (m, s) for m, s in SMOKE_SYMBOLS)
            + "print('framework imports ok')")
    r = _run_child(exe, code, timeout=300)
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    if r.returncode != 0 or "framework imports ok" not in out:
        raise SystemExit(
            "[runtime] **框架依赖 import 没过**（%d 个包 + %d 个符号里有一个"
            "装不上 / 改了名）：\n%s\n"
            "  -> 表填了但产物是坏的 —— 别把它当「能跑」。"
            % (len(SMOKE_IMPORTS), len(SMOKE_SYMBOLS), out[-800:]))
    print("[runtime] 框架依赖 import 通过（%d 个包 + %d 个符号）"
          % (len(SMOKE_IMPORTS), len(SMOKE_SYMBOLS)))


# ----------------------------------------------------------------------

#: 只认这一个主机（与 `scripts/pin_wheels.py::ALLOWED_HOSTS` 同一条判据，
#:   这里是取的那一侧再判一次 —— 锁是可以被人手改的）。
_ALLOWED_WHEEL_HOSTS = ("files.pythonhosted.org",)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Crannia 自带 Python 运行时")
    ap.add_argument("--target", default="win-x64", choices=sorted(_TARGETS),
                    help="给哪个平台组装（默认 win-x64；锁文件与产物目录都跟着走）")
    ap.add_argument("--smoke", action="store_true", help="只跑冒烟，不下载/不组装")
    ap.add_argument("--no-smoke", action="store_true", help="备好但跳过冒烟")
    ap.add_argument("--fetch-only", action="store_true",
                    help="只把 wheel 取进缓存，不组装（先取再组装，好在断了能接着来）")
    ap.add_argument("--no-prune", action="store_true",
                    help="跳过瘦身（调试用；正常组装**一定**瘦身）")
    ap.add_argument("--no-tiktoken", action="store_true",
                    help="不把 tiktoken 词表带进包（调试用；正常组装**一定**带）")
    ap.add_argument("--no-aggregate", action="store_true",
                    help="不把纯 Python 包收进 zip（调试用；正常组装**一定**收）")
    args = ap.parse_args(argv)

    target = args.target
    out_dir = runtime_dir(target)
    lock = load_lock(lock_path(target))
    if lock["target"] != target:
        raise SystemExit("[runtime] 锁文件声明的是 %r，与 --target %r 不符 —— 别混着用。"
                         % (lock["target"], target))
    print("[runtime] 锁：python %s+%s · %s · %s · 依赖 %d 条 -> %s"
          % (lock["pythonVersion"], lock["pythonRelease"],
             lock["pythonTarget"], lock["flavor"], len(lock.get("wheels") or []),
             out_dir.name))
    if args.smoke:
        smoke(out_dir, target)
        return 0

    if args.fetch_only:
        fetch_wheels(lock)
        return 0

    fetch_wheels(lock)
    archive = download(lock)
    manifest = assemble(lock, archive,
                        prune=not args.no_prune,
                        tiktoken=not args.no_tiktoken,
                        aggregate=not args.no_aggregate)
    print("[runtime] 组装好了：%s" % out_dir)
    print("[runtime] payloadDigest = %s" % manifest["payloadDigest"][:16])
    if not args.no_smoke:
        smoke(out_dir, target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
