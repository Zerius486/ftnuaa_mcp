"""Human-operated visible system-browser and terminal URL login helpers.

No headless mode, no stealth/webdriver evasion, no password handling, and no anti-bot bypass.
The user scans QR code or signs in directly in their own visible browser window.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import webbrowser
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from websockets.sync.client import connect as ws_connect

from .auth import (
    REQUIRED_SESSION_COOKIE,
    decode_jwt_exp,
    parse_import_text,
    save_auth_file,
    save_cookie_file,
)
from .config import Settings

LOGIN_URL = "http://ft.nuaa.edu.cn"
TOKEN_PAGE_URL = "http://ft.nuaa.edu.cn/jy-application-resourcemanage/oauth2/token"
TERMINAL_LOGIN_URL = (
    "http://ft.nuaa.edu.cn/jy-application-resourcemanage/oauth2/authorize"
    "?json=0&returnUri=http%3A%2F%2Fft.nuaa.edu.cn%2Fjy-application-resourcemanage%2Foauth2%2Ftoken"
)
_TARGET_HOST = "ft.nuaa.edu.cn"
_APP_PATH_PREFIX = "/jy-application-resourcemanage-ui"

_STORAGE_READ_JS = """
(() => {
  const findKey = (store, needle) => {
    try {
      for (let i = 0; i < store.length; i++) {
        const k = store.key(i);
        if (k && k.includes(needle)) {
          const v = store.getItem(k);
          if (v) return v;
        }
      }
    } catch (_) {}
    return "";
  };
  return {
    jwt_token: findKey(sessionStorage, "JWT_TOKEN") || findKey(localStorage, "JWT_TOKEN"),
    refresh_token: findKey(localStorage, "REFRESH_TOKEN") || findKey(sessionStorage, "REFRESH_TOKEN"),
  };
})()
""".strip()


class LoginError(RuntimeError):
    """Raised when login cannot start, receives invalid input, or fails."""


def _derive_login_urls(settings: Settings) -> tuple[str, str, str, str, str]:
    """Derive (origin_url, token_url, authorize_url, target_host, app_path_prefix) from settings.base_url."""
    base = settings.base_url.rstrip("/")
    parsed = urlparse(base)
    scheme = parsed.scheme or "http"
    host = (parsed.hostname or _TARGET_HOST).lower()
    netloc = parsed.netloc or host
    origin = f"{scheme}://{netloc}"
    token_url = f"{base}/oauth2/token"
    authorize_url = f"{base}/oauth2/authorize?json=0&returnUri={quote(token_url, safe='')}"
    app_prefix = f"{parsed.path.rstrip('/')}-ui" if parsed.path else _APP_PATH_PREFIX
    return origin, token_url, authorize_url, host, app_prefix


def check_gui_available() -> None:
    """Fail fast with clear guidance on headless Linux hosts."""
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        raise LoginError(
            "当前 Linux 环境未检测到图形界面（DISPLAY / WAYLAND_DISPLAY 为空），无法使用 --auto 弹出浏览器窗口。\n"
            "替代方案：\n"
            "  1. 直接运行 `uv run ftnuaa-cli login`（不加 --auto），使用终端链接登录模式（无桌面 SSH 通用）；\n"
            "  2. 在有桌面的电脑上运行 `uv run ftnuaa-cli login --auto --sync-to <ssh-host>` 自动同步到本机；\n"
            "  3. 或在浏览器导出凭据后运行 `uv run ftnuaa-cli auth import <文件或 ->`。"
        )


def find_chromium_browser(explicit_path: str = "") -> str:
    """Locate an installed Chromium-based browser (Edge / Chrome / Chromium / Brave)."""
    if explicit_path:
        p = Path(explicit_path).expanduser()
        if p.is_file():
            return str(p.resolve())
        found = shutil.which(explicit_path)
        if found:
            return found
        raise LoginError(f"指定的浏览器路径不存在: {explicit_path}")

    candidates: list[str] = []
    if sys.platform == "win32":
        for name in ("msedge.exe", "chrome.exe", "brave.exe"):
            found = shutil.which(name)
            if found:
                return found
        roots = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        rel_paths = [
            r"Microsoft\Edge\Application\msedge.exe",
            r"Google\Chrome\Application\chrome.exe",
            r"Chromium\Application\chrome.exe",
            r"BraveSoftware\Brave-Browser\Application\brave.exe",
        ]
        for root in roots:
            if not root:
                continue
            for rel in rel_paths:
                candidates.append(str(Path(root) / rel))
    elif sys.platform == "darwin":
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            ]
        )
    else:
        for name in (
            "google-chrome",
            "google-chrome-stable",
            "microsoft-edge",
            "microsoft-edge-stable",
            "chromium",
            "chromium-browser",
            "brave-browser",
        ):
            found = shutil.which(name)
            if found:
                return found

    for cand in candidates:
        if Path(cand).is_file():
            return cand

    raise LoginError(
        "未自动检测到 Edge / Chrome / Chromium / Brave 浏览器。\n"
        "请先安装上述任意浏览器，或使用 `--browser <可执行文件路径>` 手动指定。"
    )


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cdp_call(ws: Any, msg_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"id": msg_id, "method": method}
    if params:
        payload["params"] = params
    ws.send(json.dumps(payload))
    while True:
        raw = ws.recv(timeout=10)
        msg = json.loads(raw)
        if msg.get("id") == msg_id:
            if "error" in msg:
                err = msg["error"]
                raise LoginError(f"CDP {method} 失败: {err.get('message') or err}")
            return msg.get("result") or {}


def _is_target_or_parent_domain(domain: str, target_host: str) -> bool:
    d = domain.strip().lower().lstrip(".")
    h = target_host.strip().lower().lstrip(".")
    if not d:
        return False
    if d == h or h.endswith(f".{d}") or d.endswith(f".{h}"):
        return True
    parts = h.split(".")
    if len(parts) >= 3:
        parent = ".".join(parts[1:])
        if d == parent or d.endswith(f".{parent}"):
            return True
    return False


def _convert_cdp_cookie(raw: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": str(raw.get("name") or "").strip(),
        "value": str(raw.get("value") or ""),
        "domain": str(raw.get("domain") or ""),
        "path": str(raw.get("path") or "/"),
        "httpOnly": bool(raw.get("httpOnly", False)),
    }
    exp = raw.get("expires")
    if isinstance(exp, (int, float)) and exp > 0:
        item["expirationDate"] = float(exp)
    return item


def _extract_from_page(page_ws_url: str, target_host: str = _TARGET_HOST) -> tuple[str, str, list[dict[str, Any]]]:
    with ws_connect(
        page_ws_url,
        proxy=None,
        open_timeout=5,
        close_timeout=3,
        max_size=16 * 1024 * 1024,
    ) as ws:
        eval_res = _cdp_call(
            ws,
            1,
            "Runtime.evaluate",
            {"expression": _STORAGE_READ_JS, "returnByValue": True},
        )
        storage_val = ((eval_res.get("result") or {}).get("value")) or {}
        jwt_token = str(storage_val.get("jwt_token") or "").strip() if isinstance(storage_val, dict) else ""
        refresh_token = str(storage_val.get("refresh_token") or "").strip() if isinstance(storage_val, dict) else ""

        cookies_res = _cdp_call(ws, 2, "Network.getAllCookies")
        raw_cookies = cookies_res.get("cookies") or []
        cookies = [
            _convert_cdp_cookie(c)
            for c in raw_cookies
            if isinstance(c, dict)
            and _is_target_or_parent_domain(str(c.get("domain") or ""), target_host)
            and str(c.get("name") or "").strip()
        ]
        return jwt_token, refresh_token, cookies


def _is_logged_in_app_url(url: str, target_host: str = _TARGET_HOST, app_prefix: str = _APP_PATH_PREFIX) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host != target_host.lower():
        return False
    if not parsed.path.startswith(app_prefix):
        return False
    frag = (parsed.fragment or "").lower()
    if frag.startswith("/login") or frag.startswith("/pwdlogin"):
        return False
    return True


def _close_browser_cdp(browser_ws_url: str) -> None:
    if not browser_ws_url:
        return
    try:
        with ws_connect(browser_ws_url, proxy=None, open_timeout=3, close_timeout=2) as ws:
            _cdp_call(ws, 1, "Browser.close")
    except Exception:
        pass


def _format_exp(exp: float | None) -> str | None:
    if exp is None:
        return None
    return datetime.fromtimestamp(exp, tz=UTC).astimezone().isoformat()


def browser_login(
    settings: Settings,
    *,
    browser_path: str = "",
    profile_dir: Path | None = None,
    timeout_sec: float = 300.0,
    keep_open: bool = False,
    out: Any = None,
) -> dict[str, Any]:
    """Open the user's visible Edge/Chrome window for manual login and save local credentials."""
    check_gui_available()
    exe = find_chromium_browser(browser_path)
    origin_url, _token_url, _auth_url, target_host, app_prefix = _derive_login_urls(settings)

    prof = (profile_dir or (settings.project_root / ".ftnuaa" / "browser_profile")).expanduser().resolve()
    prof.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(prof, 0o700)

    port = _pick_free_port()
    cmd = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={prof}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        origin_url,
    ]

    if out is not None:
        print(f"正在启动浏览器: {exe}", file=out, flush=True)
        print("请在弹出的浏览器窗口中完成南航统一身份认证（支持扫码或密码登录，建议勾选「7天免登录」）。", file=out, flush=True)
        print("登录进入飞天云课堂首页后会自动保存凭据并关闭窗口...", file=out, flush=True)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    cdp_base = f"http://127.0.0.1:{port}"
    browser_ws_url = ""
    jwt_token = ""
    refresh_token = ""
    cookies: list[dict[str, Any]] = []
    deadline = time.monotonic() + max(10.0, timeout_sec)
    first_partial_seen_at: float | None = None

    try:
        with httpx.Client(trust_env=False, timeout=5.0) as local_http:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise LoginError("浏览器窗口已提前关闭，登录未完成。")
                try:
                    ver = local_http.get(f"{cdp_base}/json/version")
                    if ver.status_code == 200:
                        browser_ws_url = str((ver.json() or {}).get("webSocketDebuggerUrl") or "")
                        break
                except Exception:
                    pass
                time.sleep(0.3)

            if not browser_ws_url:
                raise LoginError("等待浏览器调试端口就绪超时，请重试或检查是否被安全软件拦截。")

            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise LoginError("浏览器窗口已提前关闭，登录未完成。")
                try:
                    targets_resp = local_http.get(f"{cdp_base}/json/list")
                    targets = targets_resp.json() if targets_resp.status_code == 200 else []
                except Exception:
                    targets = []

                for target in targets or []:
                    if not isinstance(target, dict) or target.get("type") != "page":
                        continue
                    t_url = str(target.get("url") or "")
                    ws_url = str(target.get("webSocketDebuggerUrl") or "")
                    if not ws_url or not _is_logged_in_app_url(t_url, target_host=target_host, app_prefix=app_prefix):
                        continue
                    try:
                        cur_jwt, cur_refresh, cur_cookies = _extract_from_page(ws_url, target_host=target_host)
                    except Exception:
                        continue
                    has_session = any(c.get("name") == REQUIRED_SESSION_COOKIE for c in cur_cookies)
                    if cur_jwt or has_session:
                        jwt_token = cur_jwt or jwt_token
                        refresh_token = cur_refresh or refresh_token
                        cookies = cur_cookies or cookies
                        if cur_jwt and has_session:
                            first_partial_seen_at = time.monotonic() - 10.0
                            break
                        if first_partial_seen_at is None:
                            first_partial_seen_at = time.monotonic()
                if first_partial_seen_at is not None and (time.monotonic() - first_partial_seen_at >= 2.0):
                    break
                time.sleep(1.0)
    finally:
        if not keep_open:
            _close_browser_cdp(browser_ws_url)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()

    has_session_cookie = any(c.get("name") == REQUIRED_SESSION_COOKIE for c in cookies)
    if not jwt_token and not has_session_cookie:
        raise LoginError(f"在 {int(timeout_sec)} 秒内未检测到飞天云课堂登录态，请重试。")

    saved_auth: Path | None = None
    saved_cookie: Path | None = None
    if jwt_token:
        auth_target = settings.auth_file or (settings.project_root / "auth.json")
        saved_auth = save_auth_file(auth_target, jwt_token, refresh_token)
    if cookies:
        cookie_target = settings.cookie_file or (settings.project_root / "cookie.json")
        saved_cookie = save_cookie_file(cookie_target, cookies)

    return {
        "auth_file": str(saved_auth) if saved_auth else None,
        "cookie_file": str(saved_cookie) if saved_cookie else None,
        "has_jwt": bool(jwt_token),
        "has_session_cookie": has_session_cookie,
        "cookie_count": len(cookies),
        "expires_at": _format_exp(decode_jwt_exp(jwt_token)) if jwt_token else None,
    }


