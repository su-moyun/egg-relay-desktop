"""Standalone API key store replacing New API's token & wallet tables."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

_LOCK = threading.Lock()
_TOKENS: list[dict[str, Any]] = []
_NEXT_ID = 1
_LOADED = False

VALID_EXPIRE_ACTIONS = ("delete", "rotate_key", "renew_quota")
_EXPIRE_ACTION_ALIASES = {
    "delete": "delete",
    "del": "delete",
    "remove": "delete",
    "rotate_key": "rotate_key",
    "rotate": "rotate_key",
    "refresh_key": "rotate_key",
    "renew_quota": "renew_quota",
    "renew": "renew_quota",
    "refresh_quota": "renew_quota",
    "reset_quota": "renew_quota",
}
_UNSET = object()

_ON_DELETE_HOOK: Callable[[str], Any] | None = None
_ON_ROTATE_HOOK: Callable[[str, str, bool], Any] | None = None
_ON_RENEW_QUOTA_HOOK: Callable[[str], Any] | None = None


def set_lifecycle_hooks(
    *,
    on_delete: Callable[[str], Any] | None = None,
    on_rotate: Callable[[str, str, bool], Any] | None = None,
    on_renew_quota: Callable[[str], Any] | None = None,
) -> None:
    """注册密钥到期或轮换时的外部联动回调（同步配额/缓存）。"""
    global _ON_DELETE_HOOK, _ON_ROTATE_HOOK, _ON_RENEW_QUOTA_HOOK
    _ON_DELETE_HOOK = on_delete
    _ON_ROTATE_HOOK = on_rotate
    _ON_RENEW_QUOTA_HOOK = on_renew_quota


def normalize_expire_action(raw: object) -> str:
    text = str(raw or "").strip().lower()
    return _EXPIRE_ACTION_ALIASES.get(text, "delete")


def _as_optional_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    try:
        val = int(float(raw)) if isinstance(raw, (str, float)) else int(raw)
        return val if val > 0 else None
    except (ValueError, TypeError):
        return None


def _as_optional_limit(raw: object) -> int | None:
    """解析单 Key 限流覆写值：-1=明确不限，正整数=固定上限，空/0/None=跟随全局默认。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    try:
        val = int(float(raw)) if isinstance(raw, (str, float)) else int(raw)
    except (ValueError, TypeError):
        return None
    if val == -1:
        return -1
    return val if val > 0 else None


def _resolve_initial_expiry(
    ttl_seconds: object = None,
    expires_at: object = None,
    *,
    now: int,
) -> tuple[int | None, int | None]:
    ttl = _as_optional_int(ttl_seconds)
    exp = _as_optional_int(expires_at)
    if ttl is not None:
        if exp is None or exp <= now:
            exp = now + ttl
        return ttl, exp
    if exp is not None:
        inferred_ttl = max(1, exp - now) if exp > now else None
        return inferred_ttl, exp
    return None, None


def _full_key(raw_key: object) -> str:
    s = str(raw_key or "").strip()
    if not s:
        return ""
    return s if s.startswith("sk-") else f"sk-{s}"


def normalize_model_mode(val: object) -> str:
    raw = str(val or "").strip().lower()
    if raw in {"whitelist", "only", "allowlist", "limited", "selected"}:
        return "whitelist"
    return "all"


def base_model_name(model: object) -> str:
    """规范化模型名：剥离 models/、-缓存/-cache 以及 抗截断-/流式扛截断- 前缀。"""
    raw = str(model or "").strip()
    if raw.lower().startswith("models/"):
        raw = raw[7:].strip()
    low = raw.lower()
    for suf in ("-缓存", "-cache"):
        if low.endswith(suf.lower()):
            raw = raw[: len(raw) - len(suf)].strip()
            break
    changed = True
    while changed and raw:
        changed = False
        for prefix in ("流式扛截断-", "抗截断-"):
            if raw.startswith(prefix):
                raw = raw[len(prefix) :].strip()
                changed = True
    return raw


def normalize_allowed_models(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace("\n", ",").split(",")]
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(p or "").strip() for p in raw]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        base = base_model_name(p)
        if not base or base == "查询额度":
            continue
        low = base.lower()
        if low not in seen:
            seen.add(low)
            out.append(base)
    return out


