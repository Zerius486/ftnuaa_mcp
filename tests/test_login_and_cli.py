"""Offline unit tests for credential import, visible browser login (mock CDP), and CLI config."""

from __future__ import annotations

import base64
import io
import json
import os
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from websockets.sync.server import serve as ws_serve

from ftnuaa_mcp import browser_login as bl
from ftnuaa_mcp.auth import parse_import_text, save_auth_file, save_cookie_file
from ftnuaa_mcp.cli import build_parser, render_client_config
from ftnuaa_mcp.config import Settings


def _make_jwt(exp: float) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp, "sub": "u"}).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def test_parse_import_all_formats() -> None:
    tok = _make_jwt(time.time() + 3600)

    # 1a. bash Copy as cURL
    bash_curl = (
        "curl 'http://ft.nuaa.edu.cn/jy-application-resourcemanage/v1/currentuser' \\\n"
        f"  -H 'jwt-token: {tok}' \\\n"
        "  -b 'jy-application-resourcemanage=RM_COOKIE; iPlanetDirectoryPro=SSO_COOKIE'"
    )
    res_bash = parse_import_text(bash_curl)
    assert res_bash["detected_format"] == "curl"
    assert res_bash["jwt_token"] == tok
    assert {c["name"] for c in res_bash["cookies"]} == {"jy-application-resourcemanage", "iPlanetDirectoryPro"}
    rm_cookie = next(c for c in res_bash["cookies"] if c["name"] == "jy-application-resourcemanage")
    assert rm_cookie["path"] == "/jy-application-resourcemanage/"

    # 1b. Windows cmd Copy as cURL
    cmd_curl = (
        'curl ^"http://ft.nuaa.edu.cn/jy-application-resourcemanage/v1/currentuser^" ^\n'
        f'  -H ^"JWT-Token: {tok}^" ^\n'
        '  -H ^"Cookie: jy-application-resourcemanage=WIN_RM^"'
    )
    res_cmd = parse_import_text(cmd_curl)
    assert res_cmd["detected_format"] == "curl"
    assert res_cmd["jwt_token"] == tok
    assert res_cmd["cookies"][0]["value"] == "WIN_RM"

    # 2. auth.json
    res_auth = parse_import_text(json.dumps({"jwt_token": tok, "refresh_token": "REF"}))
    assert res_auth["detected_format"] == "auth_json"
    assert res_auth["jwt_token"] == tok
    assert res_auth["refresh_token"] == "REF"

    # 3. Cookie-Editor JSON
    res_cjson = parse_import_text(
        json.dumps([{"name": "jy-application-resourcemanage", "value": "CVAL", "domain": "ft.nuaa.edu.cn", "path": "/jy-application-resourcemanage/", "httpOnly": True}])
    )
    assert res_cjson["detected_format"] == "cookie_json"
    assert res_cjson["cookies"][0]["value"] == "CVAL"

    # 4. Netscape cookies.txt
    netscape = (
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_ft.nuaa.edu.cn\tFALSE\t/jy-application-resourcemanage/\tFALSE\t0\tjy-application-resourcemanage\tNSVAL\n"
    )
    res_ns = parse_import_text(netscape)
    assert res_ns["detected_format"] == "netscape_cookies"
    assert res_ns["cookies"][0]["value"] == "NSVAL"
    assert res_ns["cookies"][0]["httpOnly"] is True

    # 5. Raw JWT
    res_jwt = parse_import_text(tok)
    assert res_jwt["detected_format"] == "jwt"
    assert res_jwt["jwt_token"] == tok

    # 6. Raw Cookie header
    res_hdr = parse_import_text("Cookie: jy-application-resourcemanage=HDRVAL; _ga=GA1")
    assert res_hdr["detected_format"] == "cookie_header"
    assert len(res_hdr["cookies"]) == 2
    assert res_hdr["cookies"][0]["path"] == "/jy-application-resourcemanage/"

    # Invalid inputs
    with pytest.raises(ValueError):
        parse_import_text("   ")
    with pytest.raises(ValueError):
        parse_import_text("hello world without credentials")


