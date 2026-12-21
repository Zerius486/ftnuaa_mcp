"""Credential loading, cookie path filtering, and JWT lifecycle management."""

from __future__ import annotations

import base64
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .config import Settings

REQUIRED_SESSION_COOKIE = "jy-application-resourcemanage"
_EXPIRY_BUFFER_SECONDS = 300.0


class AuthenticationError(RuntimeError):
    """Raised when local credentials are missing, expired, or rejected."""


def decode_jwt_exp(token: str) -> float | None:
    """Decode JWT `exp` claim without signature verification."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    exp = payload.get("exp")
    if isinstance(exp, (int, float)):
        return float(exp)
    return None


def _is_token_fresh(token: str, now: float | None = None) -> bool:
    if not token:
        return False
    exp = decode_jwt_exp(token)
    if exp is None:
        return True
    current = time.time() if now is None else now
    return exp - _EXPIRY_BUFFER_SECONDS > current


def _format_ts(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat()


def parse_cookie_header_string(raw: str, default_domain: str = "ft.nuaa.edu.cn") -> list[dict[str, Any]]:
    cookies: list[dict[str, Any]] = []
    for part in raw.split(";"):
        chunk = part.strip()
        if not chunk or "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            cookies.append({"name": name, "value": value, "domain": default_domain, "path": "/"})
    return cookies


def _atomic_write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(text, encoding="utf-8")
    if os.name == "posix":
        os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, path)
    return path


def save_auth_file(path: Path, jwt_token: str, refresh_token: str = "") -> Path:
    """Atomically write auth.json with restrictive permissions (0600 on POSIX)."""
    payload: dict[str, str] = {"jwt_token": jwt_token.strip()}
    if refresh_token:
        payload["refresh_token"] = refresh_token.strip()
    return _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def save_cookie_file(path: Path, cookies: list[dict[str, Any]]) -> Path:
    """Atomically write Cookie-Editor-compatible cookie.json with restrictive permissions."""
    normalized: list[dict[str, Any]] = []
    for c in cookies:
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        item: dict[str, Any] = {
            "name": name,
            "value": str(c.get("value") or ""),
            "domain": str(c.get("domain") or "ft.nuaa.edu.cn"),
            "path": str(c.get("path") or "/"),
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        exp = c.get("expirationDate")
        if isinstance(exp, (int, float)) and exp > 0:
            item["expirationDate"] = exp
        normalized.append(item)
    return _atomic_write_text(path, json.dumps(normalized, ensure_ascii=False, indent=2) + "\n")


def _looks_like_jwt(text: str) -> bool:
    candidate = text.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return False
    parts = candidate.split(".")
    if len(parts) != 3 or not parts[0].startswith("eyJ"):
        return False
    pad = "=" * (-len(parts[0]) % 4)
    try:
        header = json.loads(base64.urlsafe_b64decode(parts[0] + pad).decode("utf-8"))
        return isinstance(header, dict) and ("alg" in header or "typ" in header)
    except Exception:
        return False


def _parse_curl_command(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract jwt-token header and cookies from bash/zsh/PowerShell/cmd Copy-as-cURL."""
    # Unescape line continuations and caret escapes used by bash/cmd/PowerShell
    cleaned = re.sub(r"\\\r?\n", " ", text)
    cleaned = re.sub(r"`\r?\n", " ", cleaned)
    cleaned = re.sub(r"\^\r?\n", " ", cleaned)
    cleaned = cleaned.replace('^"', '"').replace("^'", "'")
    # Convert PowerShell backtick-escaped quotes if present
    cleaned = cleaned.replace('`"', '"')

    jwt_token = ""
    cookie_parts: list[str] = []

    # Match -H / --header with quoted value (single or double quotes)
    for m in re.finditer(r"(?:-H|--header)\s+(?:'([^']*)'|\"([^\"]*)\")", cleaned):
        hdr = m.group(1) if m.group(1) is not None else m.group(2)
        if ":" not in hdr:
            continue
        k, v = hdr.split(":", 1)
        k_low = k.strip().lower()
        v = v.strip()
        if k_low == "jwt-token" and v:
            jwt_token = v
        elif k_low == "cookie" and v:
            cookie_parts.append(v)

    # Match -b / --cookie
    for m in re.finditer(r"(?:-b|--cookie)\s+(?:'([^']*)'|\"([^\"]*)\"|([^\s]+))", cleaned):
        val = next((g for g in m.groups() if g is not None), "").strip()
        if val:
            cookie_parts.append(val)

    cookies: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_hdr in cookie_parts:
        for c in parse_cookie_header_string(raw_hdr, default_domain="ft.nuaa.edu.cn"):
            # Path hint for the known session cookie
            if c["name"] == REQUIRED_SESSION_COOKIE:
                c["path"] = "/jy-application-resourcemanage/"
            if c["name"] not in seen:
                seen.add(c["name"])
                cookies.append(c)

    return jwt_token, cookies