def _line_has_continuation(line: str) -> bool:
    s = line.rstrip("\r\n").rstrip()
    return s.endswith("\\") or s.endswith("^") or s.endswith("`")


def _looks_like_netscape_line(line: str) -> bool:
    stripped = line.strip()
    if stripped.startswith("#"):
        return True
    return "\t" in stripped and len(stripped.split("\t")) >= 7


def _looks_multiline(first_line: str) -> bool:
    s = first_line.strip()
    if not s:
        return False
    if s[0] in "{[#":
        return True
    if _looks_like_netscape_line(first_line):
        return True
    if _line_has_continuation(first_line):
        return True
    if re.search(r"\bInvoke-WebRequest\b", s, re.IGNORECASE):
        return True
    return False


def read_pasted_credential(inp: Any = None, out: Any = None) -> dict[str, Any]:
    """Read a pasted credential from stdin without truncating multi-line cURL/IWR/Netscape payloads."""
    stream = sys.stdin if inp is None else inp
    lines: list[str] = []
    first_nonempty = ""
    multiline_mode = False
    netscape_mode = False
    last_error = ""

    while True:
        line = stream.readline()
        if line == "":
            break
        stripped = line.strip()
        if not stripped:
            if lines:
                break
            continue
        if not first_nonempty:
            first_nonempty = stripped
            multiline_mode = _looks_multiline(line)
            netscape_mode = _looks_like_netscape_line(line)
        lines.append(line)

        if _line_has_continuation(line):
            multiline_mode = True
            continue
        if netscape_mode:
            # Always accumulate all lines of Netscape cookies.txt until blank line / EOF.
            continue
        if multiline_mode and (
            first_nonempty.startswith("{")
            or first_nonempty.startswith("[")
            or re.match(r"^curl(?:\.exe)?\b", first_nonempty, re.IGNORECASE)
            or re.search(r"\bInvoke-WebRequest\b", first_nonempty, re.IGNORECASE)
        ):
            # Only return early on complete JSON objects/arrays or curl without continuation.
            if first_nonempty[0] in "{[":
                try:
                    return parse_import_text("".join(lines))
                except ValueError as exc:
                    last_error = str(exc)
                    continue
            # For curl/IWR, wait until blank line / EOF unless single line has no continuation.
            continue

        try:
            return parse_import_text("".join(lines))
        except ValueError as exc:
            last_error = str(exc)
            if not multiline_mode:
                raise LoginError(last_error) from exc

    if not lines:
        raise LoginError("未检测到输入内容。请粘贴 /oauth2/token 页面的 JSON（或 Copy as cURL / cookie.json / jwt-token）。")
    buf = "".join(lines)
    try:
        return parse_import_text(buf)
    except ValueError as exc:
        raise LoginError(str(exc)) from exc