def test_save_files_atomic_0600(tmp_path: Path) -> None:
    tok = _make_jwt(time.time() + 3600)
    auth_path = save_auth_file(tmp_path / "auth.json", tok, "REFRESH_123")
    cookie_path = save_cookie_file(
        tmp_path / "cookie.json",
        [{"name": "jy-application-resourcemanage", "value": "RM", "domain": "ft.nuaa.edu.cn", "path": "/jy-application-resourcemanage/", "httpOnly": True}],
    )
    assert json.loads(auth_path.read_text(encoding="utf-8"))["jwt_token"] == tok
    assert json.loads(cookie_path.read_text(encoding="utf-8"))[0]["name"] == "jy-application-resourcemanage"
    if os.name == "posix":
        assert stat.S_IMODE(auth_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(cookie_path.stat().st_mode) == 0o600


def test_find_browser_explicit_and_headless_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bin = tmp_path / "fake-chrome"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    assert bl.find_chromium_browser(str(fake_bin)) == str(fake_bin.resolve())
    with pytest.raises(bl.LoginError):
        bl.find_chromium_browser(str(tmp_path / "does-not-exist"))

    monkeypatch.setattr(bl.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with pytest.raises(bl.LoginError, match="auth import"):
        bl.check_gui_available()


def test_browser_login_mock_cdp_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tok = _make_jwt(time.time() + 7200)
    events: dict[str, Any] = {"browser_closed": False}

    def ws_handler(ws: Any) -> None:
        for raw in ws:
            msg = json.loads(raw)
            mid = msg["id"]
            method = msg["method"]
            if method == "Runtime.evaluate":
                ws.send(
                    json.dumps(
                        {
                            "id": mid,
                            "result": {
                                "result": {
                                    "type": "object",
                                    "value": {"jwt_token": tok, "refresh_token": "MOCK_REFRESH"},
                                }
                            },
                        }
                    )
                )
            elif method == "Network.getAllCookies":
                ws.send(
                    json.dumps(
                        {
                            "id": mid,
                            "result": {
                                "cookies": [
                                    {
                                        "name": "jy-application-resourcemanage",
                                        "value": "MOCK_RM_COOKIE",
                                        "domain": "ft.nuaa.edu.cn",
                                        "path": "/jy-application-resourcemanage/",
                                        "httpOnly": True,
                                        "expires": time.time() + 86400,
                                    },
                                    {
                                        "name": "unrelated",
                                        "value": "IGNORE_ME",
                                        "domain": "example.com",
                                        "path": "/",
                                    },
                                ]
                            },
                        }
                    )
                )
            elif method == "Browser.close":
                events["browser_closed"] = True
                ws.send(json.dumps({"id": mid, "result": {}}))
                return

    ws_server = ws_serve(ws_handler, "127.0.0.1", 0)
    ws_port = ws_server.socket.getsockname()[1]
    ws_url = f"ws://127.0.0.1:{ws_port}"
    ws_thread = threading.Thread(target=ws_server.serve_forever, daemon=True)
    ws_thread.start()

    class MockCDPHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/json/version":
                body = json.dumps({"webSocketDebuggerUrl": ws_url}).encode()
            elif self.path == "/json/list":
                body = json.dumps(
                    [
                        {
                            "type": "page",
                            "url": "http://ft.nuaa.edu.cn/jy-application-resourcemanage-ui/#/home",
                            "webSocketDebuggerUrl": ws_url,
                        }
                    ]
                ).encode()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    http_server = ThreadingHTTPServer(("127.0.0.1", 0), MockCDPHandler)
    http_port = http_server.server_address[1]
    http_thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    http_thread.start()

    class DummyProc:
        def poll(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            return None

    fake_bin = tmp_path / "chrome"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(bl, "check_gui_available", lambda: None)
    monkeypatch.setattr(bl, "_pick_free_port", lambda: http_port)
    monkeypatch.setattr(bl.subprocess, "Popen", lambda *a, **kw: DummyProc())

    settings = Settings(
        base_url="http://ft.nuaa.edu.cn/jy-application-resourcemanage",
        project_root=tmp_path,
        cookie_file=None,
        auth_file=None,
        jwt_token_env="",
        cookie_env="",
        download_dir=tmp_path / "downloads",
    )

    try:
        res = bl.browser_login(settings, browser_path=str(fake_bin), timeout_sec=15.0)
    finally:
        http_server.shutdown()
        http_server.server_close()
        ws_server.shutdown()

    assert events["browser_closed"] is True
    assert res["has_jwt"] is True
    assert res["has_session_cookie"] is True
    assert res["cookie_count"] == 1
    # Never return secret values in metadata
    dumped = json.dumps(res)
    assert tok not in dumped
    assert "MOCK_RM_COOKIE" not in dumped
    assert "MOCK_REFRESH" not in dumped

    auth_file = tmp_path / "auth.json"
    cookie_file = tmp_path / "cookie.json"
    assert auth_file.is_file() and cookie_file.is_file()
    assert json.loads(auth_file.read_text(encoding="utf-8")) == {"jwt_token": tok, "refresh_token": "MOCK_REFRESH"}
    saved_cookies = json.loads(cookie_file.read_text(encoding="utf-8"))
    assert len(saved_cookies) == 1 and saved_cookies[0]["name"] == "jy-application-resourcemanage"
    if os.name == "posix":
        assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(cookie_file.stat().st_mode) == 0o600


def test_render_client_config() -> None:
    ag_cfg = json.loads(render_client_config("antigravity"))
    assert ag_cfg["mcpServers"]["ftnuaa_mcp"]["args"] == ["-m", "ftnuaa_mcp.server"]
    assert ag_cfg["mcpServers"]["ftnuaa_mcp"]["timeoutSeconds"] == 600

    codex_cfg = render_client_config("codex")
    assert "codex mcp add ftnuaa_mcp" in codex_cfg
    assert "tool_timeout_sec = 600" in codex_cfg

    claude_cfg = json.loads(render_client_config("claude"))
    assert "timeoutSeconds" not in claude_cfg["mcpServers"]["ftnuaa_mcp"]


def test_parse_oauth2_token_json_and_401() -> None:
    tok = _make_jwt(time.time() + 3600)
    raw_ok = json.dumps(
        {
            "code": "0",
            "status": 200,
            "result": {
                "jwt_token": tok,
                "refresh_token": "MOCK_REF",
                "expires_in": 86400,
            },
        }
    )
    parsed = parse_import_text(raw_ok)
    assert parsed["detected_format"] == "oauth2_token_json"
    assert parsed["jwt_token"] == tok
    assert parsed["refresh_token"] == "MOCK_REF"

    raw_401 = json.dumps({"code": "-1", "message": "用户未登录或登录已过期", "status": 401})
    with pytest.raises(ValueError, match="401"):
        parse_import_text(raw_401)


def test_read_pasted_credential_single_and_multiline() -> None:
    tok = _make_jwt(time.time() + 3600)

    # Single-line /oauth2/token JSON completes on first line without EOF
    single_line = json.dumps({"code": "0", "status": 200, "result": {"jwt_token": tok}}) + "\nignored tail\n"
    res1 = bl.read_pasted_credential(inp=io.StringIO(single_line))
    assert res1["detected_format"] == "oauth2_token_json"
    assert res1["jwt_token"] == tok

    # Multi-line pretty-printed JSON
    pretty = json.dumps({"jwt_token": tok, "refresh_token": "REF_MULTI"}, indent=2) + "\n"
    res2 = bl.read_pasted_credential(inp=io.StringIO(pretty))
    assert res2["detected_format"] == "auth_json"
    assert res2["refresh_token"] == "REF_MULTI"

    # Multi-line bash Copy as cURL
    curl_multi = (
        "curl 'http://ft.nuaa.edu.cn/jy-application-resourcemanage/v1/currentuser' \\\n"
        f"  -H 'jwt-token: {tok}'\n"
    )
    res3 = bl.read_pasted_credential(inp=io.StringIO(curl_multi))
    assert res3["detected_format"] == "curl"
    assert res3["jwt_token"] == tok


def test_terminal_url_login_end_to_end(tmp_path: Path) -> None:
    tok = _make_jwt(time.time() + 7200)
    inp = io.StringIO(json.dumps({"code": "0", "status": 200, "result": {"jwt_token": tok, "refresh_token": "MOCK_REF"}}) + "\n")
    out = io.StringIO()
    settings = Settings(
        base_url="http://ft.nuaa.edu.cn/jy-application-resourcemanage",
        project_root=tmp_path,
        cookie_file=None,
        auth_file=None,
        jwt_token_env="",
        cookie_env="",
        download_dir=tmp_path / "downloads",
    )

    res = bl.terminal_url_login(settings, open_browser=False, inp=inp, out=out)
    printed = out.getvalue()
    assert bl.TERMINAL_LOGIN_URL in printed
    assert bl.TOKEN_PAGE_URL in printed

    assert res["detected_format"] == "oauth2_token_json"
    assert res["has_jwt"] is True
    assert tok not in json.dumps(res)
    assert "MOCK_REF" not in json.dumps(res)

    auth_file = tmp_path / "auth.json"
    assert auth_file.is_file()
    assert json.loads(auth_file.read_text(encoding="utf-8")) == {"jwt_token": tok, "refresh_token": "MOCK_REF"}
    if os.name == "posix":
        assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600


def test_cli_login_flags_and_dsh_config() -> None:
    parser = build_parser()
    a_default = parser.parse_args(["login"])
    assert a_default.auto is False and a_default.open is False
    a_open = parser.parse_args(["login", "--open"])
    assert a_open.open is True and a_open.auto is False
    a_auto = parser.parse_args(["login", "--auto", "--keep-open"])
    assert a_auto.auto is True and a_auto.keep_open is True

    dsh_cfg = render_client_config("dsh")
    assert "mcp-ftnuaa-mcp" in dsh_cfg
    assert "toolCallTimeoutMs: 600000" in dsh_cfg
    assert "FTNUAA_DOWNLOAD_DIR" in dsh_cfg

    ag_cfg = json.loads(render_client_config("antigravity"))
    assert "FTNUAA_DOWNLOAD_DIR" in ag_cfg["mcpServers"]["ftnuaa_mcp"]["env"]


def test_read_pasted_multiline_curl_and_headerless_netscape() -> None:
    tok = _make_jwt(time.time() + 3600)
    # Multi-line curl where line 1 already contains a Cookie header and line 2 holds jwt-token
    curl_two_lines = (
        "curl 'http://ft.nuaa.edu.cn/jy-application-resourcemanage/v1/currentuser' -b 'jy-application-resourcemanage=RM' \\\n"
        f"  -H 'jwt-token: {tok}'\n"
    )
    res_curl = bl.read_pasted_credential(inp=io.StringIO(curl_two_lines))
    assert res_curl["detected_format"] == "curl"
    assert res_curl["jwt_token"] == tok
    assert res_curl["cookies"][0]["value"] == "RM"

    # Headerless Netscape cookies.txt with 2 lines must NOT stop at line 1
    ns_headerless = (
        "ft.nuaa.edu.cn\tFALSE\t/jy-application-resourcemanage/\tFALSE\t0\tjy-application-resourcemanage\tRM2\n"
        ".nuaa.edu.cn\tTRUE\t/\tFALSE\t0\tiPlanetDirectoryPro\tSSO2\n"
    )
    res_ns = bl.read_pasted_credential(inp=io.StringIO(ns_headerless))
    assert res_ns["detected_format"] == "netscape_cookies"
    assert {c["name"] for c in res_ns["cookies"]} == {"jy-application-resourcemanage", "iPlanetDirectoryPro"}


def test_sync_ssh_rejects_option_injection_and_uses_dashdash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cred = tmp_path / "auth.json"
    cred.write_text('{"jwt_token": "x"}', encoding="utf-8")

    with pytest.raises(bl.LoginError, match="无效"):
        bl.sync_credentials_over_ssh("-oProxyCommand=bad", [cred])

    seen_cmds: list[list[str]] = []

    class DummyCompleted:
        returncode = 0
        stderr = b""

    def fake_run(cmd: list[str], **kwargs: object) -> DummyCompleted:
        seen_cmds.append(cmd)
        assert kwargs.get("timeout") == 30
        return DummyCompleted()

    monkeypatch.setattr(bl.subprocess, "run", fake_run)
    res = bl.sync_credentials_over_ssh("myhost", [cred])
    assert res["synced"] == ["myhost:~/projects/ftnuaa_mcp/auth.json"]
    assert "--" in seen_cmds[0]
    assert seen_cmds[0][seen_cmds[0].index("--") + 1] == "myhost"
