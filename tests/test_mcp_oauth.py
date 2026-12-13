"""MCP 的 OAuth：发现 -> 注册 -> 授权码 + PKCE -> 换令牌 -> 刷新 -> 登出。

全部打本地假授权服务器，不联网。

判据：

1. 发现走 RFC 9728 的路径感知地址，失败退回根地址；
2. PKCE 真的校上了（假服务器会验 challenge == S256(verifier)）；
3. state 不匹配 -> 拒绝，不落盘；
4. 令牌只在 `data/runtime/mcp_oauth/`，刷新后换新值；
5. 没有令牌 / 刷新失败 -> `NeedsAuth`（"需要登录"不是"连不上"）。

用法::

    cd <仓库根>
    .venv/Scripts/python.exe tests/test_mcp_oauth.py

ASCII-only 输出。
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

_PROJECT_ROOT = Path(__file__).parent.parent.resolve()
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core import mcp_oauth as OA                       # noqa: E402


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class _FakeAS:
    """最小的授权服务器：元数据 / 注册 / 授权 / 换令牌 / 刷新。"""

    def __init__(self):
        self.base = ""
        self.challenge = ""
        self.token_requests: list[dict] = []
        self.refresh_status = 200
        self.httpd = None

    def start(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _json(self, payload, status=200):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):                                  # noqa: N802
                split = urlsplit(self.path)
                if split.path.startswith("/.well-known/oauth-protected-resource"):
                    self._json({"resource": outer.base + "/mcp",
                                "authorization_servers": [outer.base]})
                    return
                if split.path == "/.well-known/oauth-authorization-server":
                    self._json({
                        "issuer": outer.base,
                        "authorization_endpoint": outer.base + "/authorize",
                        "token_endpoint": outer.base + "/token",
                        "registration_endpoint": outer.base + "/register",
                    })
                    return
                if split.path == "/authorize":
                    query = parse_qs(split.query)
                    outer.challenge = (query.get("code_challenge") or [""])[0]
                    redirect = (query.get("redirect_uri") or [""])[0]
                    state = (query.get("state") or [""])[0]
                    loc = redirect + "?" + urlencode({"code": "CODE1", "state": state})
                    self.send_response(302)
                    self.send_header("Location", loc)
                    self.end_headers()
                    return
                self._json({"error": "not found"}, 404)

            def do_POST(self):                                 # noqa: N802
                split = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8")
                form = {k: v[0] for k, v in parse_qs(body).items()}
                if split.path == "/register":
                    self._json({"client_id": "client-1"})
                    return
                if split.path == "/token":
                    outer.token_requests.append(form)
                    if form.get("grant_type") == "refresh_token":
                        if outer.refresh_status >= 400:
                            self._json({"error": "invalid_grant"}, outer.refresh_status)
                            return
                        self._json({"access_token": "AT2", "token_type": "Bearer",
                                    "expires_in": 3600})
                        return
                    verifier = form.get("code_verifier") or ""
                    ok = _b64(hashlib.sha256(verifier.encode()).digest()) == outer.challenge
                    if not ok:
                        self._json({"error": "invalid_grant"}, 400)
                        return
                    self._json({"access_token": "AT1", "refresh_token": "RT1",
                                "token_type": "Bearer", "expires_in": 3600})
                    return
                self._json({"error": "not found"}, 404)

            def log_message(self, format, *args):              # 静音
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:                                      # noqa: BLE001
            pass


def _get(url: str, follow: bool = False):
    import httpx
    with httpx.Client(follow_redirects=follow, timeout=10) as client:
        return client.get(url)


def _wait_done(name: str, timeout: float = 8.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = OA.login_status(name)
        if st.get("status") in ("done", "error"):
            return st
        time.sleep(0.05)
    return OA.login_status(name)


def test_full_login_refresh_logout():
    as_srv = _FakeAS()
    as_srv.start()
    tmp = tempfile.TemporaryDirectory()
    real_dir = OA.TOKEN_DIR
    OA.TOKEN_DIR = Path(tmp.name)
    try:
        got = OA.start_login("demo", as_srv.base + "/mcp",
                             open_browser=False, timeout=10)
        assert got["auth_url"].startswith(as_srv.base + "/authorize"), got
        # 模拟浏览器：授权端点回 302，回调地址交回本地监听器。
        resp = _get(got["auth_url"])
        assert resp.status_code == 302, resp.status_code
        assert _get(resp.headers["Location"]).status_code == 200
        st = _wait_done("demo")
        assert st["status"] == "done", st
        assert OA.has_token("demo")
        headers = OA.authorization_headers("demo")
        assert headers["Authorization"] == "Bearer AT1", headers

        # 过期 -> 刷新换新令牌。
        path = OA.store_path("demo")
        data = json.loads(path.read_text(encoding="utf-8"))
        data["expires_at"] = time.time() - 10
        path.write_text(json.dumps(data), encoding="utf-8")
        headers = OA.authorization_headers("demo")
        assert headers["Authorization"] == "Bearer AT2", headers
        assert as_srv.token_requests[-1]["grant_type"] == "refresh_token"

        # 登出 -> 没有令牌 -> NeedsAuth。
        assert OA.forget("demo") is True
        assert not OA.has_token("demo")
        try:
            OA.authorization_headers("demo")
        except OA.NeedsAuth:
            pass
        else:
            raise AssertionError("没有令牌时应当抛 NeedsAuth")
        print("  [ok] 登录 / 刷新 / 登出 全链")
    finally:
        OA.TOKEN_DIR = real_dir
        tmp.cleanup()
        as_srv.close()


def test_state_mismatch_is_rejected():
    as_srv = _FakeAS()
    as_srv.start()
    tmp = tempfile.TemporaryDirectory()
    real_dir = OA.TOKEN_DIR
    OA.TOKEN_DIR = Path(tmp.name)
    try:
        got = OA.start_login("demo2", as_srv.base + "/mcp",
                             open_browser=False, timeout=10)
        callback = got["redirect_uri"] + "?" + urlencode(
            {"code": "CODE1", "state": "wrong-state"})
        try:
            OA.finish_login("demo2", callback)
        except OA.OAuthError as exc:
            assert "state" in str(exc), exc
        else:
            raise AssertionError("state 不匹配应当被拒")
        assert not OA.has_token("demo2")
        print("  [ok] state 不匹配被拒，且没有落令牌")
    finally:
        OA.TOKEN_DIR = real_dir
        tmp.cleanup()
        as_srv.close()


def test_pkce_is_verified():
    """假服务器验不过 PKCE 就回 400 —— 这条证明我们发的是真的 challenge。"""
    as_srv = _FakeAS()
    as_srv.start()
    tmp = tempfile.TemporaryDirectory()
    real_dir = OA.TOKEN_DIR
    OA.TOKEN_DIR = Path(tmp.name)
    try:
        got = OA.start_login("demo3", as_srv.base + "/mcp",
                             open_browser=False, timeout=10)
        _get(got["auth_url"])
        # 直接调 finish_login 用的也是存下来的 verifier，PKCE 必须能过。
        from urllib.parse import parse_qs as _pq
        # 先让监听器收不到回调：用 finish_login 手动交。
        callback = got["redirect_uri"] + "?" + urlencode(
            {"code": "CODE1", "state": got["state"]})
        OA.finish_login("demo3", callback)
        assert OA.has_token("demo3")
        assert as_srv.token_requests[-1].get("code_verifier")
        print("  [ok] PKCE challenge 被服务器验过")
    finally:
        OA.TOKEN_DIR = real_dir
        tmp.cleanup()
        as_srv.close()


def test_store_file_does_not_contain_plain_paths_outside():
    """令牌文件只落在 TOKEN_DIR 里，且名字做过安全化。"""
    weird = "../../etc/passwd"
    path = OA.store_path(weird)
    assert path.parent == OA.TOKEN_DIR, path
    assert "/" not in path.name and "\\" not in path.name, path.name
    assert path.name not in (".", ".."), path.name
    print("  [ok] 令牌路径做过安全化")


def _seed_expired_token(server: str, base: str) -> Path:
    path = OA.store_path(server)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "access_token": "OLD", "refresh_token": "RT", "token_type": "Bearer",
        "expires_at": time.time() - 10, "token_endpoint": base + "/token",
        "client_id": "c1",
    }), encoding="utf-8")
    return path


def test_a_revoked_refresh_token_clears_the_store():
    """刷新令牌被服务端拒绝（4xx）-> 本地令牌清掉，状态才说得出「需要登录」。"""
    as_srv = _FakeAS()
    as_srv.refresh_status = 400
    as_srv.start()
    tmp = tempfile.TemporaryDirectory()
    real_dir = OA.TOKEN_DIR
    OA.TOKEN_DIR = Path(tmp.name)
    try:
        path = _seed_expired_token("demo", as_srv.base)
        try:
            OA.authorization_headers("demo")
        except OA.NeedsAuth:
            pass
        else:
            raise AssertionError("刷新被拒时应当抛 NeedsAuth")
        assert not OA.has_token("demo")
        assert not path.exists(), path
        print("  [ok] 4xx 拒绝 -> 本地令牌被清掉")
    finally:
        OA.TOKEN_DIR = real_dir
        tmp.cleanup()
        as_srv.close()


def test_a_transient_refresh_failure_keeps_the_store():
    """5xx 是暂时故障：这一次要登录态，但令牌留着（下一次还能刷）。"""
    as_srv = _FakeAS()
    as_srv.refresh_status = 503
    as_srv.start()
    tmp = tempfile.TemporaryDirectory()
    real_dir = OA.TOKEN_DIR
    OA.TOKEN_DIR = Path(tmp.name)
    try:
        _seed_expired_token("demo", as_srv.base)
        try:
            OA.authorization_headers("demo")
        except OA.NeedsAuth:
            pass
        else:
            raise AssertionError("刷新失败时应当抛 NeedsAuth")
        assert OA.has_token("demo")
        print("  [ok] 5xx -> 令牌保留")
    finally:
        OA.TOKEN_DIR = real_dir
        tmp.cleanup()
        as_srv.close()


def _main():
    tests = [(n, o) for n, o in sorted(globals().items())
             if n.startswith("test_") and callable(o)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS  " + name)
        except AssertionError as exc:
            failed += 1
            print("FAIL  " + name + ": " + str(exc))
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print("ERROR " + name + ": " + type(exc).__name__ + ": " + str(exc))
    print("")
    print("%d/%d passed" % (len(tests) - failed, len(tests)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())
