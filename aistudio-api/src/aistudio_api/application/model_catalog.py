"""模型目录扩展管理：自定义/灰度模型录入、新模型发现雷达、双向参考模板标星与一站式配置落地。"""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from aistudio_api.config import resolve_config_file, resolve_data_dir
from aistudio_api.infrastructure.utils.common import atomic_write_json, atomic_write_text
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("model_catalog")

_LOCK = threading.Lock()

ALL_TIERS: tuple[str, ...] = (
    "Free",
    "Plus",
    "Pro_Trial",
    "Pro",
    "Ultra",
    "Ultra_20X",
)
DEFAULT_STARRED_MODELS: tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-4-carbon",
)
_NEW_WINDOW_SECONDS = 14 * 86400

_CUSTOM_MODELS_CACHE: tuple[str, dict[str, dict[str, Any]]] | None = None
_TEMPLATES_CACHE: tuple[str, dict[str, Any]] | None = None
_KNOWN_CACHE: tuple[str, dict[str, Any]] | None = None


def invalidate_catalog_caches() -> None:
    global _CUSTOM_MODELS_CACHE, _TEMPLATES_CACHE, _KNOWN_CACHE
    with _LOCK:
        _CUSTOM_MODELS_CACHE = None
        _TEMPLATES_CACHE = None
        _KNOWN_CACHE = None


def _custom_models_path() -> Path:
    return resolve_data_dir() / "custom_models.json"


def _templates_path() -> Path:
    return resolve_data_dir() / "model_templates.json"


def _known_models_path() -> Path:
    return resolve_data_dir() / "known_models.json"


def _normalize_id(model_id: str) -> str:
    return (model_id or "").strip().removeprefix("models/")


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 %s 失败: %s", path.name, exc)
        return {}


# ─── 版本 / 4.x / 5系 自动归类与出场时间提取 ───


def _parse_version_tuple(version_str: str) -> tuple[int, ...]:
    parts: list[int] = []
    for seg in version_str.split("."):
        if seg.isdigit():
            parts.append(int(seg))
    return tuple(parts)


_RESERVED_GROUP_NAMES = {"其他", "other", "__custom__", "自动", "auto"}
_NUMERIC_SERIES_RE = re.compile(r"^(?:major:)?(\d+)\s*系?$", re.IGNORECASE)


def normalize_custom_group_name(name: str | None) -> str:
    """规范化用户自建分组名，纯数字/N系仍归一为 N系。"""
    raw = str(name or "").strip()
    if not raw:
        return ""
    m_num = _NUMERIC_SERIES_RE.fullmatch(raw)
    if m_num:
        return f"{int(m_num.group(1))}系"
    return raw


def classify_model_version(
    model_id: str,
    *,
    override_series: str | None = None,
) -> dict[str, Any]:
    """解析模型代际/自建分组与子版本号，剔除 `-MM-YYYY` / `-YYYY-MM-DD` 日期后缀干扰。"""
    clean = _normalize_id(model_id).lower()
    stripped = re.sub(r"-(?:0[1-9]|1[0-2])-20\d{2}(?=-|$)", "", clean)
    stripped = re.sub(
        r"-20\d{2}(?:-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?)?(?=-|$)",
        "",
        stripped,
    )
    stripped = re.sub(r"-\d{8}(?=-|$)", "", stripped)

    m = re.search(r"-(\d+(?:\.\d+)?)(?:-|$)", stripped)
    extracted_ver = m.group(1) if m else ""

    ov_raw = str(override_series or "").strip()
    ov_numeric = _NUMERIC_SERIES_RE.fullmatch(ov_raw) if ov_raw else None

    if ov_numeric:
        major = str(int(ov_numeric.group(1)))
        version = extracted_ver or major
        major_num = int(major)
        series_key = f"{major}系"
        series_label = f"{major} 系"
        ver_tuple = _parse_version_tuple(version)
        return {
            "version": version,
            "major": major,
            "major_num": major_num,
            "version_sort_key": (1, ver_tuple),
            "series_key": series_key,
            "series_label": series_label,
            "series_sort_key": (1, major_num),
        }

    if ov_raw and ov_raw.lower() in {"其他", "other"}:
        return {
            "version": "其他",
            "major": "其他",
            "major_num": -1,
            "version_sort_key": (0, (0,)),
            "series_key": "其他",
            "series_label": "其他",
            "series_sort_key": (0, -1),
        }

    if ov_raw:
        return {
            "version": ov_raw,
            "major": ov_raw,
            "major_num": -1,
            "version_sort_key": (2, (0,), ov_raw.lower()),
            "series_key": ov_raw,
            "series_label": ov_raw,
            "series_sort_key": (2, ov_raw.lower()),
        }

    if extracted_ver:
        major = extracted_ver.split(".")[0]
        major_num = int(major) if major.isdigit() else 0
        ver_tuple = _parse_version_tuple(extracted_ver)
        return {
            "version": extracted_ver,
            "major": major,
            "major_num": major_num,
            "version_sort_key": (1, ver_tuple),
            "series_key": f"{major}系",
            "series_label": f"{major} 系",
            "series_sort_key": (1, major_num),
        }

    return {
        "version": "其他",
        "major": "其他",
        "major_num": -1,
        "version_sort_key": (0, (0,)),
        "series_key": "其他",
        "series_label": "其他",
        "series_sort_key": (0, -1),
    }