def terminal_url_login(
    settings: Settings,
    *,
    open_browser: bool = False,
    inp: Any = None,
    out: Any = None,
) -> dict[str, Any]:
    """Google-CLI-style terminal URL login flow that works on both headless SSH and desktop hosts."""
    target_out = sys.stderr if out is None else out
    _origin_url, token_url, authorize_url, _host, _prefix = _derive_login_urls(settings)
    print("", file=target_out, flush=True)
    print("请在浏览器中打开以下链接完成南航统一身份认证（建议勾选「7天免登录」）：", file=target_out, flush=True)
    print("", file=target_out, flush=True)
    print(f"  {authorize_url}", file=target_out, flush=True)
    print("", file=target_out, flush=True)
    print("若登录后停留在飞天云课堂首页而未显示 JSON，请再打开：", file=target_out, flush=True)
    print(f"  {token_url}", file=target_out, flush=True)
    print("", file=target_out, flush=True)
    print("看到返回的 JSON 页面后，按 Ctrl+A 全选、Ctrl+C 复制，粘贴到下方并回车", file=target_out, flush=True)
    print("（也兼容 Copy as cURL、Copy as PowerShell、cookie.json、cookies.txt 或裸 jwt-token）：", file=target_out, flush=True)

    if open_browser:
        try:
            opened = webbrowser.open(authorize_url)
            if opened:
                print("（已尝试用默认浏览器打开登录链接）", file=target_out, flush=True)
        except Exception:
            pass

    print("> ", end="", file=target_out, flush=True)
    parsed = read_pasted_credential(inp=inp, out=target_out)

    saved_auth: Path | None = None
    saved_cookie: Path | None = None
    jwt_token = parsed["jwt_token"]
    refresh_token = parsed["refresh_token"]
    cookies = parsed["cookies"]

    if jwt_token:
        auth_target = settings.auth_file or (settings.project_root / "auth.json")
        saved_auth = save_auth_file(auth_target, jwt_token, refresh_token)
    if cookies:
        cookie_target = settings.cookie_file or (settings.project_root / "cookie.json")
        saved_cookie = save_cookie_file(cookie_target, cookies)

    has_session_cookie = any(c.get("name") == REQUIRED_SESSION_COOKIE for c in cookies)
    return {
        "detected_format": parsed["detected_format"],
        "auth_file": str(saved_auth) if saved_auth else None,
        "cookie_file": str(saved_cookie) if saved_cookie else None,
        "has_jwt": bool(jwt_token),
        "has_session_cookie": has_session_cookie,
        "cookie_count": len(cookies),
        "expires_at": _format_exp(decode_jwt_exp(jwt_token)) if jwt_token else None,
    }


