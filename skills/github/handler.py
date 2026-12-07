"""GitHub 原生集成 —— 直接走 REST API，不经过 MCP。

## 为什么是原生的

远程 MCP 那一条（`api.githubcopilot.com`）能连、46 个工具也能列出来，
但它要求每一个用户各自把令牌交给那个服务、且工具的形态由对方决定。
原生这一条只依赖 `api.github.com` 这个公开 REST 面：凭据留在本机环境变量里、
错误由我们自己说清、每一个工具的语义我们自己定。

## 凭据

`CRANNIA_GITHUB_TOKEN` 优先，其次 `GITHUB_PERSONAL_ACCESS_TOKEN`。
两个都没设，工具照常注册，调用时回一句"没配令牌"（不是崩、也不是假装成功）。

## 代理

每次请求现造客户端，参数取自 `core/net_proxy.py` ——
设置页改档之后，下一次调用就跟着走（不像 MCP 那样是长连接，要重连）。

## 错误

四种分开说，不合并成一句"请求失败"：401 令牌无效 / 403 权限或限流 /
404 找不到 / 网络不通（含代理）。限流会把 `reset` 时间带出来。
"""

from __future__ import annotations

import mimetypes
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

__all__ = [
    "github_read", "github_write", "github_pr_merge", "github_comment_delete",
    "github_whoami", "github_get_file", "github_search_code",
    "github_list_issues", "github_get_issue", "github_create_issue",
    "github_list_pulls", "github_get_pull", "github_create_pull",
    "github_list_commits",
]

API = "https://api.github.com"
#: Release 资产走另一个主机（`uploads.github.com`），路径拼法也不同。
UPLOADS = "https://uploads.github.com"
_TIMEOUT_S = 30.0
#: 上传要等整段字节走完，30 秒不够（一个 100 MB 的资产在 3 MB/s 上就要 33 秒）。
_UPLOAD_TIMEOUT_S = 600.0
#: GitHub 单个资产硬上限 2 GB；这里按流式读，内存占用与文件大小无关。
_MAX_ASSET_BYTES = 2 * 1024 * 1024 * 1024
_CHUNK = 1024 * 1024

#: 由 skill_loader 注入 —— `release_asset` 读本地文件前要过路径分级。
_security = None


def init(security_guard=None) -> None:
    """装载钩子。不做网络请求、不校验令牌 —— 那是每次调用时的事。"""
    global _security
    _security = security_guard


# 基础设施

def _token() -> str:
    """唯一读取口在 `core/github_config`（设置页 > 环境变量）。"""
    from core import github_config as _gc
    return _gc.token()


def _no_token() -> dict:
    return {
        "success": False,
        "error": "没有配置 GitHub 令牌。",
        "hint": ("去**设置页 → 技能与连接器 → GitHub** 填一个；"
                 "或者设环境变量 `CRANNIA_GITHUB_TOKEN`。"
                 "细粒度令牌只需要目标仓库的 Contents 只读即可。"),
    }


def _client(timeout: float = _TIMEOUT_S):
    """按当前设置造一个 httpx 客户端（代理跟随设置页那一档）。"""
    from core import net_proxy as _np
    import httpx

    # 走 `net_proxy.httpx_client` —— 代理跟着设置页那一档走，
    #   而且"全仓造客户端的地方都经过 `core/net_proxy`"那条普查按调用点判。
    return _np.httpx_client(httpx.Client, follow_redirects=True,
                            timeout=timeout)


def _headers(accept: str = "") -> dict:
    return {
        "Authorization": "Bearer " + _token(),
        "Accept": accept or "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "crannia",
    }


def _rate_hint(resp) -> str:
    left = resp.headers.get("X-RateLimit-Remaining", "")
    reset = resp.headers.get("X-RateLimit-Reset", "")
    if not left and not reset:
        return ""
    return "（剩余 %s 次，重置时间戳 %s）" % (left or "?", reset or "?")


def _request(method: str, path: str, *, params: dict | None = None,
             body: dict | None = None, text_limit: int = 2000,
             accept: str = "") -> dict:
    """唯一出口。返回 `{success, ...}`，从不抛。"""
    if not _token():
        return _no_token()
    try:
        with _client() as c:
            r = c.request(method, API + path, headers=_headers(accept),
                          params=params or None,
                          json=body if body is not None else None)
    except Exception as exc:                                  # noqa: BLE001
        return _net_error(exc)
    return _finish(r, text_limit)


def _net_error(exc: Exception) -> dict:
    return {"success": False,
            "error": "连不上 GitHub（%s）。" % type(exc).__name__,
            "hint": "如果是网络问题：设置页的「出网代理」要选对（system / manual）。"}


def _finish(r, text_limit: int = 2000) -> dict:
    """把响应翻成工具回执。四条错误分开说（401 / 403 / 404 / 其余）。"""
    if r.status_code == 401:
        return {"success": False, "status": 401,
                "error": "令牌无效或已过期。",
                "hint": "重新生成一个，更新环境变量后重启框架。"}
    if r.status_code == 403:
        return {"success": False, "status": 403,
                "error": "权限不足或触发了限流。" + _rate_hint(r),
                "hint": "细粒度令牌要给目标仓库对应的权限（Contents 至少要只读）。"}
    if r.status_code == 404:
        return {"success": False, "status": 404,
                "error": "找不到（仓库 / 文件 / 编号可能不对，或令牌看不到它）。"}
    if r.status_code >= 400:
        try:
            detail = r.json().get("message", "")
        except ValueError:
            detail = (r.text or "")[:200]
        return {"success": False, "status": r.status_code,
                "error": "GitHub 返回 %d：%s" % (r.status_code, detail)}
    try:
        return {"success": True, "status": r.status_code, "data": r.json()}
    except ValueError:
        return {"success": True, "status": r.status_code,
                "text": (r.text or "")[:text_limit]}


def _repo_path(owner: str, repo: str) -> str:
    return "/repos/%s/%s" % (owner.strip(), repo.strip())


def _limit(n, default: int, cap: int = 100) -> int:
    try:
        v = int(n)
    except (TypeError, ValueError):
        v = default
    return max(1, min(v, cap))


# 工具