def _parse_cookies_from_text(text: str) -> list[dict[str, Any]]:
    cookies: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        http_only = False
        if line.startswith("#HttpOnly_"):
            http_only = True
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _include_sub, cpath, _secure, expires, name, value = parts[:7]
        name = name.strip()
        if not name:
            continue
        exp_val: float | None = None
        try:
            exp_num = float(expires)
            exp_val = exp_num if exp_num > 0 else None
        except ValueError:
            exp_val = None
        cookies.append(
            {
                "name": name,
                "value": value,
                "domain": domain.strip(),
                "path": cpath.strip() or "/",
                "httpOnly": http_only,
                "expirationDate": exp_val,
            }
        )
    return cookies


def parse_import_text(raw: str) -> dict[str, Any]:
    """Parse credentials from cURL, auth.json, Cookie-Editor JSON, Netscape cookies.txt, JWT, or Cookie header."""
    stripped = (raw or "").strip()
    if not stripped:
        raise ValueError("导入内容为空。")

    # 1. Copy as cURL (bash / zsh / PowerShell / cmd)
    if re.match(r"^(?:curl(?:\.exe)?|Invoke-WebRequest)\b", stripped, re.IGNORECASE):
        jwt_token, cookies = _parse_curl_command(stripped)
        if not jwt_token and not cookies:
            raise ValueError("未能从 cURL 命令中识别出 jwt-token 或 Cookie。")
        return {
            "detected_format": "curl",
            "jwt_token": jwt_token,
            "refresh_token": "",
            "cookies": cookies,
        }

    # 2 & 3. JSON formats (auth.json / Cookie-Editor list / {"cookies": [...]} / dict)
    if stripped[0] in "[{":
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON 解析失败: {exc}") from exc

        if isinstance(data, list):
            cookies = [
                {
                    "name": str(item.get("name") or "").strip(),
                    "value": str(item.get("value") or ""),
                    "domain": str(item.get("domain") or "ft.nuaa.edu.cn"),
                    "path": str(item.get("path") or "/"),
                    "httpOnly": bool(item.get("httpOnly", False)),
                    "expirationDate": item.get("expirationDate"),
                }
                for item in data
                if isinstance(item, dict) and str(item.get("name") or "").strip()
            ]
            if not cookies:
                raise ValueError("JSON 数组中未找到有效 Cookie。")
            return {
                "detected_format": "cookie_json",
                "jwt_token": "",
                "refresh_token": "",
                "cookies": cookies,
            }

        if isinstance(data, dict):
            msg = str(data.get("message") or "")
            if data.get("status") == 401 or "未登录" in msg or "已过期" in msg:
                raise ValueError(
                    "该 JSON 显示未登录或登录已过期（401），请先在浏览器完成南航统一身份认证后再刷新 /oauth2/token 页面。"
                )

            jwt_token = str(data.get("jwt_token") or data.get("jwtToken") or "").strip()
            refresh_token = str(data.get("refresh_token") or data.get("refreshToken") or "").strip()
            if jwt_token:
                return {
                    "detected_format": "auth_json",
                    "jwt_token": jwt_token,
                    "refresh_token": refresh_token,
                    "cookies": [],
                }

            for container_key in ("result", "data"):
                nested = data.get(container_key)
                if isinstance(nested, dict):
                    n_jwt = str(nested.get("jwt_token") or nested.get("jwtToken") or "").strip()
                    n_ref = str(nested.get("refresh_token") or nested.get("refreshToken") or "").strip()
                    if n_jwt:
                        return {
                            "detected_format": "oauth2_token_json",
                            "jwt_token": n_jwt,
                            "refresh_token": n_ref,
                            "cookies": [],
                        }

            if isinstance(data.get("cookies"), list):
                cookies = [
                    {
                        "name": str(item.get("name") or "").strip(),
                        "value": str(item.get("value") or ""),
                        "domain": str(item.get("domain") or "ft.nuaa.edu.cn"),
                        "path": str(item.get("path") or "/"),
                        "httpOnly": bool(item.get("httpOnly", False)),
                        "expirationDate": item.get("expirationDate"),
                    }
                    for item in data["cookies"]
                    if isinstance(item, dict) and str(item.get("name") or "").strip()
                ]
                if not cookies:
                    raise ValueError("JSON cookies 字段中未找到有效 Cookie。")
                return {
                    "detected_format": "cookie_json",
                    "jwt_token": "",
                    "refresh_token": "",
                    "cookies": cookies,
                }
            cookies = []
            for k, v in data.items():
                name = str(k).strip()
                if not name or not isinstance(v, (str, int, float)):
                    continue
                cpath = "/jy-application-resourcemanage/" if name == REQUIRED_SESSION_COOKIE else "/"
                cookies.append({"name": name, "value": str(v), "domain": "ft.nuaa.edu.cn", "path": cpath})
            if not cookies:
                raise ValueError("JSON 对象中未找到 jwt_token 或有效 Cookie。")
            return {
                "detected_format": "cookie_dict_json",
                "jwt_token": "",
                "refresh_token": "",
                "cookies": cookies,
            }

    # 4. Netscape cookies.txt
    if "\t" in stripped:
        netscape = _parse_cookies_from_text(raw)
        if netscape:
            return {
                "detected_format": "netscape_cookies",
                "jwt_token": "",
                "refresh_token": "",
                "cookies": netscape,
            }

    # 5. Raw JWT token
    if _looks_like_jwt(stripped):
        return {
            "detected_format": "jwt",
            "jwt_token": stripped,
            "refresh_token": "",
            "cookies": [],
        }

    # 6. Raw Cookie header line
    hdr = stripped
    if hdr.lower().startswith("cookie:"):
        hdr = hdr.split(":", 1)[1].strip()
    if "=" in hdr and "\n" not in hdr:
        cookies = parse_cookie_header_string(hdr, default_domain="ft.nuaa.edu.cn")
        for c in cookies:
            if c["name"] == REQUIRED_SESSION_COOKIE:
                c["path"] = "/jy-application-resourcemanage/"
        if cookies:
            return {
                "detected_format": "cookie_header",
                "jwt_token": "",
                "refresh_token": "",
                "cookies": cookies,
            }

    raise ValueError(
        "无法识别凭据格式。支持：Copy as cURL、auth.json、Cookie-Editor JSON、Netscape cookies.txt、裸 JWT 或 Cookie Header。"
    )


