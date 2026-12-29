"""Runtime configuration helpers."""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from aistudio_api.infrastructure.utils.common import atomic_write_text

_LOGGER = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DATA_DIR = _PROJECT_ROOT / "data"
_DEFAULT_CONFIG_PATH = _PROJECT_ROOT / "config.yaml"
_TEMPLATE_CONFIG_PATHS = (
    _PROJECT_ROOT / "defaults" / "config.yaml",
    _DEFAULT_CONFIG_PATH,
)

# 加载 .env 文件（优先当前工作目录，再兜底项目根目录）
load_dotenv(override=False)
load_dotenv(_PROJECT_ROOT / ".env", override=False)

DEFAULT_TEXT_MODEL = os.getenv("AISTUDIO_DEFAULT_TEXT_MODEL", "gemini-3.7-flash")


def _load_env(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value not in (None, ""):
            return value
    return None


def _load_bool_env(*names: str, default: bool) -> bool:
    value = _load_env(*names)
    if value is None:
        return default
    return value not in ("0", "false", "False")


def _env_flag_enabled(*names: str) -> bool:
    for name in names:
        value = os.getenv(name)
        if value is not None and value.strip().lower() in ("1", "true", "yes", "on"):
            return True
    return False


def _web_password_file() -> Path:
    return resolve_data_dir() / ".web_password"


def _load_web_password_from_file() -> str | None:
    try:
        path = _web_password_file()
        if path.is_file():
            value = path.read_text(encoding="utf-8").strip()
            if value:
                return value
    except OSError:
        pass
    return None


def _load_web_password() -> str | None:
    env_value = os.getenv("AISTUDIO_WEB_PASSWORD") or os.getenv("AISTUDIO_ADMIN_PASSWORD")
    if env_value and env_value.strip():
        return env_value
    return _load_web_password_from_file()


def ensure_web_password_initialized(settings_obj: Settings) -> str | None:
    """Fail-closed 管理密码初始化。

    - 已有密码时直接返回；
    - 显式设置 AISTUDIO_ALLOW_NO_AUTH（1/true/yes/on）时保持无密码；
    - 否则优先读取数据目录下 .web_password，不存在则随机生成并以 0o600 落盘。
    日志仅记录文件路径，绝不打印明文密码。
    """
    existing = getattr(settings_obj, "web_password", None)
    if existing and str(existing).strip():
        return str(existing)
    if _env_flag_enabled("AISTUDIO_ALLOW_NO_AUTH"):
        return None

    password_path = _web_password_file()
    password = _load_web_password_from_file()
    if password is None:
        password = secrets.token_urlsafe(12)
        atomic_write_text(password_path, password, mode=0o600)
        _LOGGER.info("已生成管理密码并保存到 %s", password_path)
    else:
        _LOGGER.info("已从 %s 加载管理密码", password_path)
    settings_obj.web_password = password
    return password


def _load_dump_requests_env() -> bool:
    """检查 DEBUG / AISTUDIO_DEBUG 环境变量是否启用请求转储。

    注意：此环境变量专用于触发请求详细信息转储 (Dump)，不影响日志输出级别。
    """
    val = _load_env("DEBUG", "AISTUDIO_DEBUG", "AISTUDIO_DUMP_REQUESTS")
    if val is None:
        return False
    return val.strip().lower() in ("1", "true", "yes", "on", "dump", "y", "t")


def _load_dump_to_file_env() -> bool:
    """检查 AISTUDIO_DUMP_FILE / AISTUDIO_DUMP_TO_FILE 环境变量是否启用将请求转储持久化保存到文件。"""
    val = _load_env("AISTUDIO_DUMP_FILE", "AISTUDIO_DUMP_TO_FILE")
    if val is None:
        return False
    return val.strip().lower() in ("1", "true", "yes", "on", "dump", "y", "t")


def resolve_config_file(config_path: str | os.PathLike[str] | None = None) -> Path:
    """解析配置文件路径（优先使用 AISTUDIO_CONFIG_FILE 环境变量）。

    若目标路径配置文件不存在，则自动从内置配置模板初始化复制，绝不覆盖已有配置文件。
    """
    if config_path is not None:
        target = Path(config_path)
    else:
        override = os.getenv("AISTUDIO_CONFIG_FILE")
        target = Path(override) if override else _DEFAULT_CONFIG_PATH

    if not target.exists():
        for template in _TEMPLATE_CONFIG_PATHS:
            if template.is_file():
                try:
                    if template.resolve() == target.resolve():
                        break
                except OSError:
                    pass
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(template, target)
                    break
                except OSError:
                    pass
    return target


def resolve_data_dir() -> Path:
    """解析数据存储根目录（优先使用 AISTUDIO_DATA_DIR 环境变量）。"""
    override = os.getenv("AISTUDIO_DATA_DIR")
    if override:
        path = Path(override).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path
    _DEFAULT_DATA_DIR.mkdir(parents=True, exist_ok=True)
    return _DEFAULT_DATA_DIR.resolve()


def resolve_stats_file() -> Path:
    """解析调用量与 Token 统计持久化文件路径（优先使用 AISTUDIO_STATS_FILE）。"""
    override = os.getenv("AISTUDIO_STATS_FILE")
    if override:
        path = Path(override).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return resolve_data_dir() / "stats.json"


def resolve_rotator_state_file() -> Path:
    """解析账号调度与 429 冷却状态持久化文件路径（优先使用 AISTUDIO_ROTATOR_STATE_FILE）。"""
    override = os.getenv("AISTUDIO_ROTATOR_STATE_FILE")
    if override:
        path = Path(override).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return resolve_data_dir() / "rotator_state.json"


_AUTH_SEARCH_ROOTS = [
    _DEFAULT_DATA_DIR,  # 项目内 data/ 目录
]


def discover_auth_file() -> str | None:
    override = os.getenv("AISTUDIO_AUTH_FILE")
    if override:
        return override

    roots = list(_AUTH_SEARCH_ROOTS)
    env_data_dir = (os.getenv("AISTUDIO_DATA_DIR") or "").strip()
    if env_data_dir:
        roots.insert(0, Path(env_data_dir))

    for root in roots:
        if not root.is_dir():
            continue
        # 优先从 registry.json 读取活跃账号
        registry_path = root / "accounts" / "registry.json"
        if registry_path.exists():
            try:
                registry = json.loads(registry_path.read_text())
                active_id = registry.get("active_account_id")
                if active_id:
                    auth_path = root / "accounts" / active_id / "auth.json"
                    if auth_path.exists():
                        return str(auth_path)
            except (json.JSONDecodeError, KeyError):
                pass
    return None


def discover_proxy_url() -> str | None:
    explicit = (os.getenv("AISTUDIO_PROXY") or "").strip()
    # 显式直连模式：绝不再回退到系统代理环境变量或自动探测本地端口，
    # 便于桌面端「直连模式」确定生效。
    if explicit.lower() in ("direct", "none", "off"):
        return None
    env_proxy = (
        explicit
        or os.getenv("HTTPS_PROXY")
        or os.getenv("https_proxy")
        or os.getenv("HTTP_PROXY")
        or os.getenv("http_proxy")
    )
    if env_proxy:
        return env_proxy
    # 尝试自动探测本地代理（如 Termux 下的 Clash / v2ray）
    import socket

    for port in (7890, 10808):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.05)
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    return f"http://127.0.0.1:{port}"
        except Exception:
            pass
    return None