def github_whoami() -> dict:
    r = _request("GET", "/user")
    if not r.get("success"):
        return r
    u = r["data"]
    return {"success": True, "login": u.get("login", ""),
            "name": u.get("name", ""),
            "public_repos": u.get("public_repos", 0),
            "html_url": u.get("html_url", ""),
            "note": "令牌可用。"}


def github_get_file(owner: str = "", repo: str = "", path: str = "",
                    ref: str = "") -> dict:
    if not owner or not repo:
        return {"success": False, "error": "要 owner 和 repo。"}
    r = _request("GET", _repo_path(owner, repo) + "/contents/" + (path or ""),
                 params={"ref": ref} if ref else None)
    if not r.get("success"):
        return r
    data = r["data"]
    if isinstance(data, list):
        return {"success": True, "kind": "dir",
                "entries": [{"name": e.get("name"), "type": e.get("type"),
                             "size": e.get("size"), "path": e.get("path")}
                            for e in data[:200]],
                "truncated": len(data) > 200}
    import base64
    raw = data.get("content") or ""
    try:
        text = base64.b64decode(raw).decode("utf-8", errors="replace")
    except Exception:                                         # noqa: BLE001
        text = ""
    return {"success": True, "kind": "file", "path": data.get("path"),
            "size": data.get("size", 0), "sha": data.get("sha", ""),
            "encoding": data.get("encoding", ""),
            "truncated": bool(data.get("truncated")),
            "content": text[:60000]}


def github_search_code(query: str = "", limit: int = 10) -> dict:
    if not query.strip():
        return {"success": False, "error": "缺少 query。"}
    r = _request("GET", "/search/code",
                 params={"q": query, "per_page": _limit(limit, 10, 50)})
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "total": d.get("total_count", 0),
            "items": [{"repo": (i.get("repository") or {}).get("full_name"),
                       "path": i.get("path"), "html_url": i.get("html_url")}
                      for i in (d.get("items") or [])],
            "note": "total 是 GitHub 报的总数，items 只是前几条。"}


def _issue_row(i: dict) -> dict:
    return {"number": i.get("number"), "title": i.get("title"),
            "state": i.get("state"),
            "user": (i.get("user") or {}).get("login"),
            "labels": [l.get("name") for l in (i.get("labels") or [])
                       if isinstance(l, dict)],
            "html_url": i.get("html_url"),
            "comments": i.get("comments", 0)}


def github_list_issues(owner: str = "", repo: str = "", state: str = "open",
                       limit: int = 20) -> dict:
    if not owner or not repo:
        return {"success": False, "error": "要 owner 和 repo。"}
    st = state if state in ("open", "closed", "all") else "open"
    r = _request("GET", _repo_path(owner, repo) + "/issues",
                 params={"state": st, "per_page": _limit(limit, 20)})
    if not r.get("success"):
        return r
    rows = [_issue_row(i) for i in r["data"] if not i.get("pull_request")]
    return {"success": True, "count": len(rows), "issues": rows}


def github_get_issue(owner: str = "", repo: str = "", number: int = 0,
                     comments: int = 10) -> dict:
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    r = _request("GET", "%s/issues/%d" % (_repo_path(owner, repo), int(number)))
    if not r.get("success"):
        return r
    out = _issue_row(r["data"])
    out["body"] = (r["data"].get("body") or "")[:20000]
    out["success"] = True
    rc = _request("GET", "%s/issues/%d/comments"
                  % (_repo_path(owner, repo), int(number)),
                  params={"per_page": _limit(comments, 10, 100)})
    if rc.get("success"):
        out["comment_list"] = [{"user": (c.get("user") or {}).get("login"),
                                "body": (c.get("body") or "")[:4000]}
                               for c in rc["data"]]
    return out


def github_create_issue(owner: str = "", repo: str = "", title: str = "",
                        body: str = "", labels=None) -> dict:
    if not owner or not repo or not title.strip():
        return {"success": False, "error": "要 owner、repo、title。"}
    payload: dict[str, Any] = {"title": title, "body": body or ""}
    if isinstance(labels, list) and labels:
        payload["labels"] = [str(x) for x in labels]
    r = _request("POST", _repo_path(owner, repo) + "/issues", body=payload)
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "number": d.get("number"),
            "html_url": d.get("html_url"), "title": d.get("title")}


def github_list_pulls(owner: str = "", repo: str = "", state: str = "open",
                      limit: int = 20) -> dict:
    if not owner or not repo:
        return {"success": False, "error": "要 owner 和 repo。"}
    st = state if state in ("open", "closed", "all") else "open"
    r = _request("GET", _repo_path(owner, repo) + "/pulls",
                 params={"state": st, "per_page": _limit(limit, 20)})
    if not r.get("success"):
        return r
    return {"success": True, "pulls": [{
        "number": p.get("number"), "title": p.get("title"),
        "state": p.get("state"), "draft": p.get("draft", False),
        "user": (p.get("user") or {}).get("login"),
        "head": (p.get("head") or {}).get("ref"),
        "base": (p.get("base") or {}).get("ref"),
        "html_url": p.get("html_url"),
    } for p in r["data"]]}


def github_get_pull(owner: str = "", repo: str = "", number: int = 0,
                    files: bool = True) -> dict:
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    base = "%s/pulls/%d" % (_repo_path(owner, repo), int(number))
    r = _request("GET", base)
    if not r.get("success"):
        return r
    p = r["data"]
    out = {
        "success": True, "number": p.get("number"), "title": p.get("title"),
        "state": p.get("state"), "draft": p.get("draft", False),
        "mergeable": p.get("mergeable"),
        "merged": p.get("merged", False),
        "additions": p.get("additions", 0), "deletions": p.get("deletions", 0),
        "changed_files": p.get("changed_files", 0),
        "head": (p.get("head") or {}).get("ref"),
        "base": (p.get("base") or {}).get("ref"),
        "html_url": p.get("html_url"),
        "body": (p.get("body") or "")[:8000],
    }
    if files:
        rf = _request("GET", base + "/files", params={"per_page": 100})
        if rf.get("success"):
            out["files"] = [{"filename": f.get("filename"),
                             "status": f.get("status"),
                             "additions": f.get("additions", 0),
                             "deletions": f.get("deletions", 0)}
                            for f in rf["data"]]
    return out


