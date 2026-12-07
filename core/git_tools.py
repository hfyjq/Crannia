"""本地 git 的固定动词入口（读 / 写两件）。

## 为什么单独成工具，而不是走 `run_command`

`git status` / `git diff` / `git log` 是写代码时最高频的一类动作，而
`run_command` 对 `git` 是「每次都问」的一档（它既改仓库状态、也能出网）。
把读动作放进一个只读档的工具里，一次改动不会变成一串审批。

参数只接受数据，argv 由代码拼、不经过 shell —— 没有命令解析，也没有
拼接注入面。不可逆的动作（`reset --hard` / `clean -f` / `restore`）没有
入口，那些仍走 `run_command`。

## 落点

工具在「这一段对话的落点」上找仓库根（`primary_output_dir()`），
和文件原语同一条口径。工作区不在仓库里就拒，并说清落点在哪。
"""

from __future__ import annotations

from pathlib import Path

__all__ = ["GIT_READ_SCHEMA", "GIT_WRITE_SCHEMA", "git_read", "git_write"]

#: 回执的字符上限。工具结果本身还有一层截断，这里先裁并说清自己裁了。
_DIFF_CAP = 5000
_SHOW_CAP = 5000
_BLAME_CAP = 5000
_GIT_TIMEOUT_S = 30.0


def _repo() -> tuple[Path | None, str]:
    """找当前落点所在的仓库根。找不到返回 `(None, 人话)`。"""
    from core.shell import run_quiet
    from core.workspace import primary_output_dir

    # 先转绝对路径：`run_quiet` 把 cwd 交给子进程再跑，`git -C <相对路径>`
    # 会从那个 cwd 起算（默认工作区正是相对路径 `workspace`）。
    base = Path(primary_output_dir()).expanduser().resolve()
    rc, out = run_quiet(
        ["git", "--no-pager", "-C", str(base), "rev-parse", "--show-toplevel"],
        base, timeout_s=_GIT_TIMEOUT_S)
    lines = [ln.strip() for ln in str(out or "").splitlines() if ln.strip()]
    if rc != 0 or not lines:
        return None, ("这个工作区不在 git 仓库里（当前落点：%s）。"
                      "先 `git init` 并提交一次，或者换到仓库里的目录。" % base)
    return Path(lines[0]), ""


def _git(repo: Path, args: list) -> tuple[int, str]:
    from core.shell import run_quiet
    argv = ["git", "--no-pager", "-C", str(repo)]
    argv += [str(a) for a in args]
    return run_quiet(argv, repo, timeout_s=_GIT_TIMEOUT_S)


def _clip(text: str, cap: int) -> tuple[str, bool]:
    s = str(text or "")
    if len(s) <= cap:
        return s, False
    return s[:cap] + "\n…（已截断：只保留前 %d 字符）" % cap, True


def _arg_problem(value, name: str) -> str:
    """参数要能安全地当成一个数据参数交给 git。

    以 `-` 开头的值会被 git 当成选项（例如 `--output=...`），
    所以一律拒；控制字符与超长同样拒。
    """
    s = str(value if value is not None else "")
    if not s.strip():
        return "%s 不能为空。" % name
    if s.startswith("-"):
        return "%s 不能以 - 开头（会被 git 当成选项）：%r" % (name, s)
    if any(ord(c) < 32 for c in s):
        return "%s 里有控制字符：%r" % (name, s)
    if len(s) > 200:
        return "%s 太长（上限 200 字符）。" % name
    return ""


def _fail(msg: str, hint: str = "") -> dict:
    out = {"success": False, "error": msg}
    if hint:
        out["hint"] = hint
    return out


def _git_error(rc: int, out: str, hint: str = "") -> dict:
    text = str(out or "").strip()
    msg = "git 返回 %d：%s" % (rc, text[:800] if text else "（没有输出）")
    return _fail(msg, hint)


# ------------------------------------------------------------------
# 读
# ------------------------------------------------------------------