def extract_released_at_from_raw(
    item: list[object],
    model_id: str,
    version_field: str = "",
) -> int | None:
    """从 Google ListModels 原始条目中提取模型官方出场时间戳（Unix 秒）。"""
    # 1. 优先读取 item[38][19]（如 ['1797609600']）
    if len(item) > 38 and isinstance(item[38], list):
        meta38 = item[38]
        if len(meta38) > 19 and isinstance(meta38[19], list):
            for val in meta38[19]:
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 1_000_000_000:
                    return int(val)
                if isinstance(val, str) and val.strip().isdigit() and len(val.strip()) >= 10:
                    return int(val.strip())

    # 2. 回退解析 version 字段里的 YYYY-MM-DD（如 gemini-2.5-pro-preview-tts-2025-05-19）
    from datetime import UTC, datetime

    m_ymd = re.search(r"(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])", f"{version_field} {model_id}")
    if m_ymd:
        try:
            dt = datetime(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)), tzinfo=UTC)
            return int(dt.timestamp())
        except ValueError:
            pass

    # 3. 回退解析 model_id 里的 MM-YYYY（如 -09-2026 / -04-2026）
    m_my = re.search(r"-(0[1-9]|1[0-2])-(20\d{2})(?:-|$)", model_id)
    if m_my:
        try:
            dt = datetime(int(m_my.group(2)), int(m_my.group(1)), 1, tzinfo=UTC)
            return int(dt.timestamp())
        except ValueError:
            pass

    return None


# ─── 自定义/元数据覆盖模型持久化 (data/custom_models.json) ───


def load_custom_models() -> dict[str, dict[str, Any]]:
    path = _custom_models_path()
    path_key = str(path.resolve())
    with _LOCK:
        if _CUSTOM_MODELS_CACHE is not None and _CUSTOM_MODELS_CACHE[0] == path_key:
            return {k: dict(v) for k, v in _CUSTOM_MODELS_CACHE[1].items()}

    raw = _load_json_dict(path)
    raw_items = raw.get("models") if isinstance(raw.get("models"), dict) else raw
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_items, dict):
        for raw_id, entry in raw_items.items():
            if not isinstance(entry, dict):
                continue
            mid = _normalize_id(str(entry.get("id") or raw_id))
            if not mid:
                continue
            out[mid] = {
                "id": mid,
                "displayName": str(entry.get("displayName") or mid).strip() or mid,
                "description": str(entry.get("description") or "").strip(),
                "series_override": str(entry.get("series_override") or "").strip(),
                "released_at": (
                    int(entry["released_at"])
                    if isinstance(entry.get("released_at"), (int, float))
                    and not isinstance(entry.get("released_at"), bool)
                    and int(entry["released_at"]) > 0
                    else None
                ),
                "is_custom_only": bool(entry.get("is_custom_only", True)),
                "created_at": int(entry.get("created_at") or int(time.time())),
            }
    with _LOCK:
        globals()["_CUSTOM_MODELS_CACHE"] = (path_key, {k: dict(v) for k, v in out.items()})
    return out


def _save_custom_models(items: dict[str, dict[str, Any]]) -> None:
    path = _custom_models_path()
    atomic_write_json(path, {"models": items})
    path_key = str(path.resolve())
    with _LOCK:
        globals()["_CUSTOM_MODELS_CACHE"] = (path_key, {k: dict(v) for k, v in items.items()})


def upsert_custom_model(
    model_id: str,
    *,
    display_name: str | None = None,
    description: str | None = None,
    series_override: str | None = None,
    released_at: int | None = None,
    is_custom_only: bool | None = None,
) -> dict[str, Any]:
    clean_id = _normalize_id(model_id)
    if not clean_id:
        raise ValueError("模型 ID 不能为空")
    items = load_custom_models()
    existing = items.get(clean_id)
    now_ts = int(time.time())
    entry: dict[str, Any] = {
        "id": clean_id,
        "displayName": (
            (display_name or "").strip()
            or (existing["displayName"] if existing else clean_id)
        ),
        "description": (
            description.strip()
            if description is not None
            else (existing["description"] if existing else "用户自定义接入模型")
        ),
        "series_override": (
            series_override.strip()
            if series_override is not None
            else (existing["series_override"] if existing else "")
        ),
        "released_at": (
            int(released_at)
            if released_at is not None and int(released_at) > 0
            else (
                existing["released_at"]
                if existing and existing.get("released_at")
                else (now_ts if (is_custom_only is not False) else None)
            )
        ),
        "is_custom_only": (
            bool(is_custom_only)
            if is_custom_only is not None
            else (existing["is_custom_only"] if existing else True)
        ),
        "created_at": existing["created_at"] if existing else now_ts,
    }
    items[clean_id] = entry
    _save_custom_models(items)
    return dict(entry)


def delete_custom_model(model_id: str) -> bool:
    clean_id = _normalize_id(model_id)
    items = load_custom_models()
    if clean_id not in items:
        return False
    items.pop(clean_id, None)
    _save_custom_models(items)
    return True