def load_cookies(path: Path) -> list[dict[str, Any]]:
    """Load cookies from Cookie-Editor JSON list, dict JSON, or Netscape cookies.txt."""
    text = path.read_text(encoding="utf-8-sig")
    stripped = text.strip()
    if not stripped:
        return []

    if stripped[0] in "[{":
        data = json.loads(stripped)
        if isinstance(data, list):
            result: list[dict[str, Any]] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                result.append(
                    {
                        "name": name,
                        "value": str(item.get("value") or ""),
                        "domain": str(item.get("domain") or ""),
                        "path": str(item.get("path") or "/"),
                        "httpOnly": bool(item.get("httpOnly", False)),
                        "expirationDate": item.get("expirationDate"),
                    }
                )
            return result
        if isinstance(data, dict):
            # Support nested {"cookies": [...]} just in case
            if isinstance(data.get("cookies"), list):
                return [
                    {
                        "name": str(item.get("name") or "").strip(),
                        "value": str(item.get("value") or ""),
                        "domain": str(item.get("domain") or ""),
                        "path": str(item.get("path") or "/"),
                        "httpOnly": bool(item.get("httpOnly", False)),
                        "expirationDate": item.get("expirationDate"),
                    }
                    for item in data["cookies"]
                    if isinstance(item, dict) and str(item.get("name") or "").strip()
                ]
            return [
                {"name": str(k).strip(), "value": str(v), "domain": "", "path": "/"}
                for k, v in data.items()
                if str(k).strip()
            ]
        raise ValueError(f"Unsupported cookie JSON structure in {path}")

    return _parse_cookies_from_text(text)