def is_model_allowed(tok: dict[str, Any] | None, model: object) -> bool:
    """按 Key 级模型白名单判断基础模型（及其 -缓存/抗截断- 变体）是否放行。"""
    if tok is None:
        return True
    base = base_model_name(model)
    if not base or base == "查询额度":
        return True
    if normalize_model_mode(tok.get("model_mode")) != "whitelist":
        return True
    allowed_low = {
        base_model_name(m).lower()
        for m in (tok.get("allowed_models") or [])
        if base_model_name(m)
    }
    return base.lower() in allowed_low


def normalize_purpose(raw: object) -> str:
    """规范化可选的密钥用途/备注说明（默认空字符串，限制最长 120 字）。"""
    if raw is None or isinstance(raw, bool):
        return ""
    return str(raw).strip()[:120]


def normalize_error_cooldown(val: object, *, default: bool = True) -> bool:
    """规范化单密钥「错误过多冷却」开关（默认开启）。"""
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        if val == 0:
            return False
        if val == 1:
            return True
    if isinstance(val, str):
        low = val.strip().lower()
        if low in {"0", "false", "off", "no", "disabled"}:
            return False
        if low in {"1", "true", "on", "yes", "enabled"}:
            return True
    return default


def _format_token(it: dict[str, Any]) -> dict[str, Any]:
    out = dict(it)
    out["purpose"] = normalize_purpose(out.get("purpose"))
    out.setdefault("allow_web_search", True)
    out["error_cooldown"] = normalize_error_cooldown(
        out.get("error_cooldown"), default=True
    )
    out["ttl_seconds"] = _as_optional_int(out.get("ttl_seconds"))
    out["expires_at"] = _as_optional_int(out.get("expires_at"))
    out["expire_action"] = normalize_expire_action(out.get("expire_action"))
    out["max_concurrency"] = _as_optional_limit(out.get("max_concurrency"))
    out["rate_limit_count"] = _as_optional_limit(out.get("rate_limit_count"))
    out["rate_limit_window"] = _as_optional_int(out.get("rate_limit_window"))
    out["max_input_tokens"] = _as_optional_limit(out.get("max_input_tokens"))
    out["model_mode"] = normalize_model_mode(out.get("model_mode"))
    out["allowed_models"] = normalize_allowed_models(out.get("allowed_models"))
    last_ref = _as_optional_int(out.get("last_refreshed_at"))
    if last_ref is not None:
        out["last_refreshed_at"] = last_ref
    elif "last_refreshed_at" not in out:
        out["last_refreshed_at"] = None
    return out


def storage_path() -> Path:
    raw = (os.getenv("GATEWAY_TOKENS_FILE") or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent / "cache" / "tokens.json"


def key_id(api_key: str) -> str:
    raw = (api_key or "").strip()
    if not raw:
        return ""
    if not raw.startswith("sk-"):
        raw = "sk-" + raw
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _persist() -> None:
    p = storage_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    payload = {"next_id": _NEXT_ID, "items": _TOKENS}
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def _migrate_from_newapi_db() -> int:
    db = (os.getenv("GATEWAY_NEWAPI_DB") or "").strip()
    if not db or not Path(db).is_file():
        return 0
    imported = 0
    try:
        c = sqlite3.connect(db, timeout=5.0)
        try:
            rows = c.execute(
                "SELECT id, name, key, status, deleted_at FROM tokens ORDER BY id ASC"
            ).fetchall()
        finally:
            c.close()
        global _NEXT_ID
        seen_keys: set[str] = set()
        for tid, name, raw_key, status, deleted_at in rows:
            if deleted_at is not None or not raw_key:
                continue
            k = str(raw_key).strip()
            if k.startswith("sk-"):
                k = k[3:]
            if not k or k in seen_keys:
                continue
            seen_keys.add(k)
            num_id = int(tid) if isinstance(tid, int) and tid > 0 else _NEXT_ID
            _NEXT_ID = max(_NEXT_ID, num_id + 1)
            _TOKENS.append(
                {
                    "id": num_id,
                    "name": str(name or f"key-{num_id}"),
                    "key": k,
                    "status": 1 if status in (None, 1) else 2,
                    "allow_web_search": True,
                    "created_at": int(time.time()),
                }
            )
            imported += 1
    except Exception:
        return 0
    return imported


def load(force: bool = False) -> int:
    global _TOKENS, _NEXT_ID, _LOADED
    with _LOCK:
        if _LOADED and not force:
            return len(_TOKENS)
        _TOKENS = []
        _NEXT_ID = 1
        p = storage_path()
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                items = data.get("items") if isinstance(data, dict) else []
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict) and it.get("key"):
                            _TOKENS.append(dict(it))
                if isinstance(data, dict) and isinstance(data.get("next_id"), int):
                    _NEXT_ID = max(_NEXT_ID, data["next_id"])
                for it in _TOKENS:
                    if isinstance(it.get("id"), int):
                        _NEXT_ID = max(_NEXT_ID, it["id"] + 1)
            except Exception:
                _TOKENS = []
        else:
            migrated = _migrate_from_newapi_db()
            if migrated:
                _persist()
        _LOADED = True
        return len(_TOKENS)