def github_create_pull(owner: str = "", repo: str = "", title: str = "",
                       head: str = "", base: str = "", body: str = "") -> dict:
    if not all([owner, repo, title.strip(), head, base]):
        return {"success": False, "error": "要 owner、repo、title、head、base。"}
    r = _request("POST", _repo_path(owner, repo) + "/pulls",
                 body={"title": title, "head": head, "base": base,
                       "body": body or ""})
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "number": d.get("number"),
            "html_url": d.get("html_url"), "title": d.get("title")}


def github_list_commits(owner: str = "", repo: str = "", branch: str = "",
                        limit: int = 20) -> dict:
    if not owner or not repo:
        return {"success": False, "error": "要 owner 和 repo。"}
    params = {"per_page": _limit(limit, 20)}
    if branch:
        params["sha"] = branch
    r = _request("GET", _repo_path(owner, repo) + "/commits", params=params)
    if not r.get("success"):
        return r
    return {"success": True, "commits": [{
        "sha": (c.get("sha") or "")[:10],
        "message": ((c.get("commit") or {}).get("message") or "").split("\n")[0][:200],
        "author": ((c.get("commit") or {}).get("author") or {}).get("name"),
        "date": ((c.get("commit") or {}).get("author") or {}).get("date"),
        "html_url": c.get("html_url"),
    } for c in r["data"]]}


def _read_pr_diff(owner: str, repo: str, number: int, path: str,
                  max_files: int, max_chars: int) -> dict:
    """PR 的 diff 正文（`patch` 字段拼起来）。

    为什么要有它：`get_pull` 只给文件名与增删行数，回答不了"这个 PR
    改了哪些行"。要截断且出声 —— diff 是行数最多的那一类返回，
    一次塞满会把同轮的工具结果挤掉。
    """
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    r = _request("GET", "%s/pulls/%d/files" % (_repo_path(owner, repo), int(number)),
                 params={"per_page": 100})
    if not r.get("success"):
        return r
    files = r["data"] if isinstance(r.get("data"), list) else []
    if path:
        needle = str(path).strip().lower()
        files = [f for f in files
                 if needle in str(f.get("filename") or "").lower()]
    limit_files = _limit(max_files, 20, 100)
    limit_chars = max(500, min(int(max_chars or 4000), 20000))

    parts: list[str] = []
    total = 0
    shown = 0
    omitted = 0
    trimmed = 0
    for f in files:
        if shown >= limit_files:
            omitted += 1
            continue
        remaining = limit_chars - total
        if remaining <= 0:
            omitted += 1
            continue
        head = "%s (%s, +%d/-%d)" % (
            f.get("filename") or "?", f.get("status") or "?",
            int(f.get("additions") or 0), int(f.get("deletions") or 0))
        patch = f.get("patch") or ""
        chunk = head + "\n" + (patch or "（二进制或过大 —— GitHub 省略了 patch）")
        if len(chunk) > remaining:
            chunk = chunk[:remaining] + "\n…（diff 已截断）"
            trimmed += 1
        parts.append(chunk)
        total += len(chunk)
        shown += 1

    out = {
        "success": True,
        "number": int(number),
        "files_listed": len(files),
        "shown_files": shown,
        "omitted_files": omitted,
        "truncated": bool(omitted or trimmed),
        "diff": "\n\n".join(parts),
    }
    if omitted or trimmed:
        out["note"] = (
            "已截断（显示 %d 个文件、%d 字符；还有 %d 个文件没显示）。"
            "先看 `get_pull` 的文件清单，再用 `path=` 只取某个文件，"
            "或用 `max_chars=` 放宽上限。" % (shown, total, omitted))
    return out


def _read_pr_checks(owner: str, repo: str, number: int) -> dict:
    """这个 PR 的检查项 / 能不能合。

    `gh pr checks` 就是这两类数据合起来的：
    `check-runs`（Actions 报的）+ `statuses`（旧的提交状态接口）。
    """
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    r = _request("GET", "%s/pulls/%d" % (_repo_path(owner, repo), int(number)))
    if not r.get("success"):
        return r
    p = r["data"]
    sha = ((p.get("head") or {}).get("sha") or "")
    out = {
        "success": True,
        "number": int(number),
        "head_sha": sha,
        "mergeable": p.get("mergeable"),
        "mergeable_state": p.get("mergeable_state"),
        "checks": [],
        "combined_status": "",
        "statuses": [],
    }
    if sha:
        rc = _request("GET",
                      "%s/commits/%s/check-runs" % (_repo_path(owner, repo), sha),
                      params={"per_page": 100})
        if rc.get("success"):
            out["checks"] = [{
                "name": c.get("name"),
                "status": c.get("status"),
                "conclusion": c.get("conclusion"),
                "started_at": c.get("started_at"),
                "completed_at": c.get("completed_at"),
                "html_url": c.get("html_url"),
                "app": (c.get("app") or {}).get("slug"),
            } for c in ((rc.get("data") or {}).get("check_runs") or [])]
        rs = _request("GET",
                      "%s/commits/%s/status" % (_repo_path(owner, repo), sha))
        if rs.get("success"):
            d = rs.get("data") or {}
            out["combined_status"] = d.get("state") or ""
            out["statuses"] = [{
                "context": s.get("context"),
                "state": s.get("state"),
                "description": s.get("description"),
                "target_url": s.get("target_url"),
            } for s in (d.get("statuses") or [])]

    bad = ("failure", "timed_out", "cancelled", "action_required", "stale")
    out["failing"] = [{"name": c["name"], "conclusion": c["conclusion"]}
                      for c in out["checks"] if c.get("conclusion") in bad]
    if p.get("mergeable") is None:
        out["hint"] = ("mergeable 是 null —— GitHub 还在算（大仓库常见），"
                       "过几秒再查一次。")
    return out


def _read_run_artifacts(owner: str, repo: str, run_id: int, limit: int) -> dict:
    """一次运行产出的产物列表（不下载）。"""
    if not owner or not repo or not run_id:
        return {"success": False, "error": "要 owner、repo、run_id。"}
    r = _request("GET",
                 "%s/actions/runs/%d/artifacts" % (_repo_path(owner, repo), int(run_id)),
                 params={"per_page": _limit(limit, 30)})
    if not r.get("success"):
        return r
    data = r.get("data") or {}
    return {
        "success": True,
        "run_id": int(run_id),
        "total_count": data.get("total_count", 0),
        "artifacts": [{
            "id": a.get("id"),
            "name": a.get("name"),
            "size_in_bytes": a.get("size_in_bytes"),
            "expired": a.get("expired"),
            "created_at": a.get("created_at"),
            "archive_download_url": a.get("archive_download_url"),
        } for a in (data.get("artifacts") or [])],
        "note": "archive_download_url 要带 Authorization 请求头（浏览器直开会 404）。",
    }