def _status(repo: Path) -> dict:
    rc, out = _git(repo, ["status", "--porcelain=v1", "-b"])
    if rc != 0:
        return _git_error(rc, out)
    branch = ""
    upstream = ""
    ahead = 0
    behind = 0
    files: list[dict] = []
    for line in str(out or "").splitlines():
        if line.startswith("## "):
            head = line[3:].strip()
            if head.startswith("No commits yet on "):
                branch = head[len("No commits yet on "):]
            elif head.startswith("HEAD (no branch)"):
                branch = "(detached)"
            elif "..." in head:
                left, rest = head.split("...", 1)
                branch = left
                if " [" in rest:
                    upstream, flags = rest.split(" [", 1)
                    for part in flags.rstrip("]").split(","):
                        part = part.strip()
                        if part.startswith("ahead "):
                            ahead = int(part[6:] or 0)
                        elif part.startswith("behind "):
                            behind = int(part[7:] or 0)
                else:
                    upstream = rest.strip()
            else:
                branch = head
            continue
        if len(line) < 4:
            continue
        entry = {"path": line[3:], "index": line[0], "worktree": line[1]}
        if " -> " in entry["path"]:
            old, new = entry["path"].split(" -> ", 1)
            entry["renamed_from"] = old
            entry["path"] = new
        files.append(entry)
    shown = files[:200]
    return {
        "success": True,
        "branch": branch,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "clean": not files,
        "file_count": len(files),
        "files": shown,
        "omitted_files": max(0, len(files) - len(shown)),
    }


def _diff(repo: Path, path: str, rev: str, staged: bool, stat: bool) -> dict:
    args = ["diff"]
    if staged:
        args.append("--cached")
    if stat:
        args.append("--stat")
    if str(rev or "").strip():
        bad = _arg_problem(rev, "rev")
        if bad:
            return _fail(bad)
        args.append(str(rev).strip())
    if str(path or "").strip():
        bad = _arg_problem(path, "path")
        if bad:
            return _fail(bad)
        args += ["--", str(path).strip()]
    rc, out = _git(repo, args)
    if rc != 0:
        return _git_error(rc, out)
    text, truncated = _clip(out, _DIFF_CAP)
    return {"success": True,
            "diff": text or "（没有差异）",
            "truncated": truncated,
            "chars": len(out or "")}


def _log(repo: Path, limit, path: str) -> dict:
    try:
        n = int(limit or 20)
    except (TypeError, ValueError):
        return _fail("limit 要是整数。")
    n = max(1, min(n, 100))
    args = ["log", "-n", str(n), "--date=iso-strict",
            "--pretty=format:%H%x1f%an%x1f%aI%x1f%s"]
    if str(path or "").strip():
        bad = _arg_problem(path, "path")
        if bad:
            return _fail(bad)
        args += ["--", str(path).strip()]
    rc, out = _git(repo, args)
    if rc != 0:
        if "does not have any commits" in str(out) or "bad default revision" in str(out):
            return {"success": True, "commits": [],
                    "note": "仓库还没有提交。"}
        return _git_error(rc, out)
    commits = []
    for line in str(out or "").splitlines():
        parts = line.split("\x1f")
        if len(parts) >= 4:
            commits.append({"sha": parts[0], "short": parts[0][:10],
                            "author": parts[1], "date": parts[2],
                            "subject": parts[3]})
    return {"success": True, "commits": commits}


def _show(repo: Path, rev: str) -> dict:
    target = str(rev or "").strip() or "HEAD"
    bad = _arg_problem(target, "rev")
    if bad:
        return _fail(bad)
    rc, out = _git(repo, ["show", "--no-color", "--date=short", target])
    if rc != 0:
        return _git_error(rc, out)
    text, truncated = _clip(out, _SHOW_CAP)
    return {"success": True, "rev": target, "text": text,
            "truncated": truncated}