def resolve_timezone() -> str:
    """解析系统或配置时区（优先使用 AISTUDIO_TIMEZONE 环境变量）。"""
    override = os.getenv("AISTUDIO_TIMEZONE")
    if override and override.strip():
        return override.strip()
    try:
        from datetime import datetime

        tz = datetime.now().astimezone().tzinfo
        if tz:
            tz_str = str(tz)
            if "/" in tz_str:
                return tz_str
    except Exception:
        pass
    return "America/Los_Angeles"


@dataclass(slots=True)
class Settings:
    port: int = int(os.getenv("AISTUDIO_PORT", "8080"))
    auth_file: str | None = discover_auth_file()
    tmp_dir: str = os.getenv("AISTUDIO_TMP_DIR") or tempfile.gettempdir()
    proxy_url: str | None = discover_proxy_url()
    web_password: str | None = _load_web_password()
    api_keys: frozenset[str] = frozenset()
    timezone: str = resolve_timezone()
    data_dir: str = str(resolve_data_dir())
    accounts_dir: str = os.getenv("AISTUDIO_ACCOUNTS_DIR", "")
    stats_file: str = str(resolve_stats_file())
    rotator_state_file: str = str(resolve_rotator_state_file())
    config_file: str = str(resolve_config_file())
    persist_stats: bool = _load_bool_env("AISTUDIO_PERSIST_STATS", default=True)
    persist_rotator: bool = _load_bool_env("AISTUDIO_PERSIST_ROTATOR", default=True)
    dump_requests: bool = _load_dump_requests_env()
    dump_to_file: bool = _load_dump_to_file_env()
    dump_dir: str = os.getenv("AISTUDIO_DUMP_DIR", str(_PROJECT_ROOT / "dumps"))
    log_level: str = "INFO"

    @property
    def auth_enabled(self) -> bool:
        """网页管理端鉴权是否开启。"""
        return bool(self.web_password)


settings = Settings()