def _dispatch_lifecycle_events(events: list[dict[str, Any]]) -> None:
    for ev in events:
        act = ev.get("action")
        if act == "delete" and _ON_DELETE_HOOK is not None:
            try:
                _ON_DELETE_HOOK(str(ev.get("old_key") or ""))
            except Exception:
                pass
        elif act == "rotate_key" and _ON_ROTATE_HOOK is not None:
            try:
                _ON_ROTATE_HOOK(
                    str(ev.get("old_key") or ""),
                    str(ev.get("new_key") or ""),
                    bool(ev.get("reset_used", True)),
                )
            except Exception:
                pass
        elif act == "renew_quota" and _ON_RENEW_QUOTA_HOOK is not None:
            try:
                _ON_RENEW_QUOTA_HOOK(str(ev.get("key") or ""))
            except Exception:
                pass


def sweep_expired(now: float | None = None) -> list[dict[str, Any]]:
    """检查并处理已到期的密钥（直接删除 / 自动更换新密钥 / 自动刷新周期配额）。"""
    load()
    cur_ts = int(time.time() if now is None else float(now))
    events: list[dict[str, Any]] = []
    with _LOCK:
        changed = False
        kept: list[dict[str, Any]] = []
        for it in _TOKENS:
            exp = _as_optional_int(it.get("expires_at"))
            if exp is None or cur_ts < exp:
                kept.append(it)
                continue
            action = normalize_expire_action(it.get("expire_action"))
            old_full = _full_key(it.get("key"))
            if action == "delete":
                changed = True
                events.append(
                    {
                        "action": "delete",
                        "id": it.get("id"),
                        "name": it.get("name") or "",
                        "old_key": old_full,
                    }
                )
                continue

            ttl = _as_optional_int(it.get("ttl_seconds"))
            if ttl is None:
                created = _as_optional_int(it.get("created_at")) or cur_ts
                ttl = max(60, exp - created) if exp > created else 86400
            if action == "rotate_key":
                new_raw = secrets.token_hex(24)
                it["key"] = new_raw
                it["ttl_seconds"] = ttl
                it["expires_at"] = cur_ts + ttl
                it["last_refreshed_at"] = cur_ts
                changed = True
                events.append(
                    {
                        "action": "rotate_key",
                        "id": it.get("id"),
                        "name": it.get("name") or "",
                        "old_key": old_full,
                        "new_key": _full_key(new_raw),
                        "expires_at": it["expires_at"],
                        "reset_used": True,
                    }
                )
                kept.append(it)
                continue

            # action == "renew_quota": 保持原密钥不变，顺延下一周期并清零已用配额
            it["ttl_seconds"] = ttl
            it["expires_at"] = cur_ts + ttl
            it["last_refreshed_at"] = cur_ts
            changed = True
            events.append(
                {
                    "action": "renew_quota",
                    "id": it.get("id"),
                    "name": it.get("name") or "",
                    "key": old_full,
                    "expires_at": it["expires_at"],
                }
            )
            kept.append(it)

        if changed:
            _TOKENS[:] = kept
            _persist()

    if events:
        _dispatch_lifecycle_events(events)
    return events