def custom_entry_to_discovered(entry: dict[str, Any]) -> dict[str, object]:
    mid = _normalize_id(str(entry.get("id") or ""))
    series_override = str(entry.get("series_override") or "").strip()
    ver_info = classify_model_version(mid, override_series=series_override or None)
    return {
        "id": mid,
        "name": f"models/{mid}",
        "version": ver_info["version"] if ver_info["version"] != "其他" else "001",
        "displayName": str(entry.get("displayName") or mid),
        "description": str(entry.get("description") or "自定义接入模型"),
        "category": (
            "image"
            if ("image" in mid.lower() or "imagen" in mid.lower())
            else ("flash" if ("flash" in mid.lower() or "lite" in mid.lower()) else "flagship")
        ),
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "supportedGenerationMethods": ["generateContent", "countTokens", "createCachedContent"],
        "temperature": 1.0,
        "topP": 0.95,
        "topK": 64,
        "aliases": [],
        "voices": [],
        "capabilities": ["chat_model", "thinking", "thinking_level", "google_search"],
        "capabilityCodes": [1, 12, 25, 52],
        "defaultThinkingLevel": 3,
        "thinkingLevels": [1, 2, 3, 5],
        "paid": False,
        "accessModes": [],
        "trialBlocked": False,
        "releasedAt": entry.get("released_at"),
        "seriesOverride": series_override,
        "isCustom": True,
        "is_image_model": "image" in mid.lower() or "imagen" in mid.lower(),
        "is_video_model": "veo" in mid.lower(),
        "is_audio_model": "tts" in mid.lower() or "lyria" in mid.lower(),
    }


def merge_upstream_with_custom(upstream_models: list[dict[str, object]]) -> list[dict[str, object]]:
    """合并上游发现的模型与用户自定义/覆盖元数据，按出场时间及原始列表保留完整集合。"""
    customs = load_custom_models()
    merged: list[dict[str, object]] = []
    seen_low: set[str] = set()
    for raw in upstream_models:
        item = dict(raw)
        mid = _normalize_id(str(item.get("id") or item.get("name") or ""))
        if not mid:
            continue
        seen_low.add(mid.lower())
        ov = customs.get(mid)
        if ov is not None:
            if ov.get("displayName") and ov["displayName"] != mid:
                item["displayName"] = ov["displayName"]
            if ov.get("series_override"):
                item["seriesOverride"] = ov["series_override"]
            if ov.get("released_at"):
                item["releasedAt"] = ov["released_at"]
            item["hasOverride"] = True
        merged.append(item)

    for mid, entry in customs.items():
        if mid.lower() in seen_low:
            continue
        if entry.get("is_custom_only", True):
            merged.append(custom_entry_to_discovered(entry))
            seen_low.add(mid.lower())
    return merged


# ─── 双向可标星模板 & 自建分组 (data/model_templates.json) ───


def _load_templates_payload() -> dict[str, Any]:
    path = _templates_path()
    path_key = str(path.resolve())
    with _LOCK:
        if _TEMPLATES_CACHE is not None and _TEMPLATES_CACHE[0] == path_key:
            return {
                "initialized": True,
                "starred": list(_TEMPLATES_CACHE[1].get("starred") or []),
                "custom_groups": list(_TEMPLATES_CACHE[1].get("custom_groups") or []),
            }

    if not path.is_file():
        initial: dict[str, Any] = {
            "initialized": True,
            "starred": list(DEFAULT_STARRED_MODELS),
            "custom_groups": [],
        }
        try:
            atomic_write_json(path, initial)
        except Exception as exc:  # noqa: BLE001
            logger.debug("初始化 model_templates.json 失败: %s", exc)
        with _LOCK:
            globals()["_TEMPLATES_CACHE"] = (path_key, initial)
        return {
            "initialized": True,
            "starred": list(initial["starred"]),
            "custom_groups": [],
        }

    data = _load_json_dict(path)
    raw_starred = data.get("starred")
    starred: list[str] = []
    seen_s: set[str] = set()
    if isinstance(raw_starred, list):
        for s in raw_starred:
            mid = _normalize_id(str(s or ""))
            if mid and mid.lower() not in seen_s:
                seen_s.add(mid.lower())
                starred.append(mid)
    raw_groups = data.get("custom_groups")
    groups: list[str] = []
    seen_g: set[str] = set()
    if isinstance(raw_groups, list):
        for g in raw_groups:
            gn = normalize_custom_group_name(str(g or ""))
            if gn and gn.lower() not in _RESERVED_GROUP_NAMES and gn.lower() not in seen_g:
                seen_g.add(gn.lower())
                groups.append(gn)
    payload: dict[str, Any] = {"initialized": True, "starred": starred, "custom_groups": groups}
    with _LOCK:
        globals()["_TEMPLATES_CACHE"] = (path_key, payload)
    return {
        "initialized": True,
        "starred": list(starred),
        "custom_groups": list(groups),
    }


def _save_templates_payload(starred: list[str], custom_groups: list[str]) -> dict[str, Any]:
    path = _templates_path()
    payload: dict[str, Any] = {
        "initialized": True,
        "starred": list(starred),
        "custom_groups": list(custom_groups),
    }
    atomic_write_json(path, payload)
    path_key = str(path.resolve())
    with _LOCK:
        globals()["_TEMPLATES_CACHE"] = (path_key, payload)
    return payload


def load_starred_models() -> list[str]:
    return list(_load_templates_payload()["starred"])


def set_starred(model_id: str, starred: bool) -> list[str]:
    """设置或取消某个模型作为参考模板的标星（对内置与后加模型一律有效且可逆）。"""
    clean_id = _normalize_id(model_id)
    if not clean_id:
        raise ValueError("模型 ID 不能为空")
    state = _load_templates_payload()
    filtered = [m for m in state["starred"] if m.lower() != clean_id.lower()]
    if starred:
        filtered.append(clean_id)
    _save_templates_payload(filtered, state["custom_groups"])
    return list(filtered)


def load_custom_groups() -> list[str]:
    return list(_load_templates_payload()["custom_groups"])