def _domain_matches(cookie_domain: str, host: str) -> bool:
    cd = cookie_domain.strip().lower()
    h = host.strip().lower()
    if not cd:
        return True
    if cd.startswith("."):
        return h == cd[1:] or h.endswith(cd)
    return h == cd


def _path_matches(cookie_path: str, req_path: str) -> bool:
    cp = cookie_path or "/"
    rp = req_path or "/"
    if not rp.startswith(cp):
        return False
    if cp.endswith("/") or len(rp) == len(cp):
        return True
    return rp[len(cp) : len(cp) + 1] == "/"


def build_cookie_header(cookies: list[dict[str, Any]], host: str, path: str, now: float | None = None) -> str:
    """Filter cookies by domain, path prefix, and expiry, returning a Cookie header string."""
    current = time.time() if now is None else now
    pairs: list[str] = []
    for c in cookies:
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        if not _domain_matches(str(c.get("domain") or ""), host):
            continue
        if not _path_matches(str(c.get("path") or "/"), path):
            continue
        exp = c.get("expirationDate")
        if isinstance(exp, (int, float)) and exp > 0 and exp < current:
            continue
        pairs.append(f"{name}={c.get('value', '')}")
    return "; ".join(pairs)


def _file_mtime_ns(path: Path | None) -> int | None:
    if path is None or not path.is_file():
        return None
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _load_auth_file_token(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data, dict):
        return str(data.get("jwt_token") or data.get("jwtToken") or "").strip()
    return ""