def list_all(*, now: float | None = None) -> list[dict[str, Any]]:
    sweep_expired(now=now)
    with _LOCK:
        return [_format_token(it) for it in reversed(_TOKENS)]


def get(token_id: int, *, now: float | None = None) -> dict[str, Any] | None:
    sweep_expired(now=now)
    with _LOCK:
        for it in _TOKENS:
            if it.get("id") == token_id:
                return _format_token(it)
    return None


def create(
    name: str,
    *,
    purpose: object = "",
    ttl_seconds: object = None,
    expires_at: object = None,
    expire_action: object = "delete",
    allow_web_search: bool = True,
    error_cooldown: bool = True,
    max_concurrency: object = None,
    rate_limit_count: object = None,
    rate_limit_window: object = None,
    max_input_tokens: object = None,
    model_mode: object = "all",
    allowed_models: object = None,
    now: float | None = None,
) -> dict[str, Any]:
    load()
    global _NEXT_ID
    clean_name = (name or "").strip() or "friend"
    cur_ts = int(time.time() if now is None else float(now))
    ttl, exp = _resolve_initial_expiry(ttl_seconds, expires_at, now=cur_ts)
    action = normalize_expire_action(expire_action)
    with _LOCK:
        tid = _NEXT_ID
        _NEXT_ID += 1
        item = {
            "id": tid,
            "name": clean_name,
            "purpose": normalize_purpose(purpose),
            "key": secrets.token_hex(24),
            "status": 1,
            "allow_web_search": bool(allow_web_search),
            "error_cooldown": normalize_error_cooldown(error_cooldown, default=True),
            "created_at": cur_ts,
            "ttl_seconds": ttl,
            "expires_at": exp,
            "expire_action": action,
            "last_refreshed_at": None,
            "max_concurrency": _as_optional_limit(max_concurrency),
            "rate_limit_count": _as_optional_limit(rate_limit_count),
            "rate_limit_window": _as_optional_int(rate_limit_window),
            "max_input_tokens": _as_optional_limit(max_input_tokens),
            "model_mode": normalize_model_mode(model_mode),
            "allowed_models": normalize_allowed_models(allowed_models),
        }
        _TOKENS.append(item)
        _persist()
        return _format_token(item)