def sync_credentials_over_ssh(host_spec: str, files: list[Path]) -> dict[str, Any]:
    """Stream saved credential files to a remote host over SSH stdin with 0600 permissions."""
    spec = (host_spec or "").strip()
    if not spec:
        raise LoginError("--sync-to 不能为空。")
    if ":" in spec:
        host, remote_dir = spec.split(":", 1)
        remote_dir = remote_dir.strip() or "~/projects/ftnuaa_mcp"
    else:
        host, remote_dir = spec, "~/projects/ftnuaa_mcp"
    host = host.strip()
    if not host or host.startswith("-"):
        raise LoginError(f"无效的 --sync-to 主机名: {host_spec!r}")

    synced: list[str] = []
    for local_path in files:
        if not local_path.is_file():
            continue
        raw = local_path.read_bytes()
        remote_name = local_path.name
        if remote_dir.startswith("~/"):
            dir_expr = f'"$HOME"/{shlex.quote(remote_dir[2:])}'
        elif remote_dir == "~":
            dir_expr = '"$HOME"'
        else:
            dir_expr = shlex.quote(remote_dir)
        remote_target_display = posixpath.join(remote_dir, remote_name)
        remote_cmd = (
            f"umask 077 && mkdir -p {dir_expr} && "
            f"tmp={dir_expr}/{shlex.quote(remote_name)}.$$.tmp && "
            f'cat > "$tmp" && chmod 600 "$tmp" && '
            f'mv "$tmp" {dir_expr}/{shlex.quote(remote_name)}'
        )
        try:
            proc = subprocess.run(
                ["ssh", "-o", "ConnectTimeout=15", "--", host, remote_cmd],
                input=raw,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise LoginError(f"通过 SSH 同步 {remote_name} 到 {host} 超时。") from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise LoginError(f"通过 SSH 同步 {remote_name} 到 {host} 失败: {err[:300]}")
        synced.append(f"{host}:{remote_target_display}")
    return {"host": host, "remote_dir": remote_dir, "synced": synced}