def add_custom_group(name: str) -> list[str]:
    """新建自定义模型分组（支持任意命名，如 生图、主力、TTS、10系）。"""
    gn = normalize_custom_group_name(name)
    if not gn:
        raise ValueError("分组名称不能为空")
    if len(gn) > 32:
        raise ValueError("分组名称最多 32 个字符")
    if gn.lower() in _RESERVED_GROUP_NAMES:
        raise ValueError(f"「{gn}」为保留名称，请换一个分组名")
    state = _load_templates_payload()
    groups = list(state["custom_groups"])
    if not any(existing.lower() == gn.lower() for existing in groups):
        groups.append(gn)
        _save_templates_payload(state["starred"], groups)
    return groups


def remove_custom_group(name: str) -> list[str]:
    """删除自定义分组，并将归属该分组的模型重置为自动识别代际。"""
    gn = normalize_custom_group_name(name)
    if not gn:
        raise ValueError("分组名称不能为空")
    state = _load_templates_payload()
    groups = [g for g in state["custom_groups"] if g.lower() != gn.lower()]
    if len(groups) == len(state["custom_groups"]):
        return groups
    _save_templates_payload(state["starred"], groups)

    items = load_custom_models()
    changed = False
    for entry in items.values():
        cur_ov = normalize_custom_group_name(str(entry.get("series_override") or ""))
        if cur_ov.lower() == gn.lower():
            entry["series_override"] = ""
            changed = True
    if changed:
        _save_custom_models(items)
    return groups


# ─── 新模型雷达比对 (data/known_models.json) ───


def _load_known_state() -> dict[str, Any]:
    path = _known_models_path()
    path_key = str(path.resolve())
    with _LOCK:
        if _KNOWN_CACHE is not None and _KNOWN_CACHE[0] == path_key:
            return {
                "initialized": bool(_KNOWN_CACHE[1].get("initialized")),
                "known_ids": list(_KNOWN_CACHE[1].get("known_ids") or []),
                "dismissed_ids": list(_KNOWN_CACHE[1].get("dismissed_ids") or []),
            }
    if not path.is_file():
        return {"initialized": False, "known_ids": [], "dismissed_ids": []}
    data = _load_json_dict(path)
    state = {
        "initialized": bool(data.get("initialized", True)),
        "known_ids": [str(x) for x in (data.get("known_ids") or []) if str(x).strip()],
        "dismissed_ids": [str(x) for x in (data.get("dismissed_ids") or []) if str(x).strip()],
    }
    with _LOCK:
        globals()["_KNOWN_CACHE"] = (path_key, state)
    return state


def _save_known_state(state: dict[str, Any]) -> None:
    path = _known_models_path()
    atomic_write_json(path, state)
    path_key = str(path.resolve())
    with _LOCK:
        globals()["_KNOWN_CACHE"] = (path_key, state)


def inspect_new_models(discovered: list[dict[str, object]]) -> set[str]:
    """比对当前发现模型，返回尚未确认的新模型 ID 集合。"""
    state = _load_known_state()
    now_ts = time.time()
    if not state["initialized"]:
        # 首次建立基线：超过 14 天的老模型直接记为已知，近 14 天刚出场的新模型保留待提示
        known_init: list[str] = []
        for item in discovered:
            mid = _normalize_id(str(item.get("id") or item.get("name") or ""))
            if not mid:
                continue
            rel = item.get("releasedAt")
            is_recent = (
                isinstance(rel, (int, float))
                and not isinstance(rel, bool)
                and (now_ts - float(rel)) <= _NEW_WINDOW_SECONDS
            )
            if not is_recent:
                known_init.append(mid)
        state = {"initialized": True, "known_ids": sorted(set(known_init)), "dismissed_ids": []}
        try:
            _save_known_state(state)
        except Exception:
            pass

    known_low = {x.lower() for x in state["known_ids"]} | {x.lower() for x in state["dismissed_ids"]}
    customs_low = {k.lower() for k in load_custom_models()}
    new_ids: set[str] = set()
    for item in discovered:
        mid = _normalize_id(str(item.get("id") or item.get("name") or ""))
        if not mid:
            continue
        if mid.lower() in customs_low:
            continue
        if mid.lower() not in known_low:
            new_ids.add(mid)
    return new_ids


def acknowledge_models(model_ids: list[str]) -> list[str]:
    state = _load_known_state()
    if not state["initialized"]:
        state["initialized"] = True
    known = list(state["known_ids"])
    seen = {x.lower() for x in known}
    for raw in model_ids:
        mid = _normalize_id(raw)
        if mid and mid.lower() not in seen:
            seen.add(mid.lower())
            known.append(mid)
    state["known_ids"] = sorted(known)
    _save_known_state(state)
    return list(state["known_ids"])


# ─── 实时画像计算与参考模板匹配 ───


def _rule_matches_model(rule_cfg: dict[str, Any], clean_m: str) -> bool:
    contains = [str(c).lower() for c in (rule_cfg.get("contains") or []) if isinstance(c, str)]
    prefixes = [str(p).lower() for p in (rule_cfg.get("prefixes") or []) if isinstance(p, str)]
    exact = [_normalize_id(str(e)).lower() for e in (rule_cfg.get("exact") or []) if isinstance(e, str)]
    return bool(
        (exact and clean_m in exact)
        or any(clean_m.startswith(p) for p in prefixes)
        or any(c in clean_m for c in contains)
    )