def update(
    token_id: int,
    *,
    name: object = _UNSET,
    purpose: object = _UNSET,
    ttl_seconds: object = _UNSET,
    expires_at: object = _UNSET,
    expire_action: object = _UNSET,
    allow_web_search: object = _UNSET,
    error_cooldown: object = _UNSET,
    status: object = _UNSET,
    max_concurrency: object = _UNSET,
    rate_limit_count: object = _UNSET,
    rate_limit_window: object = _UNSET,
    max_input_tokens: object = _UNSET,
    model_mode: object = _UNSET,
    allowed_models: object = _UNSET,
    reset_timer: bool = False,
    now: float | None = None,
) -> dict[str, Any] | None:
    """更新密钥备注、用途说明、有效期、到期策略、状态、并发限流或搜索权限。"""
    sweep_expired(now=now)
    cur_ts = int(time.time() if now is None else float(now))
    with _LOCK:
        for it in _TOKENS:
            if it.get("id") != token_id:
                continue
            if name is not _UNSET:
                clean = str(name or "").strip()
                if clean:
                    it["name"] = clean
            if purpose is not _UNSET:
                it["purpose"] = normalize_purpose(purpose)
            if expire_action is not _UNSET:
                it["expire_action"] = normalize_expire_action(expire_action)
            if allow_web_search is not _UNSET and isinstance(allow_web_search, bool):
                it["allow_web_search"] = allow_web_search
            if error_cooldown is not _UNSET:
                it["error_cooldown"] = normalize_error_cooldown(
                    error_cooldown,
                    default=normalize_error_cooldown(it.get("error_cooldown"), default=True),
                )
            if status is not _UNSET and isinstance(status, int) and status in (1, 2):
                it["status"] = status
            if max_concurrency is not _UNSET:
                it["max_concurrency"] = _as_optional_limit(max_concurrency)
            if rate_limit_count is not _UNSET:
                it["rate_limit_count"] = _as_optional_limit(rate_limit_count)
            if rate_limit_window is not _UNSET:
                it["rate_limit_window"] = _as_optional_int(rate_limit_window)
            if max_input_tokens is not _UNSET:
                it["max_input_tokens"] = _as_optional_limit(max_input_tokens)
            if model_mode is not _UNSET:
                it["model_mode"] = normalize_model_mode(model_mode)
            if allowed_models is not _UNSET:
                it["allowed_models"] = normalize_allowed_models(allowed_models)

            old_ttl = _as_optional_int(it.get("ttl_seconds"))
            if ttl_seconds is not _UNSET:
                new_ttl = _as_optional_int(ttl_seconds)
                if new_ttl is None:
                    # 明确切回永久有效
                    it["ttl_seconds"] = None
                    it["expires_at"] = None
                else:
                    it["ttl_seconds"] = new_ttl
                    if expires_at is _UNSET:
                        if reset_timer or old_ttl != new_ttl or not _as_optional_int(it.get("expires_at")):
                            it["expires_at"] = cur_ts + new_ttl
            if expires_at is not _UNSET:
                exp_val = _as_optional_int(expires_at)
                if exp_val is None:
                    it["ttl_seconds"] = None
                    it["expires_at"] = None
                else:
                    it["expires_at"] = exp_val
                    if ttl_seconds is _UNSET and exp_val > cur_ts:
                        it["ttl_seconds"] = max(1, exp_val - cur_ts)
            elif reset_timer:
                cur_ttl = _as_optional_int(it.get("ttl_seconds"))
                if cur_ttl is not None:
                    it["expires_at"] = cur_ts + cur_ttl

            _persist()
            return _format_token(it)
    return None


def rotate_key(
    token_id: int,
    *,
    reset_timer: bool = True,
    reset_used: bool = True,
    now: float | None = None,
) -> dict[str, Any] | None:
    """手动立即刷新生成新的 sk- 密钥，旧密钥立即失效。"""
    sweep_expired(now=now)
    cur_ts = int(time.time() if now is None else float(now))
    events: list[dict[str, Any]] = []
    updated_item: dict[str, Any] | None = None
    with _LOCK:
        for it in _TOKENS:
            if it.get("id") != token_id:
                continue
            old_full = _full_key(it.get("key"))
            new_raw = secrets.token_hex(24)
            it["key"] = new_raw
            it["last_refreshed_at"] = cur_ts
            cur_ttl = _as_optional_int(it.get("ttl_seconds"))
            if reset_timer and cur_ttl is not None:
                it["expires_at"] = cur_ts + cur_ttl
            _persist()
            events.append(
                {
                    "action": "rotate_key",
                    "id": token_id,
                    "old_key": old_full,
                    "new_key": _full_key(new_raw),
                    "reset_used": reset_used,
                }
            )
            updated_item = _format_token(it)
            break
    if events:
        _dispatch_lifecycle_events(events)
    return updated_item