def _blame(repo: Path, path: str, start_line, end_line) -> dict:
    bad = _arg_problem(path, "path")
    if bad:
        return _fail(bad)
    args = ["blame", "--date=short"]
    if start_line or end_line:
        try:
            s = int(start_line or 1)
            e = int(end_line or s)
        except (TypeError, ValueError):
            return _fail("start_line / end_line 要是整数。")
        if s < 1 or e < s:
            return _fail("行号范围不对（1 起，且 end_line >= start_line）。")
        if e - s > 500:
            return _fail("一次最多看 500 行（收到 %d 行）。" % (e - s + 1))
        args += ["-L", "%d,%d" % (s, e)]
    args += ["--", str(path).strip()]
    rc, out = _git(repo, args)
    if rc != 0:
        return _git_error(rc, out)
    text, truncated = _clip(out, _BLAME_CAP)
    return {"success": True, "path": str(path).strip(), "text": text,
            "truncated": truncated}


def git_read(op: str = "", path: str = "", rev: str = "", staged: bool = False,
             stat: bool = False, limit: int = 0, start_line: int = 0,
             end_line: int = 0) -> dict:
    """读本地 git：status / diff / log / show / blame。"""
    o = str(op or "").strip().lower()
    repo, err = _repo()
    if repo is None:
        return _fail(err)
    if o == "status":
        return _status(repo)
    if o == "diff":
        return _diff(repo, path, rev, bool(staged), bool(stat))
    if o == "log":
        return _log(repo, limit, path)
    if o == "show":
        return _show(repo, rev)
    if o == "blame":
        return _blame(repo, path, start_line, end_line)
    return _fail("op 只认 status / diff / log / show / blame（收到 %r）" % op)


# ------------------------------------------------------------------
# 写（只收可逆动作）
# ------------------------------------------------------------------

def _valid_branch(repo: Path, name: str) -> str:
    bad = _arg_problem(name, "name")
    if bad:
        return bad
    rc, out = _git(repo, ["check-ref-format", "--branch", str(name).strip()])
    if rc != 0:
        return "分支名不合法：%r" % name
    return ""


def _add(repo: Path, paths) -> dict:
    items = paths if isinstance(paths, (list, tuple)) else (
        [paths] if paths else [])
    items = [str(p).strip() for p in items if str(p).strip()]
    if not items:
        return _fail("add 要 paths（要暂存哪些文件 / 目录）。")
    for p in items:
        bad = _arg_problem(p, "paths")
        if bad:
            return _fail(bad)
    rc, out = _git(repo, ["add", "--"] + items)
    if rc != 0:
        return _git_error(rc, out)
    return {"success": True, "staged": items,
            "note": "已暂存；用 git_read(status) 看当前状态。"}


def _commit(repo: Path, message: str, paths) -> dict:
    msg = str(message or "").strip()
    if not msg:
        return _fail("commit 要 message（提交信息）。")
    args = ["commit", "-m", msg]
    items = paths if isinstance(paths, (list, tuple)) else (
        [paths] if paths else [])
    items = [str(p).strip() for p in items if str(p).strip()]
    for p in items:
        bad = _arg_problem(p, "paths")
        if bad:
            return _fail(bad)
    if items:
        args += ["--"] + items
    rc, out = _git(repo, args)
    if rc != 0:
        hint = ("没有可提交的改动时 git 会返回非零；先 git_read(status) 看一眼。"
                if "nothing to commit" in str(out) or "no changes added" in str(out)
                else "")
        return _git_error(rc, out, hint)
    rc2, sha = _git(repo, ["rev-parse", "--short", "HEAD"])
    return {"success": True, "sha": (sha.strip() if rc2 == 0 else ""),
            "message": msg}


def _branch_create(repo: Path, name: str, start_point: str) -> dict:
    bad = _valid_branch(repo, name)
    if bad:
        return _fail(bad)
    args = ["branch", str(name).strip()]
    if str(start_point or "").strip():
        p = _arg_problem(start_point, "start_point")
        if p:
            return _fail(p)
        args.append(str(start_point).strip())
    rc, out = _git(repo, args)
    if rc != 0:
        return _git_error(rc, out)
    return {"success": True, "branch": str(name).strip(),
            "note": "分支已建；切过去用 checkout。"}


