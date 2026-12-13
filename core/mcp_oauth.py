"""MCP 的 OAuth 登录与令牌保管。

一条链：服务器元数据 -> 授权服务器元数据 -> 动态注册客户端 -> 授权码 + PKCE ->
本机回环收回调 -> 换令牌 -> 刷新 / 登出。

三件事写死：

1. 令牌只落在 `data/runtime/mcp_oauth/<服务器>.json`，权限尽量收到 600；
   任何一行日志、任何一个回执都不打印令牌本身。
2. 状态可判定：没有令牌 / 刷新失败 -> `NeedsAuth`；调用方据此显示"需要登录"，
   不当成"连不上"。
3. 回环地址只监听 `127.0.0.1`；`state` 与 PKCE 校验不通过一律拒绝。
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

__all__ = [
    "NeedsAuth", "OAuthError", "authorization_headers", "forget",
    "has_token", "refresh", "start_login", "finish_login", "login_status",
    "store_path",
]

TOKEN_DIR = Path("data") / "runtime" / "mcp_oauth"

#: 提前多少秒当作"快过期"（刷新留出余量）。
_EXPIRY_SKEW = 60
#: 等回调的上限。
LOGIN_TIMEOUT = 300.0


class NeedsAuth(Exception):
    """需要（重新）登录。带 `server` 与可选 `url`，供上层拼下一步。"""

    def __init__(self, server: str, reason: str = ""):
        self.server = server
        self.reason = reason
        super().__init__(reason or ("MCP 服务器 %s 需要登录" % server))


class OAuthError(Exception):
    """流程本身失败（元数据、注册、换令牌）。

    `status` 只在令牌端点的 HTTP 回应里带 —— 4xx 表示令牌被拒（刷新令牌
    可能已撤销），5xx / 非 JSON 是暂时故障。调用方据此决定要不要清本地令牌。
    """

    def __init__(self, message: str, status: int | None = None):
        self.status = status
        super().__init__(message)


# -- 令牌文件 ---------------------------------------------------------------

def _safe_name(server: str) -> str:
    raw = str(server or "").strip() or "server"
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", raw)
    if safe != raw or safe.startswith(".") or len(safe) > 80:
        safe = safe[:60] + "-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    # 去掉开头的点，免得 `.` / `..` 之类在文件系统那层有别的含义。
    safe = safe.lstrip(".") or "server"
    return safe


def store_path(server: str) -> Path:
    return TOKEN_DIR / (_safe_name(server) + ".json")


def _load(server: str) -> dict:
    try:
        data = json.loads(store_path(server).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(server: str, data: dict) -> None:
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    path = store_path(server)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def forget(server: str) -> bool:
    """清掉这台服务器的本地令牌（登出）。"""
    try:
        store_path(server).unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def has_token(server: str) -> bool:
    data = _load(server)
    return bool(data.get("access_token") or data.get("refresh_token"))


# -- HTTP 小工具（都跟设置页那一档代理走） ---------------------------------

def _http(method: str, url: str, *, json_body: Any = None,
          form: dict | None = None, timeout: float = 20.0):
    import httpx
    from core import net_proxy

    client = net_proxy.httpx_client(httpx.Client, url=url, timeout=timeout,
                                    follow_redirects=False)
    request: dict = {}
    if json_body is not None:
        request["json"] = json_body
        request["headers"] = {"Accept": "application/json",
                              "Content-Type": "application/json"}
    if form is not None:
        request["data"] = form
        request["headers"] = {"Accept": "application/json",
                              "Content-Type": "application/x-www-form-urlencoded"}
    try:
        return client.request(method, url, **request)
    finally:
        client.close()


def _json_or_error(resp, what: str) -> dict:
    try:
        data = resp.json()
    except ValueError as exc:
        raise OAuthError("%s 返回的不是 JSON（HTTP %s）" % (what, resp.status_code),
                         status=resp.status_code) from exc
    if resp.status_code >= 400:
        raise OAuthError("%s 失败（HTTP %s）" % (what, resp.status_code),
                         status=resp.status_code)
    return data if isinstance(data, dict) else {}


def _origin(url: str) -> str:
    split = urlsplit(url)
    return urlunsplit((split.scheme, split.netloc, "", "", ""))


def _resource_metadata_urls(url: str) -> list[str]:
    """RFC 9728 的两条候选：路径感知那条优先，根那条兜底。"""
    split = urlsplit(url)
    origin = _origin(url)
    path = (split.path or "").rstrip("/")
    if not path:
        return [origin + "/.well-known/oauth-protected-resource"]
    # 路径感知的形式是把资源路径接在 well-known 之后。
    joined = origin + "/.well-known/oauth-protected-resource" + quote(path)
    return [joined, origin + "/.well-known/oauth-protected-resource"]


def _wwa_resource_metadata(headers: dict) -> str:
    """从 401 的 WWW-Authenticate 里抠 resource_metadata。"""
    raw = ""
    for key, value in (headers or {}).items():
        if str(key).lower() == "www-authenticate":
            raw = str(value)
            break
    m = re.search(r'resource_metadata="([^"]+)"', raw)
    return m.group(1) if m else ""


def discover(url: str) -> dict:
    """找到授权服务器的元数据（authorization/token/registration 三个端点）。"""
    issuer = ""
    resource = ""
    for candidate in _resource_metadata_urls(url):
        try:
            resp = _http("GET", candidate)
        except Exception as exc:                                 # noqa: BLE001
            raise OAuthError("取资源元数据失败：%s" % exc) from exc
        if resp.status_code == 200:
            meta = _json_or_error(resp, "资源元数据")
            servers = meta.get("authorization_servers") or []
            if isinstance(servers, list) and servers:
                issuer = str(servers[0])
            resource = str(meta.get("resource") or url)
            break
    if not issuer:
        # 401 那条路：有的服务器只在鉴权挑战里给这个地址。
        try:
            resp = _http("GET", url)
            hinted = _wwa_resource_metadata(dict(resp.headers))
            if hinted:
                meta = _json_or_error(_http("GET", hinted), "资源元数据")
                servers = meta.get("authorization_servers") or []
                if isinstance(servers, list) and servers:
                    issuer = str(servers[0])
                resource = str(meta.get("resource") or url)
        except OAuthError:
            raise
        except Exception:
            issuer = ""
    if not issuer:
        raise OAuthError("找不到授权服务器（服务器没有公开元数据，也没有给出鉴权挑战）")

    candidates = [
        issuer.rstrip("/") + "/.well-known/oauth-authorization-server",
        issuer.rstrip("/") + "/.well-known/openid-configuration",
    ]
    for candidate in candidates:
        try:
            resp = _http("GET", candidate)
        except Exception:                                        # noqa: BLE001
            continue
        if resp.status_code != 200:
            continue
        meta = _json_or_error(resp, "授权服务器元数据")
        if meta.get("authorization_endpoint") and meta.get("token_endpoint"):
            meta["_issuer"] = issuer
            meta["_resource"] = resource or url
            return meta
    raise OAuthError("授权服务器元数据缺少必要的端点")


def _register(meta: dict, redirect_uri: str) -> dict:
    """动态注册（没有注册端点时，交给调用方从配置里给 client_id）。"""
    endpoint = str(meta.get("registration_endpoint") or "")
    if not endpoint:
        return {}
    body = {
        "client_name": "Crannia",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    resp = _http("POST", endpoint, json_body=body)
    return _json_or_error(resp, "客户端注册")


# -- 回环回调 ---------------------------------------------------------------

class _Callback:
    """一个只收一次的本地回调监听（127.0.0.1，随机端口）。"""

    def __init__(self):
        self.code = ""
        self.state = ""
        self.error = ""
        self.done = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):                                  # noqa: N802
                query = parse_qs(urlsplit(self.path).query)
                outer.code = (query.get("code") or [""])[0]
                outer.state = (query.get("state") or [""])[0]
                outer.error = (query.get("error") or [""])[0]
                body = ("<html><body><p>登录完成，可以关闭这个页面。</p></body></html>"
                        if not outer.error else
                        "<html><body><p>登录没有完成：%s</p></body></html>"
                        % html.escape(outer.error))
                data = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                outer.done.set()

            def log_message(self, format, *args):              # 静音
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def redirect_uri(self) -> str:
        return "http://127.0.0.1:%d/callback" % self.port

    def start(self):
        self.thread.start()

    def wait(self, timeout: float) -> bool:
        return self.done.wait(timeout)

    def close(self):
        try:
            self.server.shutdown()
        except Exception:                                        # noqa: BLE001
            pass
        try:
            self.server.server_close()
        except Exception:                                        # noqa: BLE001
            pass


# -- 进行中的登录 ------------------------------------------------------------

_pending: dict[str, dict] = {}
_lock = threading.Lock()


def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).decode().rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


def start_login(server: str, url: str, *, cfg: dict | None = None,
                open_browser: bool = True, timeout: float = LOGIN_TIMEOUT) -> dict:
    """开始一次登录。立刻返回授权地址；回调由后台线程收。

    `open_browser=False` 时只给地址，等用户把回调地址交回来（`finish_login`）。
    """
    cfg = dict(cfg or {})
    meta = discover(url)
    callback = _Callback()
    callback.start()
    try:
        reg = _register(meta, callback.redirect_uri)
    except Exception:
        callback.close()
        raise
    client_id = str(cfg.get("client_id") or reg.get("client_id") or "")
    if not client_id:
        callback.close()
        raise OAuthError("授权服务器没有注册端点，配置里也没给 client_id")
    client_secret = str(cfg.get("client_secret") or reg.get("client_secret") or "")
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": callback.redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    scopes = str(cfg.get("scopes") or "").strip()
    if scopes:
        params["scope"] = scopes
    if meta.get("_resource"):
        params["resource"] = meta["_resource"]
    auth_url = str(meta["authorization_endpoint"])
    auth_url += ("&" if "?" in auth_url else "?") + urlencode(params)

    entry = {
        "server": server,
        "url": url,
        "auth_url": auth_url,
        "meta": meta,
        "redirect_uri": callback.redirect_uri,
        "client_id": client_id,
        "client_secret": client_secret,
        "code_verifier": verifier,
        "state": state,
        "callback": callback,
        "status": "pending",
        "error": "",
        "started_at": time.time(),
    }
    with _lock:
        _pending[server] = entry

    def _wait():
        got = callback.wait(timeout)
        try:
            if entry["status"] != "pending":
                return                     # 已经由 finish_login 收过尾了
            if not got:
                entry["status"] = "error"
                entry["error"] = "等回调超时"
                return
            if callback.error:
                entry["status"] = "error"
                entry["error"] = callback.error
                return
            _complete(entry, callback.code, callback.state)
        except Exception as exc:                                 # noqa: BLE001
            entry["status"] = "error"
            entry["error"] = "%s: %s" % (type(exc).__name__, exc)
        finally:
            callback.close()

    # 等待线程负责超时与收尾；回调处理本身在 HTTP 那一条线程里。
    threading.Thread(target=_wait, daemon=True).start()
    if open_browser:
        try:
            webbrowser.open(auth_url)
        except Exception:                                        # noqa: BLE001
            pass
    return {"ok": True, "server": server, "auth_url": auth_url,
            "redirect_uri": callback.redirect_uri, "state": state,
            "expires_in": int(timeout)}


def _complete(entry: dict, code: str, state: str) -> None:
    if not code:
        raise OAuthError(entry.get("error") or "回调里没有授权码")
    if state != entry["state"]:
        raise OAuthError("回调的 state 不匹配")
    meta = entry["meta"]
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": entry["redirect_uri"],
        "client_id": entry["client_id"],
        "code_verifier": entry["code_verifier"],
    }
    if entry.get("client_secret"):
        form["client_secret"] = entry["client_secret"]
    resp = _http("POST", str(meta["token_endpoint"]), form=form)
    data = _json_or_error(resp, "换令牌")
    if not data.get("access_token"):
        raise OAuthError("令牌响应里没有 access_token")
    _store(entry["server"], entry["url"], meta, entry["client_id"],
           entry.get("client_secret") or "", data)
    entry["status"] = "done"
    entry["error"] = ""


def finish_login(server: str, callback_url: str) -> dict:
    """手动把回调地址交回来（无浏览器 / 回调没被监听器收到时）。"""
    with _lock:
        entry = _pending.get(server)
    if not entry:
        raise OAuthError("没有进行中的登录：%s" % server)
    query = parse_qs(urlsplit(callback_url).query)
    code = (query.get("code") or [""])[0]
    state = (query.get("state") or [""])[0]
    _complete(entry, code, state)
    entry["status"] = "done"
    return login_status(server)


def login_status(server: str) -> dict:
    with _lock:
        entry = _pending.get(server)
    if not entry:
        return {"status": "idle"}
    return {"status": entry.get("status") or "pending",
            "error": entry.get("error") or "",
            "auth_url": "" if entry.get("status") == "done" else (entry.get("auth_url") or ""),
            "has_token": has_token(server)}


def _store(server: str, url: str, meta: dict, client_id: str,
           client_secret: str, token: dict) -> None:
    now = time.time()
    try:
        expires_in = float(token.get("expires_in") or 0)
    except (TypeError, ValueError):
        expires_in = 0.0
    data = {
        "server": server,
        "mcp_url": url,
        "issuer": meta.get("_issuer") or "",
        "resource": meta.get("_resource") or url,
        "authorization_endpoint": meta.get("authorization_endpoint") or "",
        "token_endpoint": meta.get("token_endpoint") or "",
        "registration_endpoint": meta.get("registration_endpoint") or "",
        "client_id": client_id,
        "client_secret": client_secret,
        "access_token": token.get("access_token") or "",
        "refresh_token": token.get("refresh_token") or "",
        "token_type": token.get("token_type") or "Bearer",
        "scope": token.get("scope") or "",
        "expires_at": (now + expires_in) if expires_in else 0.0,
    }
    _save(server, data)


def _refresh(server: str, data: dict) -> dict:
    endpoint = str(data.get("token_endpoint") or "")
    refresh_token = str(data.get("refresh_token") or "")
    if not endpoint or not refresh_token:
        raise NeedsAuth(server, "登录已过期，需要重新登录")
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": str(data.get("client_id") or ""),
    }
    if data.get("client_secret"):
        form["client_secret"] = str(data["client_secret"])
    if data.get("resource"):
        form["resource"] = str(data["resource"])
    try:
        resp = _http("POST", endpoint, form=form)
        token = _json_or_error(resp, "刷新令牌")
    except OAuthError as exc:
        # 4xx = 授权服务器明确拒绝了这颗刷新令牌（撤销 / 过期）。
        #   把本地那颗也清掉，否则 `has_token()` 一直为真，界面会显示
        #   「未连接」而不是「需要登录」—— 用户不知道该点登录。
        #   5xx / 非 JSON 是暂时故障，留着令牌，下一次还能刷。
        if getattr(exc, "status", None) in (400, 401, 403):
            forget(server)
        raise NeedsAuth(server, "登录已过期，需要重新登录") from exc
    if not token.get("access_token"):
        raise NeedsAuth(server, "刷新令牌没有返回 access_token")
    meta = {"_issuer": data.get("issuer") or "",
            "_resource": data.get("resource") or data.get("mcp_url") or "",
            "authorization_endpoint": data.get("authorization_endpoint") or "",
            "token_endpoint": endpoint,
            "registration_endpoint": data.get("registration_endpoint") or ""}
    merged = dict(token)
    if not merged.get("refresh_token"):
        merged["refresh_token"] = refresh_token
    _store(server, str(data.get("mcp_url") or ""), meta,
           str(data.get("client_id") or ""), str(data.get("client_secret") or ""),
           merged)
    return _load(server)


def refresh(server: str) -> dict:
    return _refresh(server, _load(server))


def authorization_headers(server: str, *, force: bool = False) -> dict:
    """给这台服务器的请求头。没有令牌 / 刷新失败 -> NeedsAuth。"""
    data = _load(server)
    if not data:
        raise NeedsAuth(server)
    token = str(data.get("access_token") or "")
    expires_at = float(data.get("expires_at") or 0)
    needs = force or not token or (expires_at and expires_at - _EXPIRY_SKEW <= time.time())
    if needs:
        data = _refresh(server, data)
        token = str(data.get("access_token") or "")
        if not token:
            raise NeedsAuth(server)
    return {"Authorization": "%s %s" % (data.get("token_type") or "Bearer", token)}