def seed_for_test(
    api_key: str,
    name: str = "test-key",
    status: int = 1,
    *,
    purpose: object = "",
    ttl_seconds: int | None = None,
    expires_at: int | None = None,
    expire_action: str = "delete",
    max_concurrency: int | None = None,
    rate_limit_count: int | None = None,
    rate_limit_window: int | None = None,
    max_input_tokens: int | None = None,
    model_mode: str = "all",
    allowed_models: list[str] | None = None,
    error_cooldown: bool = True,
) -> dict[str, Any]:
    load()
    global _NEXT_ID
    raw = (api_key or "").strip()
    if raw.startswith("sk-"):
        raw = raw[3:]
    cur_ts = int(time.time())
    ttl, exp = _resolve_initial_expiry(ttl_seconds, expires_at, now=cur_ts)
    action = normalize_expire_action(expire_action)
    with _LOCK:
        for it in _TOKENS:
            if it.get("key") == raw:
                it["name"] = name
                it["purpose"] = normalize_purpose(purpose)
                it["status"] = status
                it["ttl_seconds"] = ttl
                it["expires_at"] = exp
                it["expire_action"] = action
                it["max_concurrency"] = _as_optional_limit(max_concurrency)
                it["rate_limit_count"] = _as_optional_limit(rate_limit_count)
                it["rate_limit_window"] = _as_optional_int(rate_limit_window)
                it["max_input_tokens"] = _as_optional_limit(max_input_tokens)
                it["model_mode"] = normalize_model_mode(model_mode)
                it["allowed_models"] = normalize_allowed_models(allowed_models)
                it["error_cooldown"] = normalize_error_cooldown(error_cooldown, default=True)
                _persist()
                return _format_token(it)
        tid = _NEXT_ID
        _NEXT_ID += 1
        item = {
            "id": tid,
            "name": name,
            "purpose": normalize_purpose(purpose),
            "key": raw,
            "status": status,
            "allow_web_search": True,
            "error_cooldown": normalize_error_cooldown(error_cooldown, default=True),
            "created_at": cur_ts,
            "ttl_seconds": ttl,
            "expires_at": exp,
            "expire_action": action,
            "last_refreshed_at": None,
            "max_concurrency": _as_optional_limit(max_concurrency),
            "rate_limit_count": _as_optional_limit(rate_limit_count),
            "rate_limit_window": _as_optional_int(rate_limit_window),
            "max_input_tokens": _as_optional_limit(max_input_tokens),
            "model_mode": normalize_model_mode(model_mode),
            "allowed_models": normalize_allowed_models(allowed_models),
        }
        _TOKENS.append(item)
        _persist()
        return _format_token(item)


def toggle(token_id: int) -> dict[str, Any] | None:
    sweep_expired()
    with _LOCK:
        for it in _TOKENS:
            if it.get("id") == token_id:
                it["status"] = 2 if it.get("status") == 1 else 1
                _persist()
                return _format_token(it)
    return None


def toggle_web_search(token_id: int) -> dict[str, Any] | None:
    sweep_expired()
    with _LOCK:
        for it in _TOKENS:
            if it.get("id") == token_id:
                it["allow_web_search"] = not bool(it.get("allow_web_search", True))
                _persist()
                return _format_token(it)
    return None


def delete(token_id: int) -> bool:
    load()
    deleted_full = ""
    with _LOCK:
        for i, it in enumerate(_TOKENS):
            if it.get("id") == token_id:
                deleted_full = _full_key(it.get("key"))
                _TOKENS.pop(i)
                _persist()
                break
    if deleted_full:
        _dispatch_lifecycle_events([{"action": "delete", "id": token_id, "old_key": deleted_full}])
        return True
    return False


def clear() -> None:
    load()
    global _NEXT_ID
    with _LOCK:
        _TOKENS.clear()
        _NEXT_ID = 1
        _persist()


def verify(api_key: str, *, now: float | None = None) -> dict[str, Any] | None:
    sweep_expired(now=now)
    raw = (api_key or "").strip()
    if not raw:
        return None
    if raw.startswith("sk-"):
        raw = raw[3:]
    with _LOCK:
        for it in _TOKENS:
            if it.get("key") == raw and it.get("status") == 1:
                return _format_token(it)
    return None


def index_active(*, now: float | None = None) -> dict[str, dict[str, str]]:
    sweep_expired(now=now)
    out: dict[str, dict[str, str]] = {}
    with _LOCK:
        for it in _TOKENS:
            if it.get("status") != 1:
                continue
            k = str(it.get("key") or "")
            if not k:
                continue
            full = "sk-" + k
            kid = key_id(full)
            out[kid] = {"name": str(it.get("name") or ""), "key": full}
    return out


def display_index(*, now: float | None = None) -> dict[str, dict[str, Any]]:
    sweep_expired(now=now)
    out: dict[str, dict[str, Any]] = {}
    with _LOCK:
        for it in _TOKENS:
            k = str(it.get("key") or "")
            if not k:
                continue
            kid = key_id("sk-" + k)
            out[kid] = {"name": str(it.get("name") or ""), "deleted": False}
    return out
