"""Human-operated visible system-browser login helper using local loopback CDP.

No headless mode, no stealth/webdriver evasion, no password handling, and no anti-bot bypass.
The user scans QR code or signs in directly in their own visible Edge/Chrome/Chromium window,
and once the Feitian Cloud Classroom home page loads, this helper reads the session JWT and
cookies over 127.0.0.1 DevTools Protocol, saves them with 0600 permissions, and closes cleanly.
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from websockets.sync.client import connect as ws_connect

from .auth import REQUIRED_SESSION_COOKIE, decode_jwt_exp, parse_import_text, save_auth_file, save_cookie_file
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
    """Raised when visible system-browser login cannot start or fails."""


def check_gui_available() -> None:
    """Fail fast with clear guidance on headless Linux hosts."""
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        raise LoginError(
            "当前 Linux 环境未检测到图形界面（DISPLAY / WAYLAND_DISPLAY 为空），无法弹出浏览器登录窗口。\n"
            "替代方案：\n"
            "  1. 在有桌面的电脑上运行 `uv run ftnuaa-cli login --sync-to <ssh-host>` 登录后自动同步到本机；\n"
            "  2. 或在浏览器导出 cookie.json / Copy as cURL 后运行 `uv run ftnuaa-cli auth import <文件或 ->`。"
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
        raw = ws.recv()
        msg = json.loads(raw)
        if msg.get("id") == msg_id:
            if "error" in msg:
                err = msg["error"]
                raise LoginError(f"CDP {method} 失败: {err.get('message') or err}")
            return msg.get("result") or {}


def _is_nuaa_domain(domain: str) -> bool:
    d = domain.strip().lower().lstrip(".")
    return d == _TARGET_HOST or d == "nuaa.edu.cn" or d.endswith(".nuaa.edu.cn")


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


def _extract_from_page(page_ws_url: str) -> tuple[str, str, list[dict[str, Any]]]:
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
            if isinstance(c, dict) and _is_nuaa_domain(str(c.get("domain") or "")) and str(c.get("name") or "").strip()
        ]
        return jwt_token, refresh_token, cookies


def _is_logged_in_app_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host != _TARGET_HOST:
        return False
    if not parsed.path.startswith(_APP_PATH_PREFIX):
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
    return datetime.fromtimestamp(exp, tz=timezone.utc).astimezone().isoformat()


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
        LOGIN_URL,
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
            # Wait for DevTools HTTP endpoint to come up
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
                    if not ws_url or not _is_logged_in_app_url(t_url):
                        continue
                    try:
                        cur_jwt, cur_refresh, cur_cookies = _extract_from_page(ws_url)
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


def _looks_multiline(first_line: str) -> bool:
    s = first_line.strip()
    if not s:
        return False
    if s[0] in "{[#":
        return True
    if re.match(r"^(?:curl(?:\.exe)?|Invoke-WebRequest)\b", s, re.IGNORECASE):
        return True
    return False


def read_pasted_credential(inp: Any = None, out: Any = None) -> dict[str, Any]:
    """Read a pasted credential from stdin, returning immediately when a valid single-line payload completes."""
    stream = sys.stdin if inp is None else inp
    lines: list[str] = []
    first_nonempty = ""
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
        lines.append(line)
        buf = "".join(lines)
        try:
            return parse_import_text(buf)
        except ValueError as exc:
            last_error = str(exc)
            if not _looks_multiline(first_nonempty):
                # Give one chance for wrapped lines only if it looks like a multi-line structure.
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
    print("", file=target_out, flush=True)
    print("请在浏览器中打开以下链接完成南航统一身份认证（建议勾选「7天免登录」）：", file=target_out, flush=True)
    print("", file=target_out, flush=True)
    print(f"  {TERMINAL_LOGIN_URL}", file=target_out, flush=True)
    print("", file=target_out, flush=True)
    print("若登录后停留在飞天云课堂首页而未显示 JSON，请再打开：", file=target_out, flush=True)
    print(f"  {TOKEN_PAGE_URL}", file=target_out, flush=True)
    print("", file=target_out, flush=True)
    print("看到返回的 JSON 页面后，按 Ctrl+A 全选、Ctrl+C 复制，粘贴到下方并回车", file=target_out, flush=True)
    print("（也兼容 Copy as cURL、cookie.json、cookies.txt 或裸 jwt-token）：", file=target_out, flush=True)

    if open_browser:
        try:
            opened = webbrowser.open(TERMINAL_LOGIN_URL)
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
    if not host:
        raise LoginError(f"无效的 --sync-to 目标: {host_spec!r}")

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
            f"cat > \"$tmp\" && chmod 600 \"$tmp\" && "
            f"mv \"$tmp\" {dir_expr}/{shlex.quote(remote_name)}"
        )
        proc = subprocess.run(["ssh", host, remote_cmd], input=raw, capture_output=True, check=False)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise LoginError(f"通过 SSH 同步 {remote_name} 到 {host} 失败: {err[:300]}")
        synced.append(f"{host}:{remote_target_display}")
    return {"host": host, "remote_dir": remote_dir, "synced": synced}
