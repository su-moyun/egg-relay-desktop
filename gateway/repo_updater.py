"""双端 DIY 版仓库版本检查、安全拉取更新与自重启模块。

支持的运行模式：
    - desktop_managed : 桌面端打包或由桌面端快捷助手托管（引导去桌面端更新）
    - docker          : Docker 容器运行（只检查版本，给出宿主机更新命令）
    - git             : 本地 Git 源码仓库运行（支持 git fetch / git pull --ff-only）
    - snapshot        : 无 .git 的源码压缩包 / InstaBox 目录运行（安全下载 zip 覆盖源码并保留运行数据）
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

DEFAULT_UPDATE_REPO = "sumo-yunran/egg-relay"
DEFAULT_UPDATE_BRANCH = "main"

ALLOWED_UPDATE_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "codeload.github.com",
    }
)

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]*$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

MAX_ARCHIVE_BYTES = 120 * 1024 * 1024  # 120 MiB 压缩包下载上限
MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024  # 256 MiB 解压总大小上限
MAX_REDIRECTS = 5

DOCKER_MANUAL_COMMAND = "git pull && docker compose up -d --build"

_MODE_LABELS = {
    "git": "Git 源码",
    "snapshot": "源码快照",
    "docker": "Docker 容器",
    "desktop_managed": "桌面端托管",
}

_GIT_DIRTY_IGNORED_PREFIXES = (
    "gateway/cache/",
    "aistudio-api/data/",
    "cloudflared/",
    "tailscale-state/",
)
_GIT_DIRTY_IGNORED_EXACT = frozenset(
    {
        ".env",
        "gateway/cache",
        "aistudio-api/data",
        "cloudflared",
        "tailscale-state",
    }
)

_SNAPSHOT_RESERVED_TOP_DIRS = frozenset(
    {
        "cloudflared",
        "tailscale-state",
        ".venv",
        "venv",
        "node_modules",
        ".git",
    }
)
_SNAPSHOT_RESERVED_ANY_DIRS = frozenset(
    {
        ".venv",
        "venv",
        "node_modules",
        ".git",
    }
)
_SNAPSHOT_RESERVED_PREFIXES = (
    "gateway/cache",
    "aistudio-api/data",
)


def _env_truthy(name: str) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def version_marker_path(repo_root: Path | None = None) -> Path:
    root = (repo_root or default_repo_root()).resolve()
    return root / "gateway" / "cache" / ".repo_version"


def validate_repo_slug(repo: str) -> str:
    value = str(repo or "").strip()
    if not _REPO_SLUG_RE.fullmatch(value):
        raise ValueError(f"仓库地址格式非法（需为 owner/repo）: {value!r}")
    owner, name = value.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."} or ".." in owner or ".." in name:
        raise ValueError(f"仓库地址包含非法路径段: {value!r}")
    return value


def validate_branch_name(branch: str) -> str:
    value = str(branch or "").strip()
    if (
        not value
        or len(value) > 128
        or not _BRANCH_NAME_RE.fullmatch(value)
        or ".." in value
        or "//" in value
        or "@{" in value
        or value.endswith(("/", "."))
    ):
        raise ValueError(f"分支名称非法: {value!r}")
    return value


def validate_update_url(url: str) -> str:
    value = str(url or "").strip()
    parsed = urlsplit(value)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"仅允许 HTTPS 更新地址: {value!r}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_UPDATE_HOSTS:
        raise ValueError(f"不允许的更新域名: {host!r}")
    if parsed.username or parsed.password:
        raise ValueError("更新地址禁止包含凭据信息")
    if parsed.port not in (None, 443):
        raise ValueError(f"不允许的更新端口: {parsed.port!r}")
    return value


def get_configured_repo_and_branch() -> tuple[str, str]:
    raw_repo = (os.getenv("GATEWAY_UPDATE_REPO") or "").strip() or DEFAULT_UPDATE_REPO
    raw_branch = (os.getenv("GATEWAY_UPDATE_BRANCH") or "").strip() or DEFAULT_UPDATE_BRANCH
    return validate_repo_slug(raw_repo), validate_branch_name(raw_branch)


def _resolve_proxy(proxy_url: str | None = None) -> str | None:
    for candidate in (
        proxy_url,
        os.getenv("RELAY_PROXY_URL"),
        os.getenv("AISTUDIO_PROXY"),
    ):
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    return None


def detect_deploy_mode(repo_root: Path | None = None) -> str:
    if (
        getattr(sys, "frozen", False)
        or _env_truthy("EGG_RELAY_DESKTOP")
        or _env_truthy("EGG_RELAY_MANAGED_BY_DESKTOP")
    ):
        return "desktop_managed"
    if Path("/.dockerenv").exists() or _env_truthy("GATEWAY_IN_DOCKER"):
        return "docker"
    root = (repo_root or default_repo_root()).resolve()
    if (root / ".git").exists() and shutil.which("git") is not None:
        return "git"
    return "snapshot"


def _read_version_marker(repo_root: Path | None = None) -> dict[str, Any]:
    marker = version_marker_path(repo_root)
    if not marker.is_file():
        return {}
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_version_marker(
    *,
    repo_root: Path | None = None,
    sha: str,
    summary: str,
    repo: str,
    branch: str,
) -> None:
    marker = version_marker_path(repo_root)
    marker.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "sha": str(sha or "").strip(),
        "summary": str(summary or "").strip(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "repo": repo,
        "branch": branch,
    }
    tmp_file = marker.with_suffix(".tmp")
    tmp_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_file, marker)


def _git_env(proxy_url: str | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if proxy_url:
        env["HTTPS_PROXY"] = proxy_url
        env["HTTP_PROXY"] = proxy_url
        env["https_proxy"] = proxy_url
        env["http_proxy"] = proxy_url
        env["ALL_PROXY"] = proxy_url
        env["all_proxy"] = proxy_url
    return env


def _run_git(
    args: list[str],
    *,
    repo_root: Path,
    proxy_url: str | None = None,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=_git_env(proxy_url),
    )


def _is_git_dirty_ignored(path_str: str) -> bool:
    norm = path_str.replace("\\", "/").strip()
    if norm.startswith('"') and norm.endswith('"') and len(norm) >= 2:
        norm = norm[1:-1]
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    if not norm:
        return True
    low = norm.lower()
    if low in _GIT_DIRTY_IGNORED_EXACT:
        return True
    return any(low.startswith(prefix) for prefix in _GIT_DIRTY_IGNORED_PREFIXES)


def _list_git_dirty_files(repo_root: Path) -> list[str]:
    proc = _run_git(
        ["-c", "core.quotepath=false", "status", "--porcelain", "--untracked-files=no"],
        repo_root=repo_root,
        timeout=10.0,
    )
    if proc.returncode != 0:
        return []
    dirty: list[str] = []
    seen: set[str] = set()
    for raw_line in proc.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        path_part = raw_line[3:].strip()
        if not path_part:
            continue
        candidates = [p.strip() for p in path_part.split(" -> ")] if " -> " in path_part else [path_part]
        kept = [c.replace("\\", "/").strip('"') for c in candidates if not _is_git_dirty_ignored(c)]
        if kept:
            label = kept[-1]
            if label not in seen:
                seen.add(label)
                dirty.append(label)
    return dirty


def _can_self_restart(mode: str) -> bool:
    if mode in {"docker", "desktop_managed"}:
        return False
    return not _env_truthy("GATEWAY_DISABLE_SELF_RESTART")


def get_local_version_info(repo_root: Path | None = None) -> dict[str, Any]:
    root = (repo_root or default_repo_root()).resolve()
    mode = detect_deploy_mode(root)
    config_error = ""
    try:
        repo, branch = get_configured_repo_and_branch()
    except ValueError as exc:
        repo, branch = DEFAULT_UPDATE_REPO, DEFAULT_UPDATE_BRANCH
        config_error = str(exc)

    marker = _read_version_marker(root)
    sha = ""
    short_sha = ""
    summary = ""
    date = ""
    current_branch = ""
    dirty_files: list[str] = []

    if mode == "git":
        try:
            p_full = _run_git(["rev-parse", "HEAD"], repo_root=root, timeout=8.0)
            p_short = _run_git(["rev-parse", "--short", "HEAD"], repo_root=root, timeout=8.0)
            p_log = _run_git(["log", "-1", "--format=%cI%n%s"], repo_root=root, timeout=8.0)
            p_branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo_root=root, timeout=8.0)
            if p_full.returncode == 0:
                sha = p_full.stdout.strip()
            if p_short.returncode == 0:
                short_sha = p_short.stdout.strip()
            elif sha:
                short_sha = sha[:7]
            if p_log.returncode == 0:
                lines = p_log.stdout.splitlines()
                if lines:
                    date = lines[0].strip()
                if len(lines) > 1:
                    summary = lines[1].strip()
            if p_branch.returncode == 0:
                current_branch = p_branch.stdout.strip()
            dirty_files = _list_git_dirty_files(root)
        except Exception:
            pass

    if not sha and marker:
        sha = str(marker.get("sha") or "").strip()
        short_sha = sha[:7] if sha else ""
        summary = str(marker.get("summary") or "").strip()
        date = str(marker.get("updated_at") or "").strip()
        if not current_branch:
            current_branch = str(marker.get("branch") or "").strip()

    manual_command = ""
    if mode == "docker":
        manual_command = DOCKER_MANUAL_COMMAND
    elif mode == "git":
        manual_command = f"git pull --ff-only origin {branch}"

    info: dict[str, Any] = {
        "mode": mode,
        "mode_label": _MODE_LABELS.get(mode, mode),
        "repo": repo,
        "branch": branch,
        "current_branch": current_branch or branch,
        "sha": sha,
        "short_sha": short_sha,
        "summary": summary,
        "date": date,
        "version_known": bool(sha),
        "dirty_files": dirty_files,
        "has_dirty_files": bool(dirty_files),
        "can_apply": mode in {"git", "snapshot"},
        "can_restart": _can_self_restart(mode),
        "manual_command": manual_command,
        "updated_at": str(marker.get("updated_at") or ""),
    }
    if config_error:
        info["config_error"] = config_error
    if mode == "desktop_managed":
        info["message"] = "当前由桌面端托管运行，请前往桌面端「快捷助手 → 检查更新」检查并升级。"
    return info


def _http_get_checked(
    url: str,
    *,
    proxy_url: str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 12.0,
) -> httpx.Response:
    current = validate_update_url(url)
    with httpx.Client(
        timeout=timeout,
        proxy=proxy_url,
        follow_redirects=False,
        headers=headers or {},
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            resp = client.get(current)
            if resp.status_code in {301, 302, 303, 307, 308}:
                loc = resp.headers.get("location") or ""
                if not loc:
                    return resp
                current = validate_update_url(urljoin(current, loc))
                continue
            return resp
    raise RuntimeError("更新请求重定向次数过多")


def _download_archive_checked(
    url: str,
    dest_path: Path,
    *,
    proxy_url: str | None = None,
    timeout: float = 45.0,
    max_bytes: int = MAX_ARCHIVE_BYTES,
) -> str:
    current = validate_update_url(url)
    headers = {"User-Agent": "egg-relay-updater"}
    with httpx.Client(
        timeout=timeout,
        proxy=proxy_url,
        follow_redirects=False,
        headers=headers,
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            with client.stream("GET", current) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    loc = resp.headers.get("location") or ""
                    if not loc:
                        raise RuntimeError(f"下载重定向缺少 Location（HTTP {resp.status_code}）")
                    current = validate_update_url(urljoin(current, loc))
                    continue
                if resp.status_code != 200:
                    raise RuntimeError(f"下载源码包失败（HTTP {resp.status_code}）")
                cl_raw = (resp.headers.get("content-length") or "").strip()
                if cl_raw.isdigit() and int(cl_raw) > max_bytes:
                    raise ValueError(f"源码压缩包超过大小限制（{max_bytes // (1024 * 1024)} MiB）")
                total = 0
                with dest_path.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(f"源码压缩包超过大小限制（{max_bytes // (1024 * 1024)} MiB）")
                        fh.write(chunk)
                return current
    raise RuntimeError("下载源码包重定向次数过多")


def _fetch_github_latest_commit(
    repo: str,
    branch: str,
    *,
    proxy_url: str | None = None,
    timeout: float = 12.0,
) -> dict[str, str]:
    api_url = validate_update_url(f"https://api.github.com/repos/{repo}/commits/{branch}")
    resp = _http_get_checked(
        api_url,
        proxy_url=proxy_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "egg-relay-updater",
        },
        timeout=timeout,
    )
    if resp.status_code != 200:
        detail = ""
        try:
            j = resp.json()
            if isinstance(j, dict) and j.get("message"):
                detail = f": {j['message']}"
        except Exception:
            pass
        raise RuntimeError(f"GitHub API 返回 HTTP {resp.status_code}{detail}")
    data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError("GitHub API 响应格式异常")
    sha = str(data.get("sha") or "").strip()
    commit_obj = data.get("commit") if isinstance(data.get("commit"), dict) else {}
    raw_msg = str(commit_obj.get("message") or "").strip()
    summary = raw_msg.splitlines()[0].strip() if raw_msg else ""
    committer = commit_obj.get("committer") if isinstance(commit_obj.get("committer"), dict) else {}
    author = commit_obj.get("author") if isinstance(commit_obj.get("author"), dict) else {}
    date = str(committer.get("date") or author.get("date") or "").strip()
    return {
        "sha": sha,
        "short_sha": sha[:7] if sha else "",
        "summary": summary,
        "date": date,
    }


def check_repo_update(
    proxy_url: str | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    root = (repo_root or default_repo_root()).resolve()
    local = get_local_version_info(repo_root=root)
    mode = local["mode"]

    if mode == "desktop_managed":
        return {
            **local,
            "checked": False,
            "has_update": False,
            "behind_count": 0,
            "latest_sha": "",
            "latest_short_sha": "",
            "latest_summary": "",
            "latest_date": "",
            "commits": [],
            "source": "desktop_managed",
            "error": "",
            "message": "当前由桌面端托管运行，请使用桌面端「快捷助手 → 检查更新」。",
        }

    try:
        repo, branch = get_configured_repo_and_branch()
    except ValueError as exc:
        return {
            **local,
            "checked": False,
            "has_update": False,
            "behind_count": 0,
            "latest_sha": "",
            "latest_short_sha": "",
            "latest_summary": "",
            "latest_date": "",
            "commits": [],
            "source": "config_error",
            "error": str(exc),
            "message": str(exc),
        }

    eff_proxy = _resolve_proxy(proxy_url)
    fetch_fallback_note = ""

    if mode == "git":
        try:
            p_fetch = _run_git(
                ["fetch", "origin", branch],
                repo_root=root,
                proxy_url=eff_proxy,
                timeout=25.0,
            )
            if p_fetch.returncode == 0:
                ref = f"origin/{branch}"
                p_cnt = _run_git(["rev-list", "--count", f"HEAD..{ref}"], repo_root=root, timeout=10.0)
                behind = int(p_cnt.stdout.strip()) if p_cnt.returncode == 0 and p_cnt.stdout.strip().isdigit() else 0

                p_commits = _run_git(["log", f"HEAD..{ref}", "--oneline", "-n", "10"], repo_root=root, timeout=10.0)
                commits: list[dict[str, str]] = []
                if p_commits.returncode == 0:
                    for line in p_commits.stdout.splitlines():
                        s = line.strip()
                        if not s:
                            continue
                        parts = s.split(" ", 1)
                        commits.append(
                            {
                                "sha": parts[0],
                                "summary": parts[1].strip() if len(parts) > 1 else "",
                                "line": s,
                            }
                        )

                p_head = _run_git(["log", "-1", "--format=%H%n%cI%n%s", ref], repo_root=root, timeout=10.0)
                latest_sha = ""
                latest_date = ""
                latest_summary = ""
                if p_head.returncode == 0:
                    lines = p_head.stdout.splitlines()
                    if lines:
                        latest_sha = lines[0].strip()
                    if len(lines) > 1:
                        latest_date = lines[1].strip()
                    if len(lines) > 2:
                        latest_summary = lines[2].strip()

                has_update = behind > 0
                msg = f"发现 {behind} 个新提交可拉取" if has_update else "当前已是最新版本"
                return {
                    **local,
                    "repo": repo,
                    "branch": branch,
                    "checked": True,
                    "has_update": has_update,
                    "behind_count": behind,
                    "latest_sha": latest_sha,
                    "latest_short_sha": latest_sha[:7] if latest_sha else "",
                    "latest_summary": latest_summary,
                    "latest_date": latest_date,
                    "commits": commits,
                    "source": "git",
                    "error": "",
                    "message": msg,
                }
            fetch_err = (p_fetch.stderr or p_fetch.stdout or "").strip()
            fetch_fallback_note = f"git fetch 失败（{fetch_err[:120]}），已回落使用 GitHub API 检查"
        except Exception as exc:
            fetch_fallback_note = f"git fetch 异常（{exc}），已回落使用 GitHub API 检查"

    try:
        latest = _fetch_github_latest_commit(repo, branch, proxy_url=eff_proxy, timeout=12.0)
    except Exception as exc:
        err_msg = f"检查远端更新失败：{exc}"
        if fetch_fallback_note:
            err_msg = f"{fetch_fallback_note}；{err_msg}"
        return {
            **local,
            "repo": repo,
            "branch": branch,
            "checked": False,
            "has_update": False,
            "behind_count": 0,
            "latest_sha": "",
            "latest_short_sha": "",
            "latest_summary": "",
            "latest_date": "",
            "commits": [],
            "source": "github_api",
            "error": err_msg,
            "message": err_msg,
        }

    latest_sha = latest["sha"]
    local_sha = local.get("sha") or ""
    has_update = False
    if latest_sha:
        if not local_sha:
            has_update = True
        elif latest_sha != local_sha and not latest_sha.startswith(local_sha):
            has_update = True
            if mode == "git":
                try:
                    anc = _run_git(["merge-base", "--is-ancestor", latest_sha, "HEAD"], repo_root=root, timeout=5.0)
                    if anc.returncode == 0:
                        has_update = False
                except Exception:
                    pass

    commits_out: list[dict[str, str]] = []
    if has_update and latest_sha:
        commits_out.append(
            {
                "sha": latest["short_sha"],
                "summary": latest["summary"],
                "date": latest["date"],
                "line": f"{latest['short_sha']} {latest['summary']}".strip(),
            }
        )

    if has_update:
        msg = (
            "本地版本未知，已获取到远端最新版本，可拉取同步"
            if not local_sha
            else f"发现远端新版本 {latest['short_sha']}"
        )
    else:
        msg = "当前已是最新版本"
    if fetch_fallback_note:
        msg = f"{msg}（{fetch_fallback_note}）"

    return {
        **local,
        "repo": repo,
        "branch": branch,
        "checked": True,
        "has_update": has_update,
        "behind_count": 1 if has_update else 0,
        "latest_sha": latest_sha,
        "latest_short_sha": latest["short_sha"],
        "latest_summary": latest["summary"],
        "latest_date": latest["date"],
        "commits": commits_out,
        "source": "github_api",
        "error": "",
        "message": msg,
    }


def _requirements_hashes(repo_root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel in ("requirements.txt", "gateway/requirements.txt"):
        p = repo_root / rel
        if p.is_file():
            try:
                out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
            except Exception:
                pass
    return out


def _maybe_install_requirements(
    repo_root: Path,
    before: dict[str, str],
    after: dict[str, str],
    *,
    proxy_url: str | None = None,
) -> tuple[bool, str]:
    changed_paths: list[Path] = []
    seen_hashes: set[str] = set()
    for rel in ("requirements.txt", "gateway/requirements.txt"):
        new_h = after.get(rel)
        if new_h and new_h != before.get(rel) and new_h not in seen_hashes:
            seen_hashes.add(new_h)
            changed_paths.append(repo_root / rel)
    if not changed_paths:
        return False, ""

    warnings: list[str] = []
    updated_any = False
    for req_file in changed_paths:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "-r", str(req_file)],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180.0,
                env=_git_env(proxy_url),
            )
            if proc.returncode == 0:
                updated_any = True
            else:
                detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
                warnings.append(f"依赖自动安装失败（{req_file.name}）：{detail[:200]}")
        except Exception as exc:
            warnings.append(f"依赖自动安装异常（{req_file.name}）：{exc}")
    return updated_any, "；".join(warnings)


def is_safe_archive_relpath(raw_name: str) -> tuple[bool, str]:
    """校验压缩包条目路径安全性（禁止绝对路径、盘符、空字节与 .. 穿越）。"""
    if not raw_name or "\x00" in raw_name:
        return False, "路径为空或包含非法空字节"
    if raw_name.startswith(("/", "\\")) or _WIN_DRIVE_RE.match(raw_name):
        return False, f"禁止绝对路径或盘符路径: {raw_name}"
    normalized = raw_name.replace("\\", "/")
    raw_parts = normalized.split("/")
    clean_parts: list[str] = []
    for part in raw_parts:
        if part in {"", "."}:
            continue
        if part == ".." or _WIN_DRIVE_RE.match(part):
            return False, f"检测到上级目录穿越: {raw_name}"
        clean_parts.append(part)
    if not clean_parts:
        return False, f"无效空路径: {raw_name}"
    return True, "/".join(clean_parts)


def is_preserved_path(rel_posix: str) -> bool:
    """判断快照覆盖时是否属于必须跳过的运行期/敏感保留路径。"""
    norm = rel_posix.replace("\\", "/").strip("/")
    if not norm:
        return True
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return True
    lparts = [p.lower() for p in parts]
    lrel = "/".join(lparts)

    if lparts[0] in _SNAPSHOT_RESERVED_TOP_DIRS:
        return True
    if any(p in _SNAPSHOT_RESERVED_ANY_DIRS for p in lparts):
        return True
    for prefix in _SNAPSHOT_RESERVED_PREFIXES:
        if lrel == prefix or lrel.startswith(prefix + "/"):
            return True

    fname = lparts[-1]
    if fname == ".env":
        return True
    if fname.startswith(".env.") and fname != ".env.example":
        return True
    return False


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    return ((info.external_attr >> 16) & 0o170000) == 0o120000


def extract_snapshot_zip(
    zip_path: Path,
    repo_root: Path,
    *,
    max_uncompressed_bytes: int = MAX_UNCOMPRESSED_BYTES,
) -> dict[str, Any]:
    """安全解压 GitHub 源码快照压缩包到 repo_root，防 Zip Slip 并严格跳过保留区。"""
    resolved_root = repo_root.resolve()
    planned: list[tuple[zipfile.ZipInfo, Path, str]] = []
    skipped = 0
    total_uncompressed = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("源码压缩包为空")

        # 第一遍：校验全部原始路径与符号链接，检测是否具备统一顶层包裹目录（如 egg-relay-main/）
        validated_entries: list[tuple[zipfile.ZipInfo, list[str]]] = []
        top_dirs: set[str] = set()
        for info in infos:
            if _is_zip_symlink(info):
                raise ValueError(f"压缩包包含不安全的符号链接条目: {info.filename}")
            ok, norm_or_err = is_safe_archive_relpath(info.filename)
            if not ok:
                raise ValueError(f"压缩包路径校验失败（{norm_or_err}）")
            parts = norm_or_err.split("/")
            top_dirs.add(parts[0])
            validated_entries.append((info, parts))

        strip_top = len(top_dirs) == 1 and any(len(parts) > 1 for _, parts in validated_entries)

        for info, parts in validated_entries:
            rel_parts = parts[1:] if strip_top else parts
            if not rel_parts:
                continue
            rel_posix = "/".join(rel_parts)
            if info.is_dir() or info.filename.endswith("/"):
                continue
            if is_preserved_path(rel_posix):
                skipped += 1
                continue

            total_uncompressed += max(0, int(info.file_size))
            if total_uncompressed > max_uncompressed_bytes:
                raise ValueError("压缩包解压体积超过安全上限")

            dest = (resolved_root / Path(*rel_parts)).resolve()
            if not dest.is_relative_to(resolved_root) or dest == resolved_root:
                raise ValueError(f"目标路径越界: {rel_posix}")
            planned.append((info, dest, rel_posix))

        # 第二遍：全部通过校验后再落盘，保证异常压缩包零写入
        updated_files = 0
        for info, dest, _rel_posix in planned:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_fh, dest.open("wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh, length=65536)
            updated_files += 1

        comment_sha = ""
        try:
            raw_comment = (zf.comment or b"").decode("utf-8", errors="ignore").strip()
            if re.fullmatch(r"[0-9a-fA-F]{7,40}", raw_comment):
                comment_sha = raw_comment.lower()
        except Exception:
            pass

    return {
        "files_updated": updated_files,
        "files_skipped": skipped,
        "archive_sha": comment_sha,
    }


def apply_repo_update(
    allow_autostash: bool = False,
    proxy_url: str | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    root = (repo_root or default_repo_root()).resolve()
    local = get_local_version_info(repo_root=root)
    mode = local["mode"]

    if mode == "desktop_managed":
        return {
            "success": False,
            "updated": False,
            "mode": mode,
            "needs_restart": False,
            "can_restart": False,
            "message": "当前由桌面端托管运行，请使用桌面端「快捷助手 → 检查更新」。",
        }

    if mode == "docker":
        return {
            "success": False,
            "updated": False,
            "mode": mode,
            "manual_command": DOCKER_MANUAL_COMMAND,
            "needs_restart": False,
            "can_restart": False,
            "message": f"Docker 容器模式不支持在线拉取覆盖，请在宿主机执行：{DOCKER_MANUAL_COMMAND}",
        }

    try:
        repo, branch = get_configured_repo_and_branch()
    except ValueError as exc:
        return {
            "success": False,
            "updated": False,
            "mode": mode,
            "needs_restart": False,
            "can_restart": local["can_restart"],
            "message": str(exc),
        }

    eff_proxy = _resolve_proxy(proxy_url)
    old_sha = local.get("sha") or ""
    req_before = _requirements_hashes(root)

    if mode == "git":
        dirty_files = _list_git_dirty_files(root)
        stashed = False
        if dirty_files and not allow_autostash:
            return {
                "success": False,
                "updated": False,
                "mode": "git",
                "dirty_files": dirty_files,
                "needs_autostash": True,
                "needs_restart": False,
                "can_restart": local["can_restart"],
                "message": f"检测到 {len(dirty_files)} 个本地已修改跟踪文件，请先处理或勾选「暂存本地修改后再拉取」。",
            }
        if dirty_files and allow_autostash:
            p_stash = _run_git(
                ["stash", "push", "-m", "egg-relay-auto-update"],
                repo_root=root,
                timeout=20.0,
            )
            if p_stash.returncode != 0:
                detail = (p_stash.stderr or p_stash.stdout or "git stash 失败").strip()
                return {
                    "success": False,
                    "updated": False,
                    "mode": "git",
                    "dirty_files": dirty_files,
                    "needs_restart": False,
                    "can_restart": local["can_restart"],
                    "message": f"暂存本地修改失败：{detail}",
                }
            stashed = True

        try:
            p_pull = _run_git(
                ["pull", "--ff-only", "origin", branch],
                repo_root=root,
                proxy_url=eff_proxy,
                timeout=60.0,
            )
        except Exception as exc:
            return {
                "success": False,
                "updated": False,
                "mode": "git",
                "stashed": stashed,
                "needs_restart": False,
                "can_restart": local["can_restart"],
                "message": f"拉取更新失败：{exc}",
            }

        if p_pull.returncode != 0:
            detail = (p_pull.stderr or p_pull.stdout or "git pull 失败").strip()
            return {
                "success": False,
                "updated": False,
                "mode": "git",
                "stashed": stashed,
                "needs_restart": False,
                "can_restart": local["can_restart"],
                "message": f"git pull --ff-only 失败：{detail}",
            }

        after_info = get_local_version_info(repo_root=root)
        new_sha = after_info.get("sha") or ""
        new_summary = after_info.get("summary") or ""
        updated = bool(new_sha and new_sha != old_sha)
        req_after = _requirements_hashes(root)
        deps_updated, deps_warning = _maybe_install_requirements(
            root, req_before, req_after, proxy_url=eff_proxy
        )
        _write_version_marker(
            repo_root=root,
            sha=new_sha,
            summary=new_summary,
            repo=repo,
            branch=branch,
        )
        msg = (
            f"已更新至 {new_sha[:7]}（{new_summary}）" if new_summary else f"已更新至 {new_sha[:7]}"
        ) if updated else "仓库已是最新版本，无需更新"
        if stashed:
            msg += "（本地修改已暂存到 git stash）"
        if deps_updated:
            msg += "；Python 依赖已同步安装"
        if deps_warning:
            msg += f"；提示：{deps_warning}"

        return {
            "success": True,
            "updated": updated,
            "mode": "git",
            "old_sha": old_sha,
            "new_sha": new_sha,
            "old_short_sha": old_sha[:7] if old_sha else "",
            "new_short_sha": new_sha[:7] if new_sha else "",
            "summary": new_summary,
            "stashed": stashed,
            "deps_updated": deps_updated,
            "deps_warning": deps_warning,
            "needs_restart": updated,
            "can_restart": local["can_restart"],
            "message": msg,
        }

    # snapshot 模式
    archive_url = validate_update_url(f"https://github.com/{repo}/archive/refs/heads/{branch}.zip")
    latest_meta: dict[str, str] = {}
    try:
        latest_meta = _fetch_github_latest_commit(repo, branch, proxy_url=eff_proxy, timeout=12.0)
    except Exception:
        latest_meta = {}

    try:
        with tempfile.TemporaryDirectory(prefix="egg_relay_upd_") as tmp_dir:
            zip_path = Path(tmp_dir) / "snapshot.zip"
            _download_archive_checked(archive_url, zip_path, proxy_url=eff_proxy, timeout=60.0)
            extract_res = extract_snapshot_zip(zip_path, root)
    except Exception as exc:
        return {
            "success": False,
            "updated": False,
            "mode": "snapshot",
            "needs_restart": False,
            "can_restart": local["can_restart"],
            "message": f"源码快照拉取或解压失败：{exc}",
        }

    new_sha = latest_meta.get("sha") or extract_res.get("archive_sha") or ""
    new_summary = latest_meta.get("summary") or ""
    updated = True if (not old_sha or not new_sha or new_sha != old_sha) else False
    req_after = _requirements_hashes(root)
    deps_updated, deps_warning = _maybe_install_requirements(
        root, req_before, req_after, proxy_url=eff_proxy
    )
    _write_version_marker(
        repo_root=root,
        sha=new_sha,
        summary=new_summary,
        repo=repo,
        branch=branch,
    )

    short_new = new_sha[:7] if new_sha else "latest"
    msg = (
        f"源码快照已更新至 {short_new}（覆盖 {extract_res['files_updated']} 个文件，跳过 {extract_res['files_skipped']} 个保留项）"
    )
    if deps_updated:
        msg += "；Python 依赖已同步安装"
    if deps_warning:
        msg += f"；提示：{deps_warning}"

    return {
        "success": True,
        "updated": updated,
        "mode": "snapshot",
        "old_sha": old_sha,
        "new_sha": new_sha,
        "old_short_sha": old_sha[:7] if old_sha else "",
        "new_short_sha": new_sha[:7] if new_sha else "",
        "summary": new_summary,
        "files_updated": extract_res["files_updated"],
        "files_skipped": extract_res["files_skipped"],
        "deps_updated": deps_updated,
        "deps_warning": deps_warning,
        "needs_restart": True,
        "can_restart": local["can_restart"],
        "message": msg,
    }


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def schedule_gateway_restart(
    gateway_file: Path,
    delay_sec: float = 1.0,
) -> tuple[bool, str]:
    gw_path = Path(gateway_file).resolve()
    repo_root = gw_path.parent.parent
    mode = detect_deploy_mode(repo_root)

    if mode == "desktop_managed":
        return False, "当前由桌面端托管运行，请通过桌面端快捷助手重启服务。"
    if mode == "docker":
        return False, f"Docker 容器模式不支持进程内自重启，请在宿主机执行：{DOCKER_MANUAL_COMMAND}"
    if _env_truthy("GATEWAY_DISABLE_SELF_RESTART"):
        return False, "当前环境已禁用自动重启（GATEWAY_DISABLE_SELF_RESTART=1），请手动重启网关。"

    py_exe = sys.executable
    launch_args = [str(gw_path), *sys.argv[1:]]
    pid = os.getpid()
    wait_delay = max(0.3, min(float(delay_sec), 10.0))

    try:
        if os.name == "nt":
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            ps_exe = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
            if ps_exe:
                arg_list_expr = "@(" + ", ".join(_ps_quote(a) for a in launch_args) + ")"
                ps_cmd = (
                    f"Wait-Process -Id {pid} -Timeout 15 -ErrorAction SilentlyContinue; "
                    f"Start-Sleep -Milliseconds 300; "
                    f"Start-Process -FilePath {_ps_quote(py_exe)} "
                    f"-ArgumentList {arg_list_expr} "
                    f"-WorkingDirectory {_ps_quote(str(gw_path.parent))} "
                    f"-WindowStyle Hidden"
                )
                subprocess.Popen(
                    [ps_exe, "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                    cwd=str(gw_path.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                    close_fds=True,
                )
            else:
                pyw = Path(py_exe).with_name("pythonw.exe")
                helper_exe = str(pyw) if pyw.is_file() else py_exe
                helper_code = (
                    "import os, subprocess, sys, time; "
                    f"pid={pid}; "
                    "end=time.time()+15.0\n"
                    "while time.time()<end:\n"
                    "  try:\n"
                    "    os.kill(pid, 0)\n"
                    "    time.sleep(0.25)\n"
                    "  except OSError:\n"
                    "    break\n"
                    "time.sleep(0.3)\n"
                    f"subprocess.Popen({[py_exe, *launch_args]!r}, cwd={str(gw_path.parent)!r})\n"
                )
                subprocess.Popen(
                    [helper_exe, "-c", helper_code],
                    cwd=str(gw_path.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                    close_fds=True,
                )
        else:
            sleep_sec = max(1.2, wait_delay + 0.4)
            cmd_line = shlex.join([py_exe, *launch_args])
            sh_script = f"sleep {sleep_sec:.1f} && exec {cmd_line}"
            subprocess.Popen(
                ["sh", "-c", sh_script],
                cwd=str(gw_path.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
    except Exception as exc:
        return False, f"启动后台重启进程失败：{exc}"

    def _delayed_exit() -> None:
        time.sleep(wait_delay)
        os._exit(0)

    threading.Thread(target=_delayed_exit, name="gateway-self-restart", daemon=True).start()
    return True, "正在重启网关，请稍候 3~5 秒自动刷新..."