# 合并入口
#
# 读、写、合并各一个入口：读的会按 kind 派到具体实现，写的同理。
# 具体实现保留成独立函数（测试与内部调用都按名字用），只是不再各自注册。
# 合并单独一个工具，是因为它是不可逆动作，而框架的 destructive 是按工具声明的
# （不能按 kind 分）；混进写入口会让每一次评论都走破坏性审批，或者让合并静默。

_READ_KINDS = (
    "whoami", "file", "search_code", "search_commits", "list_issues",
    "get_issue", "list_pulls", "get_pull", "pr_diff", "pr_checks",
    "list_commits", "comments", "review_comments", "actions_runs",
    "actions_run", "actions_logs", "run_artifacts", "caches", "workflows",
    "releases", "search_repos", "search_issues",
)

_WRITE_KINDS = (
    "issue", "pull", "comment", "comment_update", "issue_update",
    "pr_review", "pr_update", "pr_update_branch", "actions_rerun",
    "actions_dispatch", "run_cancel", "workflow_toggle", "cache_clear",
    "label_create", "label_update", "label_delete", "release",
    "release_asset",
)

_REVIEW_EVENTS = ("APPROVE", "REQUEST_CHANGES", "COMMENT")
_MERGE_METHODS = ("merge", "squash", "rebase")


def _read_comments(owner: str, repo: str, number: int, limit: int) -> dict:
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    r = _request("GET", "%s/issues/%d/comments" % (_repo_path(owner, repo), int(number)),
                 params={"per_page": _limit(limit, 50)})
    if not r.get("success"):
        return r
    return {"success": True, "comments": [{
        "id": c.get("id"),
        "author": (c.get("user") or {}).get("login"),
        "body": (c.get("body") or "")[:4000],
        "created_at": c.get("created_at"),
        "html_url": c.get("html_url"),
    } for c in r["data"]]}


def _read_actions_runs(owner: str, repo: str, branch: str, status: str,
                       limit: int) -> dict:
    if not owner or not repo:
        return {"success": False, "error": "要 owner 和 repo。"}
    params = {"per_page": _limit(limit, 20)}
    if branch:
        params["branch"] = branch
    if status:
        params["status"] = status
    r = _request("GET", _repo_path(owner, repo) + "/actions/runs", params=params)
    if not r.get("success"):
        return r
    data = r["data"]
    runs = [{
        "id": x.get("id"),
        "name": x.get("name"),
        "display_title": x.get("display_title"),
        "status": x.get("status"),
        "conclusion": x.get("conclusion"),
        "event": x.get("event"),
        "head_branch": x.get("head_branch"),
        "run_number": x.get("run_number"),
        "created_at": x.get("created_at"),
        "updated_at": x.get("updated_at"),
        "html_url": x.get("html_url"),
    } for x in (data.get("workflow_runs") or [])]
    return {"success": True, "total_count": data.get("total_count", len(runs)),
            "runs": runs}


def _read_actions_run(owner: str, repo: str, run_id: int) -> dict:
    if not owner or not repo or not run_id:
        return {"success": False, "error": "要 owner、repo、run_id。"}
    base = "%s/actions/runs/%d" % (_repo_path(owner, repo), int(run_id))
    r = _request("GET", base)
    if not r.get("success"):
        return r
    d = r["data"]
    out = {
        "success": True,
        "id": d.get("id"),
        "name": d.get("name"),
        "display_title": d.get("display_title"),
        "status": d.get("status"),
        "conclusion": d.get("conclusion"),
        "event": d.get("event"),
        "head_branch": d.get("head_branch"),
        "head_sha": (d.get("head_sha") or "")[:10],
        "run_number": d.get("run_number"),
        "created_at": d.get("created_at"),
        "html_url": d.get("html_url"),
    }
    rj = _request("GET", base + "/jobs", params={"per_page": 100})
    if rj.get("success"):
        out["jobs"] = [{
            "id": j.get("id"),
            "name": j.get("name"),
            "status": j.get("status"),
            "conclusion": j.get("conclusion"),
            "started_at": j.get("started_at"),
            "completed_at": j.get("completed_at"),
            "html_url": j.get("html_url"),
            "steps": [{
                "number": s.get("number"),
                "name": s.get("name"),
                "status": s.get("status"),
                "conclusion": s.get("conclusion"),
            } for s in (j.get("steps") or [])],
        } for j in (rj["data"].get("jobs") or [])]
    return out


def _read_actions_logs(owner: str, repo: str, job_id: int,
                       tail_chars: int) -> dict:
    if not owner or not repo or not job_id:
        return {"success": False, "error": "要 owner、repo、job_id。"}
    n = max(1000, min(int(tail_chars or 12000), 60000))
    r = _request("GET",
                 "%s/actions/jobs/%d/logs" % (_repo_path(owner, repo), int(job_id)),
                 text_limit=n)
    if not r.get("success"):
        return r
    text = r.get("text") or ""
    return {"success": True, "job_id": int(job_id), "log": text,
            "truncated": len(text) >= n,
            "note": "日志只保留结尾 %d 字符；要更早的段用 job_id 再取一次。" % n}


def _read_workflows(owner: str, repo: str, limit: int) -> dict:
    if not owner or not repo:
        return {"success": False, "error": "要 owner 和 repo。"}
    r = _request("GET", _repo_path(owner, repo) + "/actions/workflows",
                 params={"per_page": _limit(limit, 50)})
    if not r.get("success"):
        return r
    return {"success": True, "workflows": [{
        "id": w.get("id"),
        "name": w.get("name"),
        "path": w.get("path"),
        "state": w.get("state"),
        "html_url": w.get("html_url"),
    } for w in (r["data"].get("workflows") or [])]}


