"""Private secret storage for the Egg Relay desktop backend.

All secrets are stored as separate files under ``<user_data>/secrets`` with
best-effort owner-only permissions. Plain-text secret values are never logged.
"""

from __future__ import annotations

import contextlib
import getpass
import logging
import os
import secrets
import string
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

from .constants import UPSTREAM_API_KEY_PREFIX
from .paths import AppPaths, resolve_app_paths

_LOGGER = logging.getLogger(__name__)

WEB_PASSWORD_FILE = "web_password"
ADMIN_PASSWORD_FILE = "admin_password"
UPSTREAM_API_KEY_FILE = "upstream_api_key"
ADMIN_SECRET_FILE = "admin_secret"
ADMIN_PORTAL_TOKEN_FILE = "admin_portal_token"

_HEX_DIGITS = frozenset(string.hexdigits)


@dataclass(frozen=True)
class SecretsBundle:
    """All desktop-managed secrets handed to the worker processes."""

    web_password: str
    admin_password: str
    upstream_api_key: str
    admin_secret: str
    admin_portal_token: str


def _harden_windows_acl(path: Path) -> None:
    """Restrict file access to the current user on Windows (best effort)."""
    if os.name != "nt":
        return
    user = (os.environ.get("USERNAME") or "").strip()
    if not user:
        with contextlib.suppress(Exception):
            user = getpass.getuser()
    if not user:
        return
    domain = (os.environ.get("USERDOMAIN") or "").strip()
    principal = f"{domain}\\{user}" if domain else user
    try:
        completed = subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{principal}:F",
            ],
            capture_output=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except subprocess.TimeoutExpired:
        _LOGGER.debug("icacls 超时，未能收紧文件 ACL: path=%s timeout=8s", path)
        return
    except Exception as exc:  # noqa: BLE001 - ACL tightening must never block startup
        _LOGGER.debug("icacls 调用失败，未能收紧文件 ACL: path=%s error=%s", path, exc)
        return
    if completed.returncode != 0:
        _LOGGER.debug(
            "icacls 返回非零退出码，未能收紧文件 ACL: path=%s exit_code=%s",
            path,
            completed.returncode,
        )


def write_private_text(path: Path | str, text: str) -> Path:
    """Atomically write ``text`` to ``path`` with owner-only permissions.

    On POSIX the file is created with mode ``0o600``. On Windows an ``icacls``
    attempt restricts access to the current user; failures are ignored.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    )
    data = text.encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            with contextlib.suppress(OSError):
                os.fsync(handle.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    _harden_windows_acl(target)
    return target


def _read_secret(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8").strip()
        return raw or None
    except OSError:
        return None


def _is_hex_of_length(value: str | None, length: int) -> bool:
    if not value or len(value) != length:
        return False
    return all(ch in _HEX_DIGITS for ch in value)


def _write_if_needed(path: Path, value: str, current: str | None) -> bool:
    if current == value:
        return False
    write_private_text(path, value)
    return True


def _new_upstream_key() -> str:
    return f"{UPSTREAM_API_KEY_PREFIX}{secrets.token_hex(18)}"


def ensure_secrets(paths: AppPaths | None = None) -> SecretsBundle:
    """Load or generate and persist all desktop secrets.

    Guarantees ``upstream_api_key`` (and ``admin_password``) never equal
    ``web_password`` and that cryptographic tokens have the documented shape.
    """
    resolved = paths or resolve_app_paths()
    secrets_dir = resolved.secrets_dir
    secrets_dir.mkdir(parents=True, exist_ok=True)

    web_path = secrets_dir / WEB_PASSWORD_FILE
    admin_path = secrets_dir / ADMIN_PASSWORD_FILE
    upstream_path = secrets_dir / UPSTREAM_API_KEY_FILE
    secret_path = secrets_dir / ADMIN_SECRET_FILE
    portal_path = secrets_dir / ADMIN_PORTAL_TOKEN_FILE

    existing = {
        "web_password": _read_secret(web_path),
        "admin_password": _read_secret(admin_path),
        "upstream_api_key": _read_secret(upstream_path),
        "admin_secret": _read_secret(secret_path),
        "admin_portal_token": _read_secret(portal_path),
    }

    web_password = existing["web_password"] or secrets.token_urlsafe(12)
    _write_if_needed(web_path, web_password, existing["web_password"])

    admin_password = existing["admin_password"]
    if not admin_password or admin_password == web_password:
        admin_password = secrets.token_urlsafe(12)
        while admin_password == web_password:  # pragma: no cover - extremely rare
            admin_password = secrets.token_urlsafe(12)
    _write_if_needed(admin_path, admin_password, existing["admin_password"])

    upstream_key = existing["upstream_api_key"]
    if (
        not upstream_key
        or not upstream_key.startswith(UPSTREAM_API_KEY_PREFIX)
        or upstream_key == web_password
    ):
        upstream_key = _new_upstream_key()
        while upstream_key == web_password:  # pragma: no cover - prefix makes this unreachable
            upstream_key = _new_upstream_key()
    if upstream_key == admin_password:  # pragma: no cover - only manual edits
        upstream_key = _new_upstream_key()
    _write_if_needed(upstream_path, upstream_key, existing["upstream_api_key"])

    admin_secret = existing["admin_secret"]
    if not _is_hex_of_length(admin_secret, 64):
        admin_secret = secrets.token_hex(32)
    _write_if_needed(secret_path, admin_secret, existing["admin_secret"])

    portal_token = existing["admin_portal_token"]
    if not _is_hex_of_length(portal_token, 16):
        portal_token = secrets.token_hex(8)
    _write_if_needed(portal_path, portal_token, existing["admin_portal_token"])

    _LOGGER.debug("桌面端密钥目录已就绪: %s", secrets_dir)
    return SecretsBundle(
        web_password=web_password,
        admin_password=admin_password,
        upstream_api_key=upstream_key,
        admin_secret=admin_secret,
        admin_portal_token=portal_token,
    )


def set_custom_admin_password(
    paths: AppPaths | None, password: str
) -> SecretsBundle:
    """Persist a user-chosen gateway admin password and return the bundle."""
    resolved = paths or resolve_app_paths()
    bundle = ensure_secrets(resolved)
    clean = str(password or "").strip()
    if not clean:
        raise ValueError("管理员密码不能为空")
    if clean == bundle.web_password:
        raise ValueError("管理员密码不能与网页管理密码相同")
    write_private_text(resolved.secrets_dir / ADMIN_PASSWORD_FILE, clean)
    return replace(bundle, admin_password=clean)
