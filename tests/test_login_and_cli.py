"""Offline unit tests for credential import, visible browser login (mock CDP), and CLI config."""

from __future__ import annotations

import base64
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
from ftnuaa_mcp.cli import render_client_config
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