def _read_releases(owner: str, repo: str, limit: int) -> dict:
    if not owner or not repo:
        return {"success": False, "error": "要 owner 和 repo。"}
    r = _request("GET", _repo_path(owner, repo) + "/releases",
                 params={"per_page": _limit(limit, 20)})
    if not r.get("success"):
        return r
    return {"success": True, "releases": [{
        "id": x.get("id"),
        "tag_name": x.get("tag_name"),
        "name": x.get("name"),
        "draft": x.get("draft"),
        "prerelease": x.get("prerelease"),
        "published_at": x.get("published_at"),
        "assets": len(x.get("assets") or []),
        "html_url": x.get("html_url"),
    } for x in r["data"]]}


def _read_search_repos(query: str, limit: int) -> dict:
    if not query.strip():
        return {"success": False, "error": "缺少 query。"}
    r = _request("GET", "/search/repositories",
                 params={"q": query, "per_page": _limit(limit, 10, 50)})
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "total_count": d.get("total_count", 0),
            "repos": [{
                "full_name": x.get("full_name"),
                "description": (x.get("description") or "")[:500],
                "language": x.get("language"),
                "stars": x.get("stargazers_count"),
                "updated_at": x.get("updated_at"),
                "html_url": x.get("html_url"),
            } for x in (d.get("items") or [])]}


def _read_search_issues(query: str, limit: int) -> dict:
    if not query.strip():
        return {"success": False, "error": "缺少 query。"}
    r = _request("GET", "/search/issues",
                 params={"q": query, "per_page": _limit(limit, 10, 50)})
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "total_count": d.get("total_count", 0),
            "issues": [{
                "number": x.get("number"),
                "title": x.get("title"),
                "state": x.get("state"),
                "is_pull_request": bool(x.get("pull_request")),
                "repository": "/".join(
                    (x.get("repository_url") or "").rsplit("/", 2)[-2:]),
                "html_url": x.get("html_url"),
            } for x in (d.get("items") or [])]}


def _read_review_comments(owner: str, repo: str, number: int, limit: int) -> dict:
    """PR 的行内 review 评论（按文件 / 行给出的那些）。

    与 `comments` 的区别：`comments` 是 issue 级评论（PR 会话里那一串），
    这里带 `path` / `line` —— 回答"哪一行被提了什么意见"。
    """
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    r = _request("GET",
                 "%s/pulls/%d/comments" % (_repo_path(owner, repo), int(number)),
                 params={"per_page": _limit(limit, 50)})
    if not r.get("success"):
        return r
    return {"success": True, "comments": [{
        "id": c.get("id"),
        "author": (c.get("user") or {}).get("login"),
        "body": (c.get("body") or "")[:4000],
        "path": c.get("path"),
        "line": c.get("line") or c.get("original_line"),
        "created_at": c.get("created_at"),
        "html_url": c.get("html_url"),
    } for c in r["data"]]}


def _read_search_commits(query: str, limit: int) -> dict:
    if not str(query or "").strip():
        return {"success": False, "error": "缺少 query。"}
    r = _request("GET", "/search/commits",
                 params={"q": query, "per_page": _limit(limit, 10, 50)},
                 # 提交搜索至今仍走这个 media type；不发送也能被拒或降级。
                 accept="application/vnd.github.cloak-preview+json")
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "total_count": d.get("total_count", 0),
            "commits": [{
                "sha": (c.get("sha") or "")[:10],
                "message": ((c.get("commit") or {}).get("message") or "")
                           .split("\n")[0][:200],
                "author": ((c.get("commit") or {}).get("author") or {}).get("name"),
                "date": ((c.get("commit") or {}).get("author") or {}).get("date"),
                "repository": (c.get("repository") or {}).get("full_name"),
                "html_url": c.get("html_url"),
            } for c in (d.get("items") or [])]}


def _read_caches(owner: str, repo: str, limit: int) -> dict:
    if not owner or not repo:
        return {"success": False, "error": "要 owner 和 repo。"}
    r = _request("GET", _repo_path(owner, repo) + "/actions/caches",
                 params={"per_page": _limit(limit, 30)})
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "total_count": d.get("total_count", 0),
            "caches": [{
                "id": c.get("id"),
                "key": c.get("key"),
                "ref": c.get("ref"),
                "size_in_bytes": c.get("size_in_bytes"),
                "created_at": c.get("created_at"),
                "last_accessed_at": c.get("last_accessed_at"),
            } for c in (d.get("actions_caches") or [])]}


def _write_comment(owner: str, repo: str, number: int, body: str) -> dict:
    if not owner or not repo or not number or not str(body or "").strip():
        return {"success": False, "error": "要 owner、repo、number、body。"}
    r = _request("POST", "%s/issues/%d/comments" % (_repo_path(owner, repo), int(number)),
                 body={"body": body})
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "id": d.get("id"), "html_url": d.get("html_url")}


def _write_issue_update(owner: str, repo: str, number: int, title: str,
                        body: str, state: str, labels, assignees) -> dict:
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    payload: dict[str, Any] = {}
    if str(title or "").strip():
        payload["title"] = title
    if str(body or "").strip():
        payload["body"] = body
    if str(state or "").strip():
        st = str(state).strip().lower()
        if st not in ("open", "closed"):
            return {"success": False, "error": "state 只认 open / closed。"}
        payload["state"] = st
    if labels is not None:
        payload["labels"] = [str(x) for x in labels]
    if assignees is not None:
        payload["assignees"] = [str(x) for x in assignees]
    if not payload:
        return {"success": False, "error": "至少给一个要改的字段。"}
    r = _request("PATCH", "%s/issues/%d" % (_repo_path(owner, repo), int(number)),
                 body=payload)
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "number": d.get("number"), "state": d.get("state"),
            "title": d.get("title"), "html_url": d.get("html_url")}


def _write_pr_update(owner: str, repo: str, number: int, title: str,
                     body: str, state: str, base: str) -> dict:
    """改 PR 的标题 / 正文 / 状态（关闭或重开）/ 目标分支。

    关闭 PR 用 `state="closed"`（可重开，所以不是 destructive）。
    """
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    payload: dict[str, Any] = {}
    if str(title or "").strip():
        payload["title"] = title
    if str(body or "").strip():
        payload["body"] = body
    if str(state or "").strip():
        st = str(state).strip().lower()
        if st not in ("open", "closed"):
            return {"success": False, "error": "state 只认 open / closed。"}
        payload["state"] = st
    if str(base or "").strip():
        payload["base"] = base
    if not payload:
        return {"success": False,
                "error": "至少给一个要改的字段（title / body / state / base）。"}
    r = _request("PATCH", "%s/pulls/%d" % (_repo_path(owner, repo), int(number)),
                 body=payload)
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "number": d.get("number"), "title": d.get("title"),
            "state": d.get("state"),
            "base": ((d.get("base") or {}).get("ref")),
            "html_url": d.get("html_url")}


