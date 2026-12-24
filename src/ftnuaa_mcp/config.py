"""Configuration, URL allowlist, and safe path helpers for ftnuaa_mcp."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from .errors import DOMAIN_NOT_ALLOWED, INVALID_INPUT, FtnuaaError

DEFAULT_BASE_URL = "http://ft.nuaa.edu.cn/jy-application-resourcemanage"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_COOKIE_CANDIDATES = ("cookie.json", "cookies.json", "cookies.txt")
_AUTH_CANDIDATES = ("auth.json",)
_UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t\x00-\x1f\x7f]+')
_MULTISPACE_RE = re.compile(r"\s+")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _find_project_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    cwd = Path.cwd().resolve()
    for name in (*_AUTH_CANDIDATES, *_COOKIE_CANDIDATES):
        if (cwd / name).is_file():
            return cwd
    return (Path.home() / ".ftnuaa").resolve()


def _load_dotenv_if_present(root: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    env_path = root / ".env"
    if not env_path.is_file():
        return values
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key:
                values[key] = val
    except OSError:
        return {}
    return values


def _discover_file(candidates: tuple[str, ...], roots: list[Path]) -> Path | None:
    seen: set[Path] = set()
    for root in roots:
        resolved_root = root.resolve()
        if resolved_root in seen:
            continue
        seen.add(resolved_root)
        for name in candidates:
            candidate = resolved_root / name
            if candidate.is_file():
                return candidate
    return None


@dataclass(frozen=True)
class Settings:
    base_url: str
    project_root: Path
    cookie_file: Path | None
    auth_file: Path | None
    jwt_token_env: str
    cookie_env: str
    download_dir: Path
    api_timeout: float = 30.0
    download_timeout: float = 300.0
    max_file_mb: int = 4096
    request_delay_ms: int = 150
    cache_ttl_seconds: float = 300.0
    extra_domains: tuple[str, ...] = ()
    user_agent: str = DEFAULT_USER_AGENT

    @property
    def max_bytes(self) -> int:
        return max(1, int(self.max_file_mb)) * 1024 * 1024

    @property
    def allowed_domains(self) -> tuple[str, ...]:
        parsed = urlparse(self.base_url)
        base_host = (parsed.hostname or "ft.nuaa.edu.cn").strip().lower()
        ordered: list[str] = []
        for item in (base_host, "nuaa.edu.cn", *self.extra_domains):
            dom = item.strip().lower().lstrip(".")
            if dom and dom not in ordered:
                ordered.append(dom)
        return tuple(ordered)


def load_settings(project_root: Path | None = None) -> Settings:
    root = (project_root or _find_project_root()).resolve()
    dotenv = _load_dotenv_if_present(root)

    def getenv(name: str, default: str = "") -> str:
        if name in os.environ:
            return os.environ[name]
        return dotenv.get(name, default)

    base_url = (getenv("FTNUAA_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/")

    search_roots = [root]
    cwd = Path.cwd().resolve()
    if project_root is None and cwd != root:
        search_roots.append(cwd)

    cookie_file_raw = getenv("FTNUAA_COOKIE_FILE", "").strip()
    if cookie_file_raw:
        cookie_file: Path | None = Path(cookie_file_raw).expanduser().resolve()
    else:
        cookie_file = _discover_file(_COOKIE_CANDIDATES, search_roots)

    auth_file_raw = getenv("FTNUAA_AUTH_FILE", "").strip()
    if auth_file_raw:
        auth_file: Path | None = Path(auth_file_raw).expanduser().resolve()
    else:
        auth_file = _discover_file(_AUTH_CANDIDATES, search_roots)

    download_dir_raw = getenv("FTNUAA_DOWNLOAD_DIR", "").strip()
    if download_dir_raw:
        download_dir = Path(download_dir_raw).expanduser().resolve()
    else:
        download_dir = (root / "downloads").resolve()

    def parse_float(name: str, default: float, *, allow_zero: bool = False) -> float:
        raw = getenv(name, "").strip()
        if not raw:
            return default
        try:
            value = float(raw)
            if allow_zero:
                return value if value >= 0 else default
            return value if value > 0 else default
        except ValueError:
            return default

    def parse_int(name: str, default: int, *, min_value: int = 0) -> int:
        raw = getenv(name, "").strip()
        if not raw:
            return default
        try:
            value = int(raw)
            return value if value >= min_value else default
        except ValueError:
            return default

    raw_extra = getenv("FTNUAA_EXTRA_DOMAINS", "")
    extra_domains = tuple(
        d.strip().lower().lstrip(".")
        for d in raw_extra.split(",")
        if d.strip()
    )

    return Settings(
        base_url=base_url,
        project_root=root,
        cookie_file=cookie_file,
        auth_file=auth_file,
        jwt_token_env=getenv("FTNUAA_JWT_TOKEN", "").strip(),
        cookie_env=getenv("FTNUAA_COOKIE", "").strip(),
        download_dir=download_dir,
        api_timeout=parse_float("FTNUAA_API_TIMEOUT", 30.0),
        download_timeout=parse_float("FTNUAA_DOWNLOAD_TIMEOUT", 300.0),
        max_file_mb=parse_int("FTNUAA_MAX_FILE_MB", 4096, min_value=1),
        request_delay_ms=parse_int("FTNUAA_REQUEST_DELAY_MS", 150, min_value=0),
        cache_ttl_seconds=parse_float("FTNUAA_CACHE_TTL", 300.0, allow_zero=True),
        extra_domains=extra_domains,
        user_agent=DEFAULT_USER_AGENT,
    )


def _is_domain_allowed(host: str, allowed_domains: tuple[str, ...]) -> bool:
    h = host.strip().lower().rstrip(".")
    if not h:
        return False
    for dom in allowed_domains:
        d = dom.strip().lower().lstrip(".")
        if h == d or h.endswith(f".{d}"):
            return True
    return False


def validate_url(url: str, settings: Settings, *, allow_http_media: bool = True) -> str:
    """Validate URL scheme and host against settings allowlist.

    Note: The main Feitian portal serves over http:// while VOD media uses https://,
    so scheme checking permits http on the configured base_url host and allowlisted
    media hosts (when allow_http_media=True).
    """
    raw = (url or "").strip()
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        raise FtnuaaError(
            f"不允许的 URL 协议或空主机: {scheme or 'unknown'}",
            code=DOMAIN_NOT_ALLOWED,
            hint="仅允许访问 http/https 协议及白名单域名内的课程与媒体资源。",
        )

    base_parsed = urlparse(settings.base_url)
    base_host = (base_parsed.hostname or "").lower()
    base_scheme = (base_parsed.scheme or "http").lower()

    if not _is_domain_allowed(host, settings.allowed_domains):
        raise FtnuaaError(
            f"目标域名不在允许白名单内: {host}",
            code=DOMAIN_NOT_ALLOWED,
            hint="如需访问额外合法媒体域名，请配置 FTNUAA_EXTRA_DOMAINS。",
            details={"host": host},
        )

    if scheme == "http" and host != base_host and not allow_http_media:
        raise FtnuaaError(
            f"非主站域名拒绝使用明文 HTTP: {host}",
            code=DOMAIN_NOT_ALLOWED,
            details={"host": host, "scheme": scheme},
        )
    if host == base_host and base_scheme == "https" and scheme == "http":
        raise FtnuaaError(
            f"主站已配置为 HTTPS，拒绝降级到 HTTP: {host}",
            code=DOMAIN_NOT_ALLOWED,
            details={"host": host, "scheme": scheme},
        )
    return raw


def sanitize_name(name: str, fallback: str = "unnamed", max_length: int = 120) -> str:
    """Convert arbitrary text into a cross-platform safe single path component."""
    cleaned = _UNSAFE_NAME_RE.sub("_", str(name or ""))
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip(" ._")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = fallback
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip(" ._") or fallback
        if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
            cleaned = f"_{cleaned}"
    return cleaned


def resolve_target_dir(
    base_dir: Path,
    subdir: str = "",
    output_dir: str = "",
    *,
    allow_external_output_dir: bool = False,
) -> Path:
    """Resolve and validate the target directory, blocking path traversal and sandbox escape."""
    sandbox_root = Path(base_dir).expanduser().resolve()
    if output_dir:
        candidate_root = Path(output_dir).expanduser().resolve()
        if not allow_external_output_dir:
            try:
                candidate_root.relative_to(sandbox_root)
            except ValueError as exc:
                raise FtnuaaError(
                    f"output_dir 越出下载根目录限制: {output_dir!r}",
                    code=INVALID_INPUT,
                    hint="请使用下载根目录内的相对 subdir，或在 CLI 中指定 --output-dir。",
                ) from exc
        root = candidate_root
    else:
        root = sandbox_root

    if not subdir:
        return root

    raw = subdir.strip()
    if raw.startswith(("/", "\\")) or Path(raw).is_absolute():
        raise FtnuaaError(
            f"subdir 必须是相对路径: {subdir!r}",
            code=INVALID_INPUT,
        )

    normalized_parts = raw.replace("\\", "/").split("/")
    for part in normalized_parts:
        if part == "..":
            raise FtnuaaError(
                f"subdir 不允许包含路径穿越 '..': {subdir!r}",
                code=INVALID_INPUT,
            )

    safe_parts = [sanitize_name(part, fallback="item") for part in normalized_parts if part and part != "."]
    target = (root.joinpath(*safe_parts)).resolve() if safe_parts else root
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise FtnuaaError(
            f"subdir 越出目标根目录: {subdir!r}",
            code=INVALID_INPUT,
        ) from exc
    return target