def find_matched_quota_rules(
    model_id: str, config_path: str | os.PathLike[str] | None = None
) -> dict[str, str | None]:
    """返回该模型在每个层级当前命中的 tier_quotas 规则键名（未命中具体规则则为 None，走兜底）。"""
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_tier_quotas,
    )

    clean_m = _normalize_id(model_id).lower()
    quotas = get_configured_tier_quotas(config_path)
    matched: dict[str, str | None] = {}
    for tier in ALL_TIERS:
        tier_rules = quotas.get(tier)
        found_key: str | None = None
        if isinstance(tier_rules, dict):
            for rkey, rval in tier_rules.items():
                if rkey in ("default_limit", "default_token_limit") or not isinstance(rval, dict):
                    continue
                raw_match = rval.get("match")
                if isinstance(raw_match, dict) and _rule_matches_model(raw_match, clean_m):
                    found_key = str(rkey)
                    break
        matched[tier] = found_key
    return matched


def find_matched_paid_rule(
    model_id: str, config_path: str | os.PathLike[str] | None = None
) -> str | None:
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_paid_model_rules,
    )

    clean_m = _normalize_id(model_id).lower()
    rules = get_configured_paid_model_rules(config_path)
    for rkey, rcfg in rules.items():
        if isinstance(rcfg, dict) and _rule_matches_model(rcfg, clean_m):
            return str(rkey)
    return None


def is_model_explicitly_configured(
    model_id: str, config_path: str | os.PathLike[str] | None = None
) -> bool:
    """判断模型是否在 config.yaml 里有独立规则/覆盖/关键词命中，或者为用户手工添加。"""
    clean_id = _normalize_id(model_id)
    if clean_id in load_custom_models():
        return True
    matched = find_matched_quota_rules(clean_id, config_path=config_path)
    if any(v is not None for v in matched.values()):
        return True
    from aistudio_api.infrastructure.gateway.model_defaults import (
        get_configured_tier_quotas,
    )

    quotas = get_configured_tier_quotas(config_path)
    ov = quotas.get("overrides")
    if isinstance(ov, dict) and any(_normalize_id(str(k)).lower() == clean_id.lower() for k in ov):
        return True
    return False