def _write_pr_update_branch(owner: str, repo: str, number: int,
                            expected_head_sha: str) -> dict:
    """把 base 分支合进 PR 的 head（GitHub 的 "Update branch" 按钮）。"""
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    payload: dict[str, Any] = {}
    if str(expected_head_sha or "").strip():
        payload["expected_head_sha"] = expected_head_sha
    r = _request("PUT",
                 "%s/pulls/%d/update-branch"
                 % (_repo_path(owner, repo), int(number)),
                 body=payload)
    if not r.get("success"):
        return r
    return {"success": True, "number": int(number),
            "message": (r.get("data") or {}).get("message", ""),
            "note": "base 已合进 head；冲突（409）时要在本地解决。"}


def _write_workflow_toggle(owner: str, repo: str, workflow: str,
                           action: str) -> dict:
    """启用 / 禁用一条 workflow（不是触发它）。"""
    if not owner or not repo or not str(workflow or "").strip():
        return {"success": False, "error": "要 owner、repo、workflow。"}
    act = str(action or "").strip().lower()
    if act not in ("enable", "disable"):
        return {"success": False, "error": "action 只认 enable / disable。"}
    r = _request("PUT", "%s/actions/workflows/%s/%s"
                 % (_repo_path(owner, repo), quote(str(workflow), safe=""), act))
    if not r.get("success"):
        return r
    return {"success": True, "workflow": workflow, "action": act}


def _write_cache_clear(owner: str, repo: str, cache_id: int, key: str,
                       branch: str) -> dict:
    """删 Actions 缓存：按 id，或按 key（可选 ref）。缓存会重建，不是不可逆。"""
    if not owner or not repo:
        return {"success": False, "error": "要 owner 和 repo。"}
    base = _repo_path(owner, repo) + "/actions/caches"
    if cache_id:
        r = _request("DELETE", "%s/%d" % (base, int(cache_id)))
    elif str(key or "").strip():
        params = {"key": key}
        if str(branch or "").strip():
            params["ref"] = branch
        r = _request("DELETE", base, params=params)
    else:
        return {"success": False, "error": "要 cache_id，或者 key。"
                                           "（先看 github_read(kind=caches)）"}
    if not r.get("success"):
        return r
    return {"success": True, "cache_id": int(cache_id or 0), "key": key or "",
            "deleted": (r.get("data") or {}).get("total_count")}


def _write_label(owner: str, repo: str, action: str, name: str,
                 new_name: str, color: str, description: str) -> dict:
    """标签的建 / 改 / 删。三种动作同一个入口，按 `action` 分。"""
    if not owner or not repo:
        return {"success": False, "error": "要 owner 和 repo。"}
    act = str(action or "").strip().lower()
    if act not in ("create", "update", "delete"):
        return {"success": False,
                "error": "action 只认 create / update / delete。"}
    if not str(name or "").strip():
        return {"success": False, "error": "要 name（标签名）。"}
    if act == "delete":
        r = _request("DELETE", "%s/labels/%s"
                     % (_repo_path(owner, repo), quote(str(name), safe="")))
        if not r.get("success"):
            return r
        return {"success": True, "deleted": name}
    payload: dict[str, Any] = {}
    if act == "create":
        if not str(color or "").strip():
            return {"success": False,
                    "error": "建标签要 color（6 位十六进制，不带 #）。"}
        payload = {"name": name, "color": str(color).lstrip("#")}
        if str(description or "").strip():
            payload["description"] = description
        r = _request("POST", _repo_path(owner, repo) + "/labels", body=payload)
    else:
        if str(new_name or "").strip():
            payload["new_name"] = new_name
        if str(color or "").strip():
            payload["color"] = str(color).lstrip("#")
        if str(description or "").strip():
            payload["description"] = description
        if not payload:
            return {"success": False,
                    "error": "更新至少给一个字段（new_name / color / description）。"}
        r = _request("PATCH", "%s/labels/%s"
                     % (_repo_path(owner, repo), quote(str(name), safe="")),
                     body=payload)
    if not r.get("success"):
        return r
    d = r.get("data") or {}
    return {"success": True, "name": d.get("name", name),
            "color": d.get("color"), "description": d.get("description")}


def _write_comment_update(owner: str, repo: str, comment_id: int,
                          body: str) -> dict:
    """改一条 issue / PR 评论的正文（删除走 `github_comment_delete`）。"""
    if not owner or not repo or not comment_id:
        return {"success": False, "error": "要 owner、repo、comment_id。"}
    if not str(body or "").strip():
        return {"success": False, "error": "要 body（新的评论正文）。"}
    r = _request("PATCH", "%s/issues/comments/%d"
                 % (_repo_path(owner, repo), int(comment_id)),
                 body={"body": body})
    if not r.get("success"):
        return r
    d = r.get("data") or {}
    return {"success": True, "id": d.get("id"), "html_url": d.get("html_url")}


def _write_pr_review(owner: str, repo: str, number: int, event: str,
                     body: str) -> dict:
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    ev = str(event or "").strip().upper()
    if ev not in _REVIEW_EVENTS:
        return {"success": False,
                "error": "event 只认 %s。" % " / ".join(_REVIEW_EVENTS)}
    if ev != "APPROVE" and not str(body or "").strip():
        return {"success": False, "error": "COMMENT / REQUEST_CHANGES 要写 body。"}
    r = _request("POST", "%s/pulls/%d/reviews" % (_repo_path(owner, repo), int(number)),
                 body={"event": ev, "body": body or ""})
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "id": d.get("id"), "state": d.get("state"),
            "html_url": d.get("html_url")}