class TokenManager:
    """Manages hot-reloaded local credentials and exchanges cookies for JWT tokens."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._cached_token: str | None = None
        self._cached_expires_at: float = 0.0
        self._cached_source: str = ""
        self._auth_mtime_ns: int | None = None
        self._cookie_mtime_ns: int | None = None
        self._force_cookie_refresh: bool = False

    def _refresh_file_discovery(self) -> tuple[Path | None, Path | None]:
        auth_file = self.settings.auth_file
        if auth_file is None:
            candidate = self.settings.project_root / "auth.json"
            if candidate.is_file():
                auth_file = candidate.resolve()
        cookie_file = self.settings.cookie_file
        if cookie_file is None:
            for name in ("cookie.json", "cookies.json", "cookies.txt"):
                candidate = self.settings.project_root / name
                if candidate.is_file():
                    cookie_file = candidate.resolve()
                    break
        return auth_file, cookie_file

    def invalidate(self) -> None:
        """Clear cached JWT so the next call reloads/exchanges credentials."""
        self._cached_token = None
        self._cached_expires_at = 0.0
        self._force_cookie_refresh = True

    def _check_mtime_reload(self, auth_file: Path | None, cookie_file: Path | None) -> None:
        cur_auth_mtime = _file_mtime_ns(auth_file)
        cur_cookie_mtime = _file_mtime_ns(cookie_file)
        if cur_auth_mtime != self._auth_mtime_ns or cur_cookie_mtime != self._cookie_mtime_ns:
            self._cached_token = None
            self._cached_expires_at = 0.0
            self._cached_source = ""
            self._force_cookie_refresh = False
            self._auth_mtime_ns = cur_auth_mtime
            self._cookie_mtime_ns = cur_cookie_mtime

    def _exchange_cookie_for_jwt(
        self,
        http_client: httpx.Client,
        cookies: list[dict[str, Any]],
        source_label: str,
    ) -> tuple[str, float]:
        token_url = f"{self.settings.base_url}/oauth2/token"
        parsed = urlparse(token_url)
        cookie_hdr = build_cookie_header(cookies, parsed.hostname or "", parsed.path or "/")
        if not cookie_hdr:
            raise AuthenticationError(
                f"No matching cookies for {parsed.hostname}{parsed.path} in {source_label}. "
                f"Ensure `{REQUIRED_SESSION_COOKIE}` (Path=/jy-application-resourcemanage/) is exported."
            )

        resp = http_client.get(
            token_url,
            headers={
                "User-Agent": self.settings.user_agent,
                "Cookie": cookie_hdr,
                "Accept": "application/json",
            },
            timeout=self.settings.api_timeout,
        )
        if resp.status_code == 412:
            raise AuthenticationError(
                "Received HTTP 412 anti-bot challenge on /oauth2/token. "
                "Refresh credentials manually in a browser."
            )
        if resp.status_code != 200:
            raise AuthenticationError(f"/oauth2/token returned HTTP {resp.status_code}.")

        try:
            payload = resp.json()
        except Exception as exc:
            raise AuthenticationError("/oauth2/token returned non-JSON response.") from exc

        if not isinstance(payload, dict):
            raise AuthenticationError("/oauth2/token returned unexpected JSON payload.")

        status_code = payload.get("status")
        msg = str(payload.get("message") or "")
        if status_code == 401 or "未登录" in msg or "已过期" in msg:
            raise AuthenticationError(
                f"Cookie session expired or invalid ({msg or '401'}). "
                "Please log in to ft.nuaa.edu.cn in your browser, open "
                "http://ft.nuaa.edu.cn/jy-application-resourcemanage/authority/me, "
                "and re-export cookie.json."
            )

        result = payload.get("result")
        jwt_token = ""
        expires_in = 86400.0
        if isinstance(result, dict):
            jwt_token = str(result.get("jwt_token") or "").strip()
            if isinstance(result.get("expires_in"), (int, float)) and result["expires_in"] > 0:
                expires_in = float(result["expires_in"])
        elif payload.get("jwt_token"):
            jwt_token = str(payload.get("jwt_token") or "").strip()
        elif isinstance(payload.get("data"), dict) and payload["data"].get("jwt_token"):
            jwt_token = str(payload["data"]["jwt_token"] or "").strip()

        if not jwt_token:
            raise AuthenticationError("Could not extract jwt_token from /oauth2/token response.")

        now = time.time()
        fallback_exp = now + expires_in
        jwt_exp = decode_jwt_exp(jwt_token)
        expires_at = min(jwt_exp, fallback_exp) if jwt_exp is not None else fallback_exp
        return jwt_token, expires_at

    def get_token(self, http_client: httpx.Client) -> str:
        """Return a valid JWT token from memory cache, env/auth.json, or cookie exchange."""
        auth_file, cookie_file = self._refresh_file_discovery()
        self._check_mtime_reload(auth_file, cookie_file)

        now = time.time()
        if (
            self._cached_token
            and not self._force_cookie_refresh
            and (self._cached_expires_at - _EXPIRY_BUFFER_SECONDS > now)
        ):
            return self._cached_token

        # 1. Explicit env JWT token (unless invalidated once)
        if self.settings.jwt_token_env and not self._force_cookie_refresh:
            tok = self.settings.jwt_token_env
            if _is_token_fresh(tok, now):
                self._cached_token = tok
                self._cached_expires_at = decode_jwt_exp(tok) or (now + 3600.0)
                self._cached_source = "env:FTNUAA_JWT_TOKEN"
                return tok

        # 2. auth.json file (unless invalidated once)
        if auth_file and auth_file.is_file() and not self._force_cookie_refresh:
            try:
                tok = _load_auth_file_token(auth_file)
            except Exception as exc:
                raise AuthenticationError(f"Failed to parse {auth_file}: {exc}") from exc
            if _is_token_fresh(tok, now):
                self._cached_token = tok
                self._cached_expires_at = decode_jwt_exp(tok) or (now + 3600.0)
                self._cached_source = f"file:{auth_file}"
                return tok

        # 3. Cookie env string or cookie file
        self._force_cookie_refresh = False
        parsed_base = urlparse(self.settings.base_url)
        default_host = parsed_base.hostname or "ft.nuaa.edu.cn"

        if self.settings.cookie_env:
            cookies = parse_cookie_header_string(self.settings.cookie_env, default_domain=default_host)
            tok, expires_at = self._exchange_cookie_for_jwt(http_client, cookies, "env:FTNUAA_COOKIE")
            self._cached_token = tok
            self._cached_expires_at = expires_at
            self._cached_source = "env:FTNUAA_COOKIE"
            return tok

        if cookie_file and cookie_file.is_file():
            try:
                cookies = load_cookies(cookie_file)
            except Exception as exc:
                raise AuthenticationError(f"Failed to parse {cookie_file}: {exc}") from exc
            tok, expires_at = self._exchange_cookie_for_jwt(http_client, cookies, f"file:{cookie_file}")
            self._cached_token = tok
            self._cached_expires_at = expires_at
            self._cached_source = f"file:{cookie_file}"
            return tok

        raise AuthenticationError(
            "No credentials found. Provide cookie.json (exported from "
            "http://ft.nuaa.edu.cn/jy-application-resourcemanage/authority/me), "
            "auth.json, FTNUAA_COOKIE, or FTNUAA_JWT_TOKEN."
        )

    def inspect_local_status(self) -> dict[str, Any]:
        """Inspect local credential files WITHOUT ever returning cookie or token values."""
        auth_file, cookie_file = self._refresh_file_discovery()
        now = time.time()

        cookie_info: dict[str, Any] = {
            "file": str(cookie_file) if cookie_file else None,
            "exists": bool(cookie_file and cookie_file.is_file()),
            "count": 0,
            "names": [],
            "paths": [],
            "has_session_cookie": False,
        }
        if cookie_file and cookie_file.is_file():
            try:
                cookies = load_cookies(cookie_file)
                cookie_info["count"] = len(cookies)
                cookie_info["names"] = [str(c.get("name")) for c in cookies]
                cookie_info["paths"] = sorted({str(c.get("path") or "/") for c in cookies})
                cookie_info["has_session_cookie"] = any(
                    str(c.get("name")) == REQUIRED_SESSION_COOKIE for c in cookies
                )
            except Exception as exc:
                cookie_info["error"] = f"parse_error: {type(exc).__name__}"

        auth_info: dict[str, Any] = {
            "file": str(auth_file) if auth_file else None,
            "exists": bool(auth_file and auth_file.is_file()),
            "has_jwt_token": False,
            "expires_at": None,
            "is_fresh": False,
        }
        if auth_file and auth_file.is_file():
            try:
                tok = _load_auth_file_token(auth_file)
                exp = decode_jwt_exp(tok) if tok else None
                auth_info["has_jwt_token"] = bool(tok)
                auth_info["expires_at"] = _format_ts(exp)
                auth_info["is_fresh"] = _is_token_fresh(tok, now)
            except Exception as exc:
                auth_info["error"] = f"parse_error: {type(exc).__name__}"

        env_jwt_fresh = _is_token_fresh(self.settings.jwt_token_env, now) if self.settings.jwt_token_env else False
        return {
            "base_url": self.settings.base_url,
            "download_dir": str(self.settings.download_dir),
            "cookie_file": cookie_info,
            "auth_file": auth_info,
            "env_has_jwt_token": bool(self.settings.jwt_token_env),
            "env_jwt_fresh": env_jwt_fresh,
            "env_has_cookie": bool(self.settings.cookie_env),
            "cached_source": self._cached_source or None,
            "cached_token_expires_at": _format_ts(self._cached_expires_at) if self._cached_token else None,
            "credentials_ready": bool(
                cookie_info["has_session_cookie"]
                or auth_info["is_fresh"]
                or env_jwt_fresh
                or self.settings.cookie_env
            ),
        }