def build_model_profile(
    model_id: str,
    *,
    discovered_item: dict[str, object] | None = None,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """实时计算任意模型（含内置与后加入模型）的完整生效配置画像。"""
    from aistudio_api.application import model_filter, thinking_settings
    from aistudio_api.infrastructure.gateway.model_defaults import (
        resolve_model_defaults,
        resolve_tier_quota_limits,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    clean_id = _normalize_id(model_id)
    if discovered_item is None:
        raw_info = model_discovery.get_cached_model_info(clean_id)
        discovered_item = dict(raw_info) if raw_info else None

    custom_map = load_custom_models()
    custom_entry = custom_map.get(clean_id)
    series_override = (
        str(custom_entry.get("series_override") or "")
        if custom_entry
        else str((discovered_item or {}).get("seriesOverride") or "")
    )
    series_info = classify_model_version(clean_id, override_series=series_override or None)

    access_tiers = [
        tier for tier in ALL_TIERS if model_discovery.is_model_allowed_for_tier(clean_id, tier)
    ]
    quotas: dict[str, dict[str, Any]] = {}
    matched_rules = find_matched_quota_rules(clean_id, config_path=config_path)
    for tier in ALL_TIERS:
        lim = resolve_tier_quota_limits(tier, clean_id, config_path=config_path)
        quotas[tier] = {
            "daily_limit": lim.daily_limit,
            "daily_token_limit": lim.daily_token_limit,
            "rule_key": matched_rules.get(tier),
        }

    t_cfg = thinking_settings.load()
    explicit_thinking = ""
    for k, v in (t_cfg.get("models") or {}).items():
        if _normalize_id(str(k)).lower() == clean_id.lower():
            explicit_thinking = str(v)
            break

    md = resolve_model_defaults(clean_id, config_path=config_path)
    starred_low = {m.lower() for m in load_starred_models()}
    rel_at = (
        custom_entry.get("released_at")
        if custom_entry and custom_entry.get("released_at")
        else (discovered_item or {}).get("releasedAt")
    )

    return {
        "id": clean_id,
        "displayName": str(
            (custom_entry or {}).get("displayName")
            or (discovered_item or {}).get("displayName")
            or clean_id
        ),
        "description": str(
            (custom_entry or {}).get("description")
            or (discovered_item or {}).get("description")
            or ""
        ),
        "released_at": rel_at,
        "version": series_info["version"],
        "major_series": series_info["series_key"],
        "series_label": series_info["series_label"],
        "series_override": series_override,
        "trial_blocked": bool((discovered_item or {}).get("trialBlocked")),
        "access_tiers": access_tiers,
        "paid_rule_key": find_matched_paid_rule(clean_id, config_path=config_path),
        "quotas": quotas,
        "thinking_level": explicit_thinking,
        "thinking_default": str(t_cfg.get("default") or "low"),
        "drop_unsupported_params": md.drop_unsupported_params,
        "disable_safety_settings": md.disable_safety_settings,
        "in_whitelist": model_filter.is_allowed(clean_id),
        "is_starred": clean_id.lower() in starred_low,
        "is_custom": custom_entry is not None,
        "is_custom_only": bool(custom_entry and custom_entry.get("is_custom_only", True)),
        "is_configured": is_model_explicitly_configured(clean_id, config_path=config_path),
    }


def list_reference_candidates(
    discovered: list[dict[str, object]],
    *,
    exclude_id: str | None = None,
    config_path: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """构造实时动态「参考模型/模板」候选列表：标星模型置顶，其后按出场时间倒序排布所有已配置模型。"""
    starred = load_starred_models()
    starred_low = {m.lower() for m in starred}
    starred_rank = {m.lower(): idx for idx, m in enumerate(starred)}
    ex_low = _normalize_id(exclude_id or "").lower()

    by_low: dict[str, dict[str, object]] = {}
    for item in discovered:
        mid = _normalize_id(str(item.get("id") or item.get("name") or ""))
        if mid and mid.lower() != ex_low:
            by_low[mid.lower()] = item

    # 确保所有用户标星过的模型也在候选池内（即使临时未在 discovery 缓存里）
    for s_id in starred:
        if s_id.lower() != ex_low and s_id.lower() not in by_low:
            by_low[s_id.lower()] = {"id": s_id, "displayName": s_id}

    candidates: list[dict[str, Any]] = []
    for low_id, item in by_low.items():
        mid = _normalize_id(str(item.get("id") or item.get("name") or ""))
        is_star = low_id in starred_low
        is_conf = is_model_explicitly_configured(mid, config_path=config_path)
        if not is_star and not is_conf:
            continue
        custom_entry = load_custom_models().get(mid)
        ov_series = str((custom_entry or {}).get("series_override") or item.get("seriesOverride") or "")
        sinfo = classify_model_version(mid, override_series=ov_series or None)
        rel = (
            custom_entry.get("released_at")
            if custom_entry and custom_entry.get("released_at")
            else item.get("releasedAt")
        )
        rel_int = int(rel) if isinstance(rel, (int, float)) and not isinstance(rel, bool) else 0
        from aistudio_api.infrastructure.gateway.model_defaults import resolve_tier_quota_limits
        from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

        free_lim = resolve_tier_quota_limits("Free", mid, config_path=config_path)
        pro_trial_lim = resolve_tier_quota_limits("Pro_Trial", mid, config_path=config_path)
        pro_lim = resolve_tier_quota_limits("Pro", mid, config_path=config_path)
        ultra_lim = resolve_tier_quota_limits("Ultra", mid, config_path=config_path)

        def _fmt_tier(tier_key: str, label: str, daily_limit: int) -> str:
            if not model_discovery.is_model_allowed_for_tier(mid, tier_key):
                return f"{label}:×"
            return f"{label}:{daily_limit}"

        summary = " · ".join(
            [
                _fmt_tier("Free", "Free", free_lim.daily_limit),
                _fmt_tier("Pro_Trial", "Pro试用", pro_trial_lim.daily_limit),
                _fmt_tier("Pro", "Pro", pro_lim.daily_limit),
                _fmt_tier("Ultra", "Ultra", ultra_lim.daily_limit),
            ]
        )
        candidates.append(
            {
                "id": mid,
                "displayName": str((custom_entry or {}).get("displayName") or item.get("displayName") or mid),
                "is_starred": is_star,
                "is_custom": custom_entry is not None,
                "released_at": rel if rel_int > 0 else None,
                "major_series": sinfo["series_key"],
                "series_label": sinfo["series_label"],
                "summary": summary,
                "_sort_key": (
                    0 if is_star else 1,
                    starred_rank.get(low_id, 999999) if is_star else -rel_int,
                    -rel_int,
                    mid,
                ),
            }
        )
    candidates.sort(key=lambda c: c["_sort_key"])
    for c in candidates:
        c.pop("_sort_key", None)
    return candidates


def suggest_default_reference(
    model_id: str,
    discovered: list[dict[str, object]],
    *,
    config_path: str | os.PathLike[str] | None = None,
) -> str | None:
    """为未单独配置的新模型智能推荐最优参考模型（优先当前已标星同代际/同系列模型）。"""
    clean_id = _normalize_id(model_id)
    custom_entry = load_custom_models().get(clean_id)
    sinfo = classify_model_version(
        clean_id,
        override_series=(custom_entry or {}).get("series_override") or None,
    )
    target_major = sinfo["major"]
    low = clean_id.lower()
    keywords = [kw for kw in ("hydrogen", "helium", "neon", "argon", "carbon", "image", "imagen", "veo", "flash", "pro") if kw in low]

    candidates = list_reference_candidates(discovered, exclude_id=clean_id, config_path=config_path)
    best_id: str | None = None
    best_score = -1
    for idx, c in enumerate(candidates):
        cid = c["id"]
        clow = cid.lower()
        score = 0
        if c["is_starred"]:
            score += 100
        if c["major_series"] == sinfo["series_key"] and target_major != "其他":
            score += 40
        if any(kw in clow for kw in keywords):
            score += 25
        # 同优先下更靠前的更优
        score_full = score * 1000 - idx
        if score_full > best_score and score >= 100:
            best_score = score_full
            best_id = cid
    return best_id


# ─── 一站式接入/编辑写回 (config.yaml + model_filter + thinking + templates) ───


def _safe_rule_slug(model_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", model_id.strip().lower()).strip("_")
    return f"model_{slug or 'custom'}"


def _ordered_insert_before_broad_quota_rules(
    tier_dict: dict[str, Any], rule_key: str, rule_body: dict[str, Any]
) -> dict[str, Any]:
    """将精确模型规则插入到 flash/pro/default_limit 等泛匹配之前，防止被截胡。"""
    broad_keys = {"flash_models", "pro_models", "image_models", "video_models", "default_limit", "default_token_limit"}
    items = [(k, v) for k, v in tier_dict.items() if k != rule_key]
    out: dict[str, Any] = {}
    inserted = False
    for k, v in items:
        if not inserted and (k in broad_keys or not (isinstance(v, dict) and isinstance(v.get("match"), dict) and v["match"].get("exact"))):
            out[rule_key] = rule_body
            inserted = True
        out[k] = v
    if not inserted:
        out[rule_key] = rule_body
    return out


def _clean_exact_from_rule(rule_obj: Any, target_low: str) -> None:
    if not isinstance(rule_obj, dict):
        return
    exact = rule_obj.get("exact")
    if isinstance(exact, list):
        rule_obj["exact"] = [x for x in exact if _normalize_id(str(x)).lower() != target_low]


def apply_model_onboarding(
    payload: dict[str, Any],
    *,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """一站式落地新模型或已有模型的自定义接入配置（权限、6层级配额、白名单、分类、思考、标星）。"""
    from aistudio_api.application import model_filter, thinking_settings
    from aistudio_api.infrastructure.account.cookie_parser import normalize_benefit_tier
    from aistudio_api.infrastructure.gateway.model_defaults import (
        _default_config,
        invalidate_config_cache,
        validate_config_sections,
    )
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    model_id = _normalize_id(str(payload.get("model_id") or payload.get("id") or ""))
    if not model_id:
        raise ValueError("模型 ID 不能为空")
    target_low = model_id.lower()

    # 1. 元数据覆盖 / 手工模型持久化 (custom_models.json)
    is_custom = bool(payload.get("is_custom", False))
    series_override = payload.get("series_override")
    released_at = payload.get("released_at")
    display_name = payload.get("display_name")
    description = payload.get("description")
    known_upstream_ids = {
        _normalize_id(str(m.get("id") or m.get("name") or "")).lower()
        for m in (model_discovery._cached_models or [])
    }
    in_upstream = target_low in known_upstream_ids
    has_meta_override = bool(
        (series_override and str(series_override).strip())
        or (released_at and int(released_at) > 0)
        or (display_name and str(display_name).strip() and str(display_name).strip() != model_id)
    )
    if (is_custom and not in_upstream) or has_meta_override or model_id in load_custom_models():
        upsert_custom_model(
            model_id,
            display_name=str(display_name) if display_name is not None else None,
            description=str(description) if description is not None else None,
            series_override=str(series_override) if series_override is not None else "",
            released_at=int(released_at) if released_at else None,
            is_custom_only=not in_upstream,
        )
    if series_override and str(series_override).strip():
        gn = normalize_custom_group_name(str(series_override))
        if gn and gn.lower() not in _RESERVED_GROUP_NAMES and not _NUMERIC_SERIES_RE.fullmatch(gn):
            add_custom_group(gn)

    # 2. 更新 config.yaml 中的 paid_model_rules & tier_quotas
    cfg_path = resolve_config_file(config_path)
    if cfg_path.is_file():
        parsed = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    else:
        parsed = _default_config()
    if not isinstance(parsed, dict):
        parsed = _default_config()

    def_cfg = _default_config()
    raw_paid = parsed.get("paid_model_rules")
    paid_rules: dict[str, Any] = dict(raw_paid) if isinstance(raw_paid, dict) else dict(def_cfg["paid_model_rules"])  # type: ignore[arg-type]

    access_tiers_raw = payload.get("access_tiers")
    if isinstance(access_tiers_raw, list) and access_tiers_raw:
        access_tiers = [normalize_benefit_tier(str(t)) for t in access_tiers_raw if str(t).strip()]
    else:
        access_tiers = list(ALL_TIERS)

    # 移除此前由我们生成的同名精确规则
    auto_paid_key = f"custom_{_safe_rule_slug(model_id)}"
    paid_rules.pop(auto_paid_key, None)
    for rk in list(paid_rules.keys()):
        if isinstance(paid_rules[rk], dict):
            _clean_exact_from_rule(paid_rules[rk], target_low)

    paid_mode = str(payload.get("mode") or "copy").strip().lower()
    ref_model = _normalize_id(str(payload.get("reference_model") or ""))

    if paid_mode == "merge_group" and ref_model:
        ref_paid_key = find_matched_paid_rule(ref_model, config_path=cfg_path)
        if ref_paid_key and isinstance(paid_rules.get(ref_paid_key), dict):
            ref_tiers_norm = [normalize_benefit_tier(str(t)) for t in (paid_rules[ref_paid_key].get("required_tiers") or [])]
            if set(t.lower() for t in ref_tiers_norm) == set(t.lower() for t in access_tiers):
                ex_list = list(paid_rules[ref_paid_key].get("exact") or [])
                if not any(_normalize_id(str(x)).lower() == target_low for x in ex_list):
                    ex_list.append(model_id)
                paid_rules[ref_paid_key]["exact"] = ex_list
            else:
                paid_rules = {auto_paid_key: {"exact": [model_id], "required_tiers": access_tiers}, **paid_rules}
        else:
            paid_rules = {auto_paid_key: {"exact": [model_id], "required_tiers": access_tiers}, **paid_rules}
    else:
        # 若与默认自由规则不完全一致（或为了显式覆盖宽泛规则如 pro/image），置顶写入 exact 规则
        broad_hit = False
        for rk, rval in paid_rules.items():
            if isinstance(rval, dict) and _rule_matches_model(rval, target_low):
                broad_hit = True
                break
        if len(access_tiers) < len(ALL_TIERS) or broad_hit or bool(
            (disc_info := model_discovery.get_cached_model_info(model_id))
            and isinstance(disc_info.get("accessModes"), list)
            and any(m in (3, 4) for m in disc_info["accessModes"])
        ):
            paid_rules = {auto_paid_key: {"exact": [model_id], "required_tiers": access_tiers}, **paid_rules}

    parsed["paid_model_rules"] = paid_rules

    raw_quotas = parsed.get("tier_quotas")
    tier_quotas: dict[str, Any] = dict(raw_quotas) if isinstance(raw_quotas, dict) else dict(def_cfg["tier_quotas"])  # type: ignore[arg-type]
    submitted_quotas = payload.get("quotas") if isinstance(payload.get("quotas"), dict) else {}
    quota_rule_key = f"{_safe_rule_slug(model_id)}_models"

    ref_matched_rules = find_matched_quota_rules(ref_model, config_path=cfg_path) if (paid_mode == "merge_group" and ref_model) else {}

    for tier in ALL_TIERS:
        q_cfg = submitted_quotas.get(tier)
        if not isinstance(q_cfg, dict):
            continue
        daily_raw = q_cfg.get("daily_limit")
        if daily_raw is None or isinstance(daily_raw, bool):
            continue
        daily_limit = max(1, int(daily_raw))
        tok_raw = q_cfg.get("daily_token_limit")
        daily_token_limit = (
            max(1, int(tok_raw))
            if tok_raw is not None and not isinstance(tok_raw, bool) and str(tok_raw).strip() != ""
            else None
        )

        raw_tier_block = tier_quotas.get(tier)
        if not isinstance(raw_tier_block, dict):
            # 若旧 config 缺少 Pro_Trial 等层级段，从模板复制一份基准框架
            base_tpl = def_cfg["tier_quotas"].get(tier) or def_cfg["tier_quotas"].get("Pro") or {"default_limit": 50}  # type: ignore[union-attr]
            raw_tier_block = yaml.safe_load(yaml.dump(base_tpl)) if isinstance(base_tpl, dict) else {"default_limit": 50}
        tier_block: dict[str, Any] = dict(raw_tier_block)

        # 清理旧同名 rule 或先前 exact 引用
        tier_block.pop(quota_rule_key, None)
        for rk, rv in tier_block.items():
            if isinstance(rv, dict) and isinstance(rv.get("match"), dict):
                _clean_exact_from_rule(rv["match"], target_low)

        merged_done = False
        ref_rk = ref_matched_rules.get(tier)
        if paid_mode == "merge_group" and ref_rk and isinstance(tier_block.get(ref_rk), dict):
            ref_rule_obj = tier_block[ref_rk]
            ref_daily = ref_rule_obj.get("daily_limit")
            ref_tok = ref_rule_obj.get("daily_token_limit")
            if ref_daily == daily_limit and ref_tok == daily_token_limit:
                match_obj = dict(ref_rule_obj.get("match") or {})
                ex_list = list(match_obj.get("exact") or [])
                if not any(_normalize_id(str(x)).lower() == target_low for x in ex_list):
                    ex_list.append(model_id)
                match_obj["exact"] = ex_list
                ref_rule_obj["match"] = match_obj
                merged_done = True

        if not merged_done:
            rule_body: dict[str, Any] = {
                "match": {"exact": [model_id]},
                "daily_limit": daily_limit,
            }
            if daily_token_limit is not None:
                rule_body["daily_token_limit"] = daily_token_limit
            tier_block = _ordered_insert_before_broad_quota_rules(tier_block, quota_rule_key, rule_body)

        tier_quotas[tier] = tier_block

    parsed["tier_quotas"] = tier_quotas
    validate_config_sections(parsed)
    atomic_write_text(
        cfg_path,
        yaml.dump(parsed, allow_unicode=True, sort_keys=False),
        mode=0o600,
    )
    invalidate_config_cache()

    # 3. 思考强度 (可选覆盖)
    if "thinking_level" in payload:
        t_raw = str(payload.get("thinking_level") or "").strip().lower()
        t_cfg = thinking_settings.load()
        t_models = dict(t_cfg.get("models") or {})
        for k in list(t_models.keys()):
            if _normalize_id(k).lower() == target_low:
                t_models.pop(k, None)
        if t_raw in thinking_settings.LEVELS:
            t_models[model_id] = t_raw
        thinking_settings.save({"default": t_cfg.get("default", "low"), "models": t_models})

    # 4. OpenAI 白名单同步
    if payload.get("add_to_whitelist") is True:
        mf_cfg = model_filter.load()
        if mf_cfg["mode"] == "explicit":
            cur_models = list(mf_cfg.get("models") or [])
            if not any(_normalize_id(m).lower() == target_low for m in cur_models):
                cur_models.append(model_id)
                mf_cfg["models"] = cur_models
                model_filter.save(mf_cfg)
        elif mf_cfg["mode"] == "versions":
            sinfo = classify_model_version(
                model_id,
                override_series=str(series_override) if series_override else None,
            )
            cur_vers = list(mf_cfg.get("versions") or [])
            if sinfo["series_key"] not in cur_vers and sinfo["version"] not in cur_vers:
                target_v = sinfo["series_key"] if sinfo["major"] != "其他" else "其他"
                cur_vers.append(target_v)
                mf_cfg["versions"] = cur_vers
                model_filter.save(mf_cfg)
    elif payload.get("add_to_whitelist") is False:
        mf_cfg = model_filter.load()
        if mf_cfg["mode"] == "explicit":
            cur_models = [m for m in (mf_cfg.get("models") or []) if _normalize_id(m).lower() != target_low]
            mf_cfg["models"] = cur_models
            model_filter.save(mf_cfg)

    # 5. 标星 & 确认已读
    if "starred" in payload and payload.get("starred") is not None:
        set_starred(model_id, bool(payload.get("starred")))
    acknowledge_models([model_id])

    return build_model_profile(model_id, config_path=cfg_path)