def _write_actions_rerun(owner: str, repo: str, run_id: int,
                         failed_only: bool) -> dict:
    if not owner or not repo or not run_id:
        return {"success": False, "error": "要 owner、repo、run_id。"}
    tail = "/rerun-failed-jobs" if failed_only else "/rerun"
    r = _request("POST", "%s/actions/runs/%d%s"
                 % (_repo_path(owner, repo), int(run_id), tail))
    if not r.get("success"):
        return r
    return {"success": True, "run_id": int(run_id),
            "mode": "failed_only" if failed_only else "all",
            "note": "已提交重跑；结果用 github_read(kind=actions_run) 看。"}


def _write_actions_dispatch(owner: str, repo: str, workflow: str, ref: str,
                            inputs) -> dict:
    if not owner or not repo or not str(workflow or "").strip() or not str(ref or "").strip():
        return {"success": False, "error": "要 owner、repo、workflow、ref。"}
    payload: dict[str, Any] = {"ref": ref}
    if isinstance(inputs, dict) and inputs:
        payload["inputs"] = {str(k): str(v) for k, v in inputs.items()}
    r = _request("POST", "%s/actions/workflows/%s/dispatches"
                 % (_repo_path(owner, repo), workflow), body=payload)
    if not r.get("success"):
        return r
    return {"success": True, "workflow": workflow, "ref": ref,
            "note": "已触发；运行记录用 github_read(kind=actions_runs) 看。"}


def _write_release(owner: str, repo: str, tag_name: str, name: str, body: str,
                   draft: bool, prerelease: bool) -> dict:
    if not owner or not repo or not str(tag_name or "").strip():
        return {"success": False, "error": "要 owner、repo、tag_name。"}
    payload = {"tag_name": tag_name, "name": name or tag_name,
               "body": body or "", "draft": bool(draft),
               "prerelease": bool(prerelease)}
    r = _request("POST", _repo_path(owner, repo) + "/releases", body=payload)
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": True, "id": d.get("id"), "tag_name": d.get("tag_name"),
            "html_url": d.get("html_url")}


def _write_run_cancel(owner: str, repo: str, run_id: int) -> dict:
    if not owner or not repo or not run_id:
        return {"success": False, "error": "要 owner、repo、run_id。"}
    r = _request("POST",
                 "%s/actions/runs/%d/cancel" % (_repo_path(owner, repo), int(run_id)))
    if not r.get("success"):
        return r
    return {"success": True, "run_id": int(run_id), "status": r.get("status", 202),
            "note": "已请求取消；跑完当前步骤后状态会变成 cancelled，"
                    "用 actions_run 复查。"}


def _file_chunks(fh):
    """按块读文件 —— 内存占用与文件大小无关。"""
    while True:
        block = fh.read(_CHUNK)
        if not block:
            break
        yield block


def _write_release_asset(owner: str, repo: str, release_id: int,
                         tag_name: str, file_path: str) -> dict:
    """给一个 Release 上传资产（二进制走 `uploads.github.com`）。"""
    if not owner or not repo or not str(file_path or "").strip():
        return {"success": False, "error": "要 owner、repo、file_path。"}
    if not _token():
        return _no_token()
    if _security is None:
        return {"success": False,
                "error": "SecurityGuard 未初始化，拒绝读本地文件。"}
    try:
        resolved = Path(_security.validate_path(str(file_path), "read"))
    except Exception as exc:                                  # noqa: BLE001
        return {"success": False, "error": "文件路径没有通过校验：%s" % exc}
    if not resolved.is_file():
        return {"success": False, "error": "找不到文件：%s" % file_path}
    size = resolved.stat().st_size
    if size <= 0:
        return {"success": False, "error": "文件是空的，不传。"}
    if size > _MAX_ASSET_BYTES:
        return {"success": False,
                "error": "文件 %.1f GB，超过 GitHub 单个资产 2 GB 的上限。"
                         % (size / (1024 ** 3))}
    rid = int(release_id or 0)
    if rid <= 0:
        if not str(tag_name or "").strip():
            return {"success": False,
                    "error": "要 release_id；或者给 tag_name，按标签找 Release。"}
        rr = _request("GET", _repo_path(owner, repo) + "/releases/tags/"
                      + quote(str(tag_name), safe=""))
        if not rr.get("success"):
            return rr
        rid = int((rr.get("data") or {}).get("id") or 0)
        if rid <= 0:
            return {"success": False, "error": "那个 tag 下找不到 Release。"}
    ctype = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    headers = _headers()
    headers["Content-Type"] = ctype
    # 显式长度 + 分块内容：httpx 会按 Content-Length 发，
    #   不转成 chunked（GitHub 的上传端点要求能算出体长）。
    headers["Content-Length"] = str(size)
    try:
        with open(resolved, "rb") as fh:
            with _client(_UPLOAD_TIMEOUT_S) as c:
                r = c.request(
                    "POST",
                    UPLOADS + _repo_path(owner, repo)
                    + "/releases/%d/assets" % rid,
                    headers=headers,
                    params={"name": resolved.name},
                    content=_file_chunks(fh))
    except Exception as exc:                                  # noqa: BLE001
        return _net_error(exc)
    res = _finish(r)
    if not res.get("success"):
        return res
    d = res.get("data") or {}
    return {"success": True, "id": d.get("id"), "name": d.get("name"),
            "state": d.get("state"), "size": d.get("size"),
            "browser_download_url": d.get("browser_download_url")}


def github_comment_delete(owner: str = "", repo: str = "",
                          comment_id: int = 0) -> dict:
    """删除一条 issue / PR 评论。不可逆（GitHub 没有回收站）。

    单独一个工具，不并进 `github_write`：`destructive` 是按工具声明的
    （不能按 kind 分）—— 混进写入口会让每次评论都走破坏性审批。
    """
    if not owner or not repo or not comment_id:
        return {"success": False, "error": "要 owner、repo、comment_id。"}
    r = _request("DELETE", "%s/issues/comments/%d"
                 % (_repo_path(owner, repo), int(comment_id)))
    if not r.get("success"):
        return r
    return {"success": True, "comment_id": int(comment_id),
            "note": "评论已删除。"}