def _checkout(repo: Path, name: str) -> dict:
    bad = _valid_branch(repo, name)
    if bad:
        return _fail(bad)
    rc, out = _git(repo, ["checkout", str(name).strip()])
    if rc != 0:
        return _git_error(rc, out,
                          "工作区有未提交的改动且会冲突时 git 会拒绝切换。")
    rc2, cur = _git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    return {"success": True,
            "branch": cur.strip() if rc2 == 0 else str(name).strip()}


def _merge(repo: Path, ref: str) -> dict:
    bad = _arg_problem(ref, "ref")
    if bad:
        return _fail(bad)
    rc, out = _git(repo, ["merge", "--no-edit", str(ref).strip()])
    if rc != 0:
        return _git_error(rc, out,
                          "冲突时先 git_read(status) 看哪些文件，解决后 add + commit。")
    return {"success": True, "ref": str(ref).strip(),
            "text": _clip(out, 1200)[0]}


def git_write(op: str = "", paths=None, message: str = "", name: str = "",
              start_point: str = "", ref: str = "") -> dict:
    """写本地 git：add / commit / branch_create / checkout / merge。"""
    o = str(op or "").strip().lower()
    repo, err = _repo()
    if repo is None:
        return _fail(err)
    if o == "add":
        return _add(repo, paths)
    if o == "commit":
        return _commit(repo, message, paths)
    if o == "branch_create":
        return _branch_create(repo, name, start_point)
    if o == "checkout":
        return _checkout(repo, name)
    if o == "merge":
        return _merge(repo, ref)
    return _fail("op 只认 add / commit / branch_create / checkout / merge"
                 "（收到 %r）" % op)


# ------------------------------------------------------------------
# schema
# ------------------------------------------------------------------

GIT_READ_SCHEMA: dict = {
    "description": (
        "读本地 git 仓库：`status` 工作区状态与分支 · `diff` 看改动（可只看暂存区 / 统计）· "
        "`log` 提交历史 · `show` 某次提交的内容 · `blame` 某几行是谁改的。"
        "只读，不修改仓库。工作区不在仓库里时会说清落点在哪。"),
    "inputSchema": {
        "type": "object",
        "properties": {
            "op": {"type": "string",
                   "enum": ["status", "diff", "log", "show", "blame"],
                   "description": "要做的读动作"},
            "path": {"type": "string",
                     "description": "限定文件路径（仓库内相对路径；diff / log / blame 可用）"},
            "rev": {"type": "string",
                    "description": "diff 的比较基准 / show 的对象（默认 HEAD）"},
            "staged": {"type": "boolean",
                       "description": "diff：看暂存区（--cached）"},
            "stat": {"type": "boolean",
                     "description": "diff：只看统计，不展开 patch"},
            "limit": {"type": "integer",
                      "description": "log：最多几条（默认 20，上限 100）"},
            "start_line": {"type": "integer",
                           "description": "blame：起始行（1 起）"},
            "end_line": {"type": "integer",
                         "description": "blame：结束行（含）"},
        },
        "required": ["op"],
    },
}

GIT_WRITE_SCHEMA: dict = {
    "description": (
        "写本地 git（只收可逆动作）：`add` 暂存 · `commit` 提交 · "
        "`branch_create` 新建分支 · `checkout` 切换分支 · `merge` 合并。"
        "不回头的动作（reset --hard / clean / restore）不提供入口。"),
    "inputSchema": {
        "type": "object",
        "properties": {
            "op": {"type": "string",
                   "enum": ["add", "commit", "branch_create", "checkout", "merge"],
                   "description": "要做的写动作"},
            "paths": {"type": "array", "items": {"type": "string"},
                      "description": "add / commit：涉及哪些文件或目录（仓库内相对路径）"},
            "message": {"type": "string", "description": "commit：提交信息"},
            "name": {"type": "string",
                     "description": "branch_create / checkout：分支名"},
            "start_point": {"type": "string",
                            "description": "branch_create：从哪个提交 / 分支开始（默认当前 HEAD）"},
            "ref": {"type": "string",
                    "description": "merge：要合进来的分支或提交"},
        },
        "required": ["op"],
    },
}
