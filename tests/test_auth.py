"""Offline unit tests for credential parsing, path filtering, and JWT lifecycle."""

from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path

import httpx
import pytest

from ftnuaa_mcp.auth import (
    AuthenticationError,
    TokenManager,
    build_cookie_header,
    load_cookies,
)
from ftnuaa_mcp.client import FtnuaaClient
from ftnuaa_mcp.config import Settings


def _make_jwt(exp: float) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp, "sub": "secret_user"}).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    defaults = dict(
        base_url="http://ft.nuaa.edu.cn/jy-application-resourcemanage",
        project_root=tmp_path,
        cookie_file=None,
        auth_file=None,
        jwt_token_env="",
        cookie_env="",
        download_dir=tmp_path / "downloads",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_load_cookie_editor_json_and_path_filter(tmp_path: Path) -> None:
    cookie_path = tmp_path / "cookie.json"
    future = time.time() + 3600
    cookie_path.write_text(
        json.dumps(
            [
                {
                    "name": "jy-application-resourcemanage",
                    "value": "SECRET_RM_VAL",
                    "domain": "ft.nuaa.edu.cn",
                    "path": "/jy-application-resourcemanage/",
                    "httpOnly": True,
                    "expirationDate": future,
                },
                {
                    "name": "iPlanetDirectoryPro",
                    "value": "SECRET_SSO_VAL",
                    "domain": ".nuaa.edu.cn",
                    "path": "/",
                    "httpOnly": True,
                },
                {
                    "name": "other_path_cookie",
                    "value": "SHOULD_NOT_MATCH",
                    "domain": "ft.nuaa.edu.cn",
                    "path": "/jy-portal/",
                },
                {
                    "name": "expired_cookie",
                    "value": "EXPIRED",
                    "domain": "ft.nuaa.edu.cn",
                    "path": "/",
                    "expirationDate": time.time() - 60,
                },
            ]
        ),
        encoding="utf-8",
    )
    cookies = load_cookies(cookie_path)
    hdr = build_cookie_header(cookies, "ft.nuaa.edu.cn", "/jy-application-resourcemanage/oauth2/token")
    assert "jy-application-resourcemanage=SECRET_RM_VAL" in hdr
    assert "iPlanetDirectoryPro=SECRET_SSO_VAL" in hdr
    assert "other_path_cookie" not in hdr
    assert "expired_cookie" not in hdr


def test_load_netscape_cookies_txt(tmp_path: Path) -> None:
    txt_path = tmp_path / "cookies.txt"
    exp = int(time.time() + 3600)
    txt_path.write_text(
        "\n".join(
            [
                "# Netscape HTTP Cookie File",
                f"#HttpOnly_ft.nuaa.edu.cn\tFALSE\t/jy-application-resourcemanage/\tFALSE\t{exp}\tjy-application-resourcemanage\tNETSCAPE_RM",
                f".nuaa.edu.cn\tTRUE\t/\tFALSE\t0\tfc_session\tNETSCAPE_FC",
            ]
        ),
        encoding="utf-8",
    )
    cookies = load_cookies(txt_path)
    assert len(cookies) == 2
    assert cookies[0]["httpOnly"] is True
    hdr = build_cookie_header(cookies, "ft.nuaa.edu.cn", "/jy-application-resourcemanage/oauth2/token")
    assert "jy-application-resourcemanage=NETSCAPE_RM" in hdr
    assert "fc_session=NETSCAPE_FC" in hdr


def test_auth_json_priority_and_no_secret_leak(tmp_path: Path) -> None:
    tok = _make_jwt(time.time() + 7200)
    auth_path = tmp_path / "auth.json"
    auth_path.write_text(json.dumps({"jwt_token": tok, "refresh_token": "SUPER_SECRET_REFRESH"}), encoding="utf-8")

    cookie_path = tmp_path / "cookie.json"
    cookie_path.write_text(
        json.dumps(
            [
                {
                    "name": "jy-application-resourcemanage",
                    "value": "SUPER_SECRET_COOKIE",
                    "domain": "ft.nuaa.edu.cn",
                    "path": "/jy-application-resourcemanage/",
                }
            ]
        ),
        encoding="utf-8",
    )
    settings = _make_settings(tmp_path, auth_file=auth_path, cookie_file=cookie_path)
    tm = TokenManager(settings)

    status = tm.inspect_local_status()
    dumped = json.dumps(status)
    assert "SUPER_SECRET_COOKIE" not in dumped
    assert "SUPER_SECRET_REFRESH" not in dumped
    assert tok not in dumped
    assert status["credentials_ready"] is True
    assert status["cookie_file"]["has_session_cookie"] is True
    assert status["auth_file"]["is_fresh"] is True

    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Should not hit network when auth.json is fresh: {req.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as hc:
        assert tm.get_token(hc) == tok


def test_cookie_exchange_extracts_result_jwt_and_hot_reloads(tmp_path: Path) -> None:
    cookie_path = tmp_path / "cookie.json"
    cookie_path.write_text(
        json.dumps(
            [
                {
                    "name": "jy-application-resourcemanage",
                    "value": "COOKIE_V1",
                    "domain": "ft.nuaa.edu.cn",
                    "path": "/jy-application-resourcemanage/",
                }
            ]
        ),
        encoding="utf-8",
    )
    tok1 = _make_jwt(time.time() + 7200)
    tok2 = _make_jwt(time.time() + 7200)
    seen_cookies: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_cookies.append(req.headers.get("cookie", ""))
        token = tok1 if "COOKIE_V1" in req.headers.get("cookie", "") else tok2
        return httpx.Response(200, json={"code": "0", "status": 200, "result": {"jwt_token": token, "expires_in": 86400}})

    settings = _make_settings(tmp_path, cookie_file=cookie_path)
    tm = TokenManager(settings)
    with httpx.Client(transport=httpx.MockTransport(handler)) as hc:
        assert tm.get_token(hc) == tok1
        assert tm.get_token(hc) == tok1  # cached
        assert len(seen_cookies) == 1

        # Update cookie file with a bumped mtime
        cookie_path.write_text(
            json.dumps(
                [
                    {
                        "name": "jy-application-resourcemanage",
                        "value": "COOKIE_V2",
                        "domain": "ft.nuaa.edu.cn",
                        "path": "/jy-application-resourcemanage/",
                    }
                ]
            ),
            encoding="utf-8",
        )
        stat = cookie_path.stat()
        os.utime(cookie_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        assert tm.get_token(hc) == tok2
        assert len(seen_cookies) == 2


def test_client_retries_once_on_401(tmp_path: Path) -> None:
    cookie_path = tmp_path / "cookie.json"
    cookie_path.write_text(
        json.dumps(
            [
                {
                    "name": "jy-application-resourcemanage",
                    "value": "RM_COOKIE",
                    "domain": "ft.nuaa.edu.cn",
                    "path": "/jy-application-resourcemanage/",
                }
            ]
        ),
        encoding="utf-8",
    )
    tok1 = _make_jwt(time.time() + 7200)
    tok2 = _make_jwt(time.time() + 10800)
    token_calls = 0
    user_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal token_calls, user_calls
        if req.url.path.endswith("/oauth2/token"):
            token_calls += 1
            return httpx.Response(
                200,
                json={"code": "0", "status": 200, "result": {"jwt_token": tok1 if token_calls == 1 else tok2, "expires_in": 86400}},
            )
        if req.url.path.endswith("/v1/currentuser"):
            user_calls += 1
            if req.headers.get("jwt-token") == tok1:
                return httpx.Response(401, json={"status": 401, "error": "Unauthorized"})
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "data": {
                        "id": "1",
                        "userCode": "001",
                        "userName": "Tester",
                        "orgaName": "College",
                        "userRoleCode": ["student"],
                        "userEmail": "hidden@example.com",
                        "userPhoneNum": "13800000000",
                    },
                },
            )
        return httpx.Response(404)

    settings = _make_settings(tmp_path, cookie_file=cookie_path)
    with FtnuaaClient(settings, transport=httpx.MockTransport(handler)) as client:
        user = client.get_current_user()
    assert user_calls == 2
    assert token_calls == 2
    assert user == {"id": "1", "user_code": "001", "user_name": "Tester", "org_name": "College", "roles": ["student"]}


def test_missing_credentials_raises(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    tm = TokenManager(settings)
    with httpx.Client() as hc:
        with pytest.raises(AuthenticationError):
            tm.get_token(hc)