def github_read(
    kind: str = "",
    owner: str = "",
    repo: str = "",
    path: str = "",
    ref: str = "",
    query: str = "",
    limit: int = 0,
    state: str = "",
    number: int = 0,
    comments: int = 0,
    files: bool = True,
    branch: str = "",
    run_id: int = 0,
    job_id: int = 0,
    status: str = "",
    tail_chars: int = 0,
    max_files: int = 0,
    max_chars: int = 0,
) -> dict:
    """按 kind 读 GitHub。

    默认值在这里补齐：`limit` 0 表示"按各 kind 的默认"，
    `state` 空串 = open，`comments` 0 = 10。
    """
    k = str(kind or "").strip().lower()
    if k == "whoami":
        return github_whoami()
    if k == "file":
        return github_get_file(owner, repo, path, ref)
    if k == "search_code":
        return github_search_code(query, limit or 10)
    if k == "search_commits":
        return _read_search_commits(query, limit or 10)
    if k == "list_issues":
        return github_list_issues(owner, repo, state or "open", limit or 20)
    if k == "get_issue":
        return github_get_issue(owner, repo, number, comments or 10)
    if k == "list_pulls":
        return github_list_pulls(owner, repo, state or "open", limit or 20)
    if k == "get_pull":
        return github_get_pull(owner, repo, number, files)
    if k == "pr_diff":
        return _read_pr_diff(owner, repo, number, path, max_files, max_chars)
    if k == "pr_checks":
        return _read_pr_checks(owner, repo, number)
    if k == "run_artifacts":
        return _read_run_artifacts(owner, repo, run_id, limit or 30)
    if k == "review_comments":
        return _read_review_comments(owner, repo, number, limit or 50)
    if k == "caches":
        return _read_caches(owner, repo, limit or 30)
    if k == "list_commits":
        return github_list_commits(owner, repo, branch, limit or 20)
    if k == "comments":
        return _read_comments(owner, repo, number, limit or 50)
    if k == "actions_runs":
        return _read_actions_runs(owner, repo, branch, status, limit or 20)
    if k == "actions_run":
        return _read_actions_run(owner, repo, run_id)
    if k == "actions_logs":
        return _read_actions_logs(owner, repo, job_id, tail_chars or 12000)
    if k == "workflows":
        return _read_workflows(owner, repo, limit or 50)
    if k == "releases":
        return _read_releases(owner, repo, limit or 20)
    if k == "search_repos":
        return _read_search_repos(query, limit or 10)
    if k == "search_issues":
        return _read_search_issues(query, limit or 10)
    return {"success": False,
            "error": "kind 只认 %s（收到 %r）" % (" / ".join(_READ_KINDS), kind)}


def github_write(
    kind: str = "",
    owner: str = "",
    repo: str = "",
    title: str = "",
    body: str = "",
    labels=None,
    head: str = "",
    base: str = "",
    number: int = 0,
    state: str = "",
    assignees=None,
    event: str = "",
    run_id: int = 0,
    failed_only: bool = False,
    workflow: str = "",
    ref: str = "",
    inputs=None,
    tag_name: str = "",
    name: str = "",
    draft: bool = False,
    prerelease: bool = False,
    release_id: int = 0,
    file_path: str = "",
    comment_id: int = 0,
    cache_id: int = 0,
    key: str = "",
    color: str = "",
    description: str = "",
    new_name: str = "",
    action: str = "",
    expected_head_sha: str = "",
) -> dict:
    """按 kind 写 GitHub：建 issue/PR、评论、改 issue、审 PR、重跑/触发
    workflow、发 release / 传资产、取消运行。PR 合并单独走
    `github_pr_merge`，删评论走 `github_comment_delete`。"""
    k = str(kind or "").strip().lower()
    if k == "issue":
        return github_create_issue(owner, repo, title, body, labels)
    if k == "pull":
        return github_create_pull(owner, repo, title, head, base, body)
    if k == "comment":
        return _write_comment(owner, repo, number, body)
    if k == "issue_update":
        return _write_issue_update(owner, repo, number, title, body, state,
                                   labels, assignees)
    if k == "pr_update":
        return _write_pr_update(owner, repo, number, title, body, state, base)
    if k == "pr_update_branch":
        return _write_pr_update_branch(owner, repo, number, expected_head_sha)
    if k == "workflow_toggle":
        return _write_workflow_toggle(owner, repo, workflow, action)
    if k == "cache_clear":
        return _write_cache_clear(owner, repo, cache_id, key, ref)
    if k in ("label_create", "label_update", "label_delete"):
        return _write_label(owner, repo, k[len("label_"):], name, new_name,
                            color, description)
    if k == "comment_update":
        return _write_comment_update(owner, repo, comment_id, body)
    if k == "pr_review":
        return _write_pr_review(owner, repo, number, event, body)
    if k == "actions_rerun":
        return _write_actions_rerun(owner, repo, run_id, failed_only)
    if k == "actions_dispatch":
        return _write_actions_dispatch(owner, repo, workflow, ref, inputs)
    if k == "release":
        return _write_release(owner, repo, tag_name, name, body, draft,
                              prerelease)
    if k == "release_asset":
        return _write_release_asset(owner, repo, release_id, tag_name, file_path)
    if k == "run_cancel":
        return _write_run_cancel(owner, repo, run_id)
    return {"success": False,
            "error": "kind 只认 %s（收到 %r）" % (" / ".join(_WRITE_KINDS), kind)}


def github_pr_merge(owner: str = "", repo: str = "", number: int = 0,
                    merge_method: str = "merge", commit_title: str = "",
                    commit_message: str = "") -> dict:
    """合并一个 PR（不可逆；合不了会由 GitHub 返回 405/409）。"""
    if not owner or not repo or not number:
        return {"success": False, "error": "要 owner、repo、number。"}
    mm = str(merge_method or "merge").strip().lower()
    if mm not in _MERGE_METHODS:
        return {"success": False,
                "error": "merge_method 只认 %s。" % " / ".join(_MERGE_METHODS)}
    payload: dict[str, Any] = {"merge_method": mm}
    if commit_title:
        payload["commit_title"] = commit_title
    if commit_message:
        payload["commit_message"] = commit_message
    r = _request("PUT", "%s/pulls/%d/merge" % (_repo_path(owner, repo), int(number)),
                 body=payload)
    if not r.get("success"):
        return r
    d = r["data"]
    return {"success": bool(d.get("merged")), "merged": bool(d.get("merged")),
            "sha": d.get("sha"), "message": d.get("message")}
