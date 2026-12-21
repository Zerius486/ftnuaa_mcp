"""Configuration and safe path helpers for ftnuaa_mcp."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BASE_URL = "http://ft.nuaa.edu.cn/jy-application-resourcemanage"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_COOKIE_CANDIDATES = ("cookie.json", "cookies.json", "cookies.txt")
_AUTH_CANDIDATES = ("auth.json",)
_UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_MULTISPACE_RE = re.compile(r"\s+")


def _find_project_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return Path.cwd().resolve()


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
    user_agent: str = DEFAULT_USER_AGENT


def load_settings(project_root: Path | None = None) -> Settings:
    root = (project_root or _find_project_root()).resolve()
    dotenv = _load_dotenv_if_present(root)

    def getenv(name: str, default: str = "") -> str:
        if name in os.environ:
            return os.environ[name]
        return dotenv.get(name, default)

    base_url = (getenv("FTNUAA_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/")

    search_roots = [root, Path.cwd().resolve()]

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

    def parse_float(name: str, default: float) -> float:
        raw = getenv(name, "").strip()
        if not raw:
            return default
        try:
            value = float(raw)
            return value if value > 0 else default
        except ValueError:
            return default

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
        user_agent=DEFAULT_USER_AGENT,
    )


def sanitize_name(name: str, fallback: str = "unnamed", max_length: int = 120) -> str:
    """Convert arbitrary text into a safe single path component."""
    cleaned = _UNSAFE_NAME_RE.sub("_", str(name or ""))
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip(" ._")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = fallback
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip(" ._") or fallback
    return cleaned


def resolve_target_dir(base_dir: Path, subdir: str = "", output_dir: str = "") -> Path:
    """Resolve and validate the target directory, blocking path traversal in subdir."""
    root = Path(output_dir).expanduser().resolve() if output_dir else Path(base_dir).expanduser().resolve()
    if not subdir:
        return root

    raw = subdir.strip()
    if raw.startswith(("/", "\\")) or Path(raw).is_absolute():
        raise ValueError(f"subdir must be a relative path: {subdir!r}")

    normalized_parts = raw.replace("\\", "/").split("/")
    for part in normalized_parts:
        if part == "..":
            raise ValueError(f"subdir must not contain path traversal '..': {subdir!r}")

    safe_parts = [sanitize_name(part, fallback="item") for part in normalized_parts if part and part != "."]
    target = (root.joinpath(*safe_parts)).resolve() if safe_parts else root
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"subdir escapes target root directory: {subdir!r}") from exc
    return target
