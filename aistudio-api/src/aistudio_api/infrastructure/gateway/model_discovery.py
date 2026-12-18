"""动态模型发现与元数据获取服务。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aistudio_api.infrastructure.gateway.session import GatewaySession

from aistudio_api.infrastructure.account.cookie_parser import (
    build_makersuite_headers,
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("model_discovery")


# ListModels field 65 (index 64) 主能力码语义映射
MODEL_CAPABILITY_NAMES: dict[int, str] = {
    1: "chat_model",
    9: "code_execution",
    10: "function_declarations",
    12: "google_search",
    13: "url_context",
    20: "video_route",
    21: "image_route",
    25: "thinking",
    26: "live_route",
    35: "thinking_budget",
    37: "speech_route",
    43: "media_resolution",
    46: "speech_translation",
    47: "aspect_ratio",
    48: "code_assistant",
    49: "output_resolution",
    52: "thinking_level",
    53: "music_route",
    54: "image_search",
    58: "google_maps",
    59: "interaction_route",
    67: "tts_voices",
    85: "speech_metadata",
    91: "output_continuation",
}


def _extract_int_list(raw: object) -> list[int]:
    if not isinstance(raw, list):
        return []
    res: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            res.append(item)
        elif isinstance(item, float) and item.is_integer():
            res.append(int(item))
    return res


def _extract_model_aliases(raw: object) -> list[str]:
    if not isinstance(raw, list) or not raw:
        return []
    if isinstance(raw[0], str):
        return [
            s.removeprefix("models/") for s in raw if isinstance(s, str) and s.strip()
        ]
    aliases: list[str] = []
    for item in raw:
        if (
            isinstance(item, list)
            and item
            and isinstance(item[0], str)
            and item[0].strip()
        ):
            aliases.append(item[0].removeprefix("models/"))
    return aliases


# 本地保底默认模型列表（当网络未就绪或未配置账号时使用）
_FALLBACK_MODELS = [
    {
        "id": "gemini-3.8-flash",
        "displayName": "Gemini 3.8 Flash",
        "description": "Latest Gemini 3.8 Flash model",
    },
    {
        "id": "gemini-3.7-flash",
        "displayName": "Gemini 3.7 Flash",
        "description": "Gemini 3.7 Flash default text model",
    },
    {
        "id": "gemini-3.5-flash-lite",
        "displayName": "Gemini 3.5 Flash Lite",
        "description": "Ultra fast and lightweight model",
    },
    {
        "id": "gemini-3.1-pro-preview",
        "displayName": "Gemini 3.1 Pro Preview",
        "description": "Pro capabilities with complex reasoning",
    },
    {
        "id": "gemini-3.6-flash",
        "displayName": "Gemini 3.6 Flash",
        "description": "High throughput flash model",
    },
    {
        "id": "gemini-3.5-flash",
        "displayName": "Gemini 3.5 Flash",
        "description": "Balanced high-performance flash model",
    },
    {
        "id": "gemini-3.1-flash-image",
        "displayName": "Nano Banana 2",
        "description": "Image generation and multimodal editing",
    },
    {
        "id": "gemini-3-pro-image",
        "displayName": "Nano Banana Pro",
        "description": "High-fidelity multimodal generation",
    },
    {
        "id": "gemma-4-31b-it",
        "displayName": "Gemma 4 31B IT",
        "description": "Open weights flagship text model",
    },
    {
        "id": "gemma-4-26b-a4b-it",
        "displayName": "Gemma 4 26B A4B IT",
        "description": "Open weights instruction tuned model",
    },
    {
        "id": "veo-3.1-generate-preview",
        "displayName": "Veo 3.1",
        "description": "Video generation preview model",
    },
    {
        "id": "gemini-pro-latest",
        "displayName": "Gemini Pro Latest",
        "description": "Latest stable Gemini Pro alias",
    },
    {
        "id": "gemini-flash-latest",
        "displayName": "Gemini Flash Latest",
        "description": "Latest stable Gemini Flash alias",
    },
    {
        "id": "gemini-flash-lite-latest",
        "displayName": "Gemini Flash-Lite Latest",
        "description": "Latest stable Gemini Flash Lite alias",
    },
    {
        "id": "gemini-3.8-flash-tts",
        "displayName": "Gemini 3.8 Flash TTS",
        "description": "Text to speech audio generation model",
    },
    {
        "id": "gemini-2.5-flash-preview-tts",
        "displayName": "Gemini 2.5 Flash Preview TTS",
        "description": "Gemini 2.5 TTS voice synthesis model",
    },
    {
        "id": "gemini-omni-1.1-flash",
        "displayName": "Gemini Omni 1.1 Flash",
        "description": "Omni multimodal text and video generation model",
    },
    {
        "id": "gemini-decision-1",
        "displayName": "Gemini Decision 1",
        "description": "Calibrated multimodal decision model for yes/no, choice, and score questions",
        "category": "decision",
        "inputTokenLimit": 262144,
        "outputTokenLimit": 1,
        "supportedGenerationMethods": ["createDecision"],
    },
]


class ModelDiscoveryService:
    """动态获取 Google AI Studio 支持的模型列表（带缓存与保底）。"""

    def __init__(self, cache_ttl_seconds: int = 600) -> None:
        self._cache_ttl = cache_ttl_seconds
        self._cached_models: list[dict[str, object]] = []
        self._last_fetched_at: float = 0.0
        self._quota_family_map: dict[str, str] = {}
        self._quota_family_members: dict[str, list[str]] = {}
        self._lock = asyncio.Lock()

    async def get_models(
        self,
        *,
        force_refresh: bool = False,
        cookies: dict[str, str] | None = None,
        auth_user: str = "0",
        session: GatewaySession | None = None,
    ) -> list[dict[str, object]]:
        """获取可用模型列表。"""
        now = time.time()
        if (
            not force_refresh
            and self._cached_models
            and (now - self._last_fetched_at < self._cache_ttl)
        ):
            from aistudio_api.application import model_catalog

            return model_catalog.merge_upstream_with_custom(self._cached_models)

        async with self._lock:
            # 双重检查
            if (
                not force_refresh
                and self._cached_models
                and (time.time() - self._last_fetched_at < self._cache_ttl)
            ):
                from aistudio_api.application import model_catalog

                return model_catalog.merge_upstream_with_custom(self._cached_models)

            # 1. 通过直接 HTTP 协议拉取（活跃账号失败或未设时，依次回退其他已启用账号）
            candidate_sources: list[tuple[dict[str, str], str, str]] = []
            if cookies:
                candidate_sources.append((cookies, auth_user, "Free"))
            else:
                auth_file = (
                    getattr(session, "_auth_file", None)
                    if session is not None
                    else None
                )
                effective_auth_user = auth_user
                effective_tier = "Free"
                try:
                    from aistudio_api.infrastructure.account.account_store import (
                        AccountStore,
                    )

                    store = AccountStore()
                    active = store.get_active_account()
                    seen_auth_files: set[str] = set()
                    if auth_file:
                        loaded = load_cookies_from_auth_file(auth_file)
                        if loaded:
                            if session is not None and hasattr(session, "get_current_auth_user"):
                                effective_auth_user = session.get_current_auth_user()
                            if session is not None and hasattr(session, "get_current_tier"):
                                effective_tier = session.get_current_tier()
                            candidate_sources.append(
                                (loaded, effective_auth_user, effective_tier)
                            )
                            seen_auth_files.add(str(auth_file))
                    elif active:
                        auth_path = store.get_auth_path_optional(
                            active.id, require_exists=True
                        )
                        if auth_path:
                            loaded = load_cookies_from_auth_file(auth_path)
                            if loaded:
                                candidate_sources.append(
                                    (
                                        loaded,
                                        active.auth_user or "0",
                                        getattr(active, "tier", "Free") or "Free",
                                    )
                                )
                                seen_auth_files.add(str(auth_path))

                    for acc in store.list_accounts():
                        if not getattr(acc, "enabled", True):
                            continue
                        alt_path = store.get_auth_path_optional(
                            acc.id, require_exists=True
                        )
                        if not alt_path or str(alt_path) in seen_auth_files:
                            continue
                        loaded = load_cookies_from_auth_file(alt_path)
                        if loaded:
                            candidate_sources.append(
                                (
                                    loaded,
                                    acc.auth_user or "0",
                                    getattr(acc, "tier", "Free") or "Free",
                                )
                            )
                            seen_auth_files.add(str(alt_path))
                except Exception:
                    if auth_file:
                        loaded = load_cookies_from_auth_file(auth_file)
                        if loaded:
                            candidate_sources.append(
                                (loaded, effective_auth_user, effective_tier)
                            )

            for src_cookies, src_auth_user, src_tier in candidate_sources:
                try:
                    models = await self._fetch_via_http(
                        src_cookies,
                        src_auth_user,
                        tier=src_tier,
                    )
                    if models:
                        self._cached_models = models
                        self._last_fetched_at = time.time()
                        logger.info("已更新上游模型列表: count=%d", len(models))
                        try:
                            await self._fetch_quota_models_via_http(
                                src_cookies,
                                src_auth_user,
                                tier=src_tier,
                            )
                        except Exception as qe:
                            logger.debug("拉取配额分组列表失败: %s", qe)
                        from aistudio_api.application import model_catalog

                        return model_catalog.merge_upstream_with_custom(models)
                except Exception as e:
                    logger.debug("拉取模型列表失败: %s", e)
            if not self._cached_models:
                self._cached_models = [dict(m) for m in _FALLBACK_MODELS]
                self._last_fetched_at = time.time()

            from aistudio_api.application import model_catalog

            return model_catalog.merge_upstream_with_custom(self._cached_models)

    async def get_model_by_id(
        self, model_id: str, session: GatewaySession | None = None
    ) -> Mapping[str, object] | None:
        """根据 model_id 或模型别名获取单个模型元数据（含保底匹配）。"""
        discovered = await self.get_models(session=session)
        clean_target = model_id.removeprefix("models/")
        for model_info in discovered:
            model_raw_id = str(model_info.get("id") or model_info.get("name") or "")
            model_clean_id = model_raw_id.removeprefix("models/")
            if model_clean_id == clean_target:
                return model_info
            raw_aliases = model_info.get("aliases")
            if isinstance(raw_aliases, list) and clean_target in raw_aliases:
                return model_info
        for model_info in _FALLBACK_MODELS:
            model_raw_id = str(model_info.get("id") or model_info.get("name") or "")
            model_clean_id = model_raw_id.removeprefix("models/")
            if model_clean_id == clean_target:
                return model_info
        return None

    def get_cached_model_info(self, model_id: str) -> Mapping[str, object] | None:
        """同步查询已缓存的模型元数据（不触发网络请求，叠加用户自定义模型）。"""
        clean_target = model_id.removeprefix("models/").lower()
        from aistudio_api.application import model_catalog

        merged = model_catalog.merge_upstream_with_custom(self._cached_models)
        for model_info in merged:
            model_raw_id = str(model_info.get("id") or model_info.get("name") or "")
            if model_raw_id.removeprefix("models/").lower() == clean_target:
                return model_info
            raw_aliases = model_info.get("aliases")
            if isinstance(raw_aliases, list) and any(
                str(a).lower() == clean_target for a in raw_aliases
            ):
                return model_info
        return None

    def resolve_quota_family(self, model_id: str) -> str:
        """解析模型所属的上游共享配额桶标识；未知时返回规范化模型名。"""
        clean = model_id.strip().removeprefix("models/").lower()
        return self._quota_family_map.get(clean, clean)

    def get_quota_family_siblings(self, model_id: str) -> tuple[str, ...]:
        """返回与目标模型共享同一上游配额桶的模型列表（含自身）。"""
        clean = model_id.strip().removeprefix("models/").lower()
        if not clean:
            return ()
        family = self._quota_family_map.get(clean)
        if not family:
            return (clean,)
        members = self._quota_family_members.get(family)
        if not members:
            return (clean,)
        return tuple(members)

    def is_model_allowed_for_tier(self, model_id: str, tier: str | None) -> bool:
        """根据 config.yaml 付费规则以及缓存的 ListModels accessModes / trialBlocked 判断指定订阅等级是否可访问该模型。"""
        from aistudio_api.infrastructure.account.cookie_parser import (
            is_trial_tier,
            normalize_benefit_tier,
        )

        req_tiers = self.get_required_tiers(model_id)
        if req_tiers:
            norm_tier = normalize_benefit_tier(tier).lower()
            allowed = {normalize_benefit_tier(t).lower() for t in req_tiers}
            return norm_tier in allowed
        info = self.get_cached_model_info(model_id)
        if not info:
            return True
        if is_trial_tier(tier) and bool(info.get("trialBlocked")):
            return False
        raw_modes = info.get("accessModes")
        if not isinstance(raw_modes, list) or not raw_modes:
            return True
        norm_tier = (tier or "Free").strip().lower()
        is_high_tier = (
            norm_tier in ("plus", "pro", "pro_trial", "ultra", "ultra_trial")
            or "ultra" in norm_tier
            or "pro" in norm_tier
        )
        is_ultra_tier = "ultra" in norm_tier
        for mode in raw_modes:
            if mode == 3 and is_high_tier:
                return True
            if mode == 4 and is_ultra_tier:
                return True
        # 如果 accessModes 只包含 1 (Paid API key) 且不含 3/4，对所有网页端等级放行尝试
        return all(m not in (3, 4) for m in raw_modes)

    @staticmethod
    def _parse_paid_rule_patterns(
        rule_cfg: dict[str, object],
    ) -> tuple[list[str], list[str], list[str]]:
        exact = [
            str(e).removeprefix("models/").lower()
            for e in (rule_cfg.get("exact") or [])  # type: ignore[union-attr]
            if isinstance(e, str)
        ]
        prefixes = [
            str(p).lower()
            for p in (rule_cfg.get("prefixes") or [])  # type: ignore[union-attr]
            if isinstance(p, str)
        ]
        contains = [
            str(c).lower()
            for c in (rule_cfg.get("contains") or [])  # type: ignore[union-attr]
            if isinstance(c, str)
        ]
        return exact, prefixes, contains

    @staticmethod
    def _rule_allows_free(rule_cfg: dict[str, object]) -> bool:
        req = rule_cfg.get("required_tiers")
        return isinstance(req, list) and any(
            str(t).strip().lower() == "free" for t in req
        )

    def is_paid_model(self, model_id: str) -> bool:
        """判定目标模型是否为付费模型（由 config.yaml 的 paid_model_rules 严格驱动，结合 upstream accessModes）。"""
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_paid_model_rules,
        )

        clean_m = model_id.removeprefix("models/").lower()
        rules = get_configured_paid_model_rules()
        parsed_rules = [
            (str(rk), rc, *self._parse_paid_rule_patterns(rc))
            for rk, rc in rules.items()
            if isinstance(rc, dict)
        ]
        for _, rule_cfg, exact, _, _ in parsed_rules:
            if exact and clean_m in exact:
                return not self._rule_allows_free(rule_cfg)
        for _, rule_cfg, _, prefixes, contains in parsed_rules:
            if any(clean_m.startswith(p) for p in prefixes) or any(
                c in clean_m for c in contains
            ):
                return not self._rule_allows_free(rule_cfg)

        info = self.get_cached_model_info(clean_m)
        if info:
            if info.get("paid") is True:
                return True
            modes = info.get("accessModes")
            if isinstance(modes, list) and any(m in (3, 4) for m in modes):
                return True
            codes = info.get("capabilityCodes")
            if isinstance(codes, list) and 20 in codes:
                return True
        return False

    def get_required_tier(self, model_id: str) -> str:
        """获取目标模型所需的最低账号层级（兼容现有单层级调用）。"""
        tiers = self.get_required_tiers(model_id)
        if not tiers:
            return "Free"
        return tiers[0]

    def get_required_tiers(self, model_id: str) -> list[str]:
        """获取目标模型所允许调用的账号层级列表（exact 显式规则优先于 upstream accessModes 与泛规则）。"""
        from aistudio_api.infrastructure.account.cookie_parser import (
            is_trial_tier,
            normalize_benefit_tier,
        )
        from aistudio_api.infrastructure.gateway.model_defaults import (
            get_configured_paid_model_rules,
        )

        clean_m = model_id.removeprefix("models/").lower()
        info = self.get_cached_model_info(clean_m)
        trial_blocked = bool(info and info.get("trialBlocked")) or ("neon" in clean_m)

        rules = get_configured_paid_model_rules()
        has_explicit_trial_cfg = any(
            isinstance(rc, dict)
            and any(
                is_trial_tier(str(t))
                for t in (rc.get("required_tiers") or [])
                if isinstance(t, str)
            )
            for rc in rules.values()
        )
        parsed_rules = [
            (str(rk), rc, *self._parse_paid_rule_patterns(rc))
            for rk, rc in rules.items()
            if isinstance(rc, dict)
        ]

        def _resolve_tiers(rule_key: str, rule_cfg: dict[str, object]) -> list[str] | None:
            req = rule_cfg.get("required_tiers")
            if not isinstance(req, list) or not req:
                return None
            tiers = [str(t) for t in req]
            if rule_key.startswith("custom_"):
                return tiers
            norm_set = {normalize_benefit_tier(t).lower() for t in tiers}
            if not has_explicit_trial_cfg and "pro" in norm_set and not trial_blocked:
                tiers = ["Pro_Trial", *tiers]
            elif trial_blocked and "pro_trial" in norm_set:
                tiers = [
                    t
                    for t in tiers
                    if normalize_benefit_tier(t).lower() != "pro_trial"
                ]
            return tiers

        for rk, rule_cfg, exact, _, _ in parsed_rules:
            if exact and clean_m in exact:
                resolved = _resolve_tiers(rk, rule_cfg)
                if resolved:
                    return resolved

        if info:
            modes = info.get("accessModes")
            if isinstance(modes, list) and 4 in modes and 3 not in modes:
                return ["Ultra", "Ultra_20X"]

        for rk, rule_cfg, _, prefixes, contains in parsed_rules:
            if any(clean_m.startswith(p) for p in prefixes) or any(
                c in clean_m for c in contains
            ):
                resolved = _resolve_tiers(rk, rule_cfg)
                if resolved:
                    return resolved

        if info:
            modes = info.get("accessModes")
            if isinstance(modes, list) and 3 in modes:
                if trial_blocked:
                    return ["Pro", "Ultra", "Ultra_20X"]
                return ["Pro_Trial", "Pro", "Ultra", "Ultra_20X"]
        return []

    async def _fetch_via_http(
        self,
        cookies: dict[str, str],
        auth_user: str,
        *,
        tier: str = "Free",
    ) -> list[dict[str, object]]:
        """通过 HTTP 客户端携带 SAPISIDHASH 拉取。"""
        import httpx

        headers = build_makersuite_headers(
            cookies,
            auth_user=auth_user or "0",
            tier=tier,
            include_visit_id=True,
        )
        from aistudio_api.config import settings

        url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/ListModels"
        async with httpx.AsyncClient(
            timeout=10.0,
            proxy=settings.proxy_url,
            trust_env=not bool(settings.proxy_url),
        ) as client:
            resp = await client.post(url, headers=headers, content="[]")
            if resp.status_code == 200:
                return self._parse_raw_models(resp.json())
        return []

    async def _fetch_quota_models_via_http(
        self,
        cookies: dict[str, str],
        auth_user: str,
        *,
        tier: str = "Free",
    ) -> dict[str, str]:
        """通过 ListQuotaModels RPC 拉取上游共享配额桶映射。"""
        import httpx

        headers = build_makersuite_headers(
            cookies,
            auth_user=auth_user or "0",
            tier=tier,
            include_visit_id=True,
        )
        from aistudio_api.config import settings

        url = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/ListQuotaModels"
        async with httpx.AsyncClient(
            timeout=10.0,
            proxy=settings.proxy_url,
            trust_env=not bool(settings.proxy_url),
        ) as client:
            resp = await client.post(url, headers=headers, content="[]")
            if resp.status_code == 200:
                return self._parse_quota_models(resp.json())
        return {}

    def _parse_quota_models(self, raw_data: object) -> dict[str, str]:
        """解析 ListQuotaModels 响应，建立 model_id <-> quota_family 映射。"""
        if (
            not isinstance(raw_data, list)
            or not raw_data
            or not isinstance(raw_data[0], list)
        ):
            return {}

        family_map: dict[str, str] = {}
        for entry in raw_data[0]:
            if (
                not isinstance(entry, list)
                or not entry
                or not isinstance(entry[0], str)
            ):
                continue
            family_id = entry[0].strip().lower()
            if not family_id:
                continue
            raw_instances = (
                entry[4] if len(entry) > 4 and isinstance(entry[4], list) else []
            )
            for inst in raw_instances:
                if (
                    not isinstance(inst, list)
                    or not inst
                    or not isinstance(inst[0], str)
                ):
                    continue
                clean_id = inst[0].strip().removeprefix("models/").lower()
                if clean_id:
                    family_map[clean_id] = family_id
        if family_map:
            # 由最终归属重建成员，合并重复家族并移除跨家族的过期关联。
            family_members: dict[str, list[str]] = {}
            for model_id, family_id in family_map.items():
                family_members.setdefault(family_id, []).append(model_id)
            self._quota_family_map = family_map
            self._quota_family_members = family_members
            logger.debug(
                "已同步上游配额分组: families=%d, models=%d",
                len(family_members),
                len(family_map),
            )
        return family_map

    def _parse_raw_models(self, raw_data: object) -> list[dict[str, object]]:
        """解析 Google ListModels 的原始 protobuf 数组结构。"""
        if (
            not isinstance(raw_data, list)
            or not raw_data
            or not isinstance(raw_data[0], list)
        ):
            return []

        models: list[dict[str, object]] = []
        for item in raw_data[0]:
            if not isinstance(item, list) or not item or not isinstance(item[0], str):
                continue
            raw_id = item[0]  # e.g. "models/gemini-3.7-flash"
            model_id = raw_id.replace("models/", "")
            version = (
                str(item[2]).strip()
                if len(item) > 2 and isinstance(item[2], str) and item[2].strip()
                else "001"
            )
            display_name = (
                item[3]
                if len(item) > 3 and isinstance(item[3], str) and item[3].strip()
                else model_id
            )
            description = item[4] if len(item) > 4 and isinstance(item[4], str) else ""
            input_token_limit = (
                item[5] if len(item) > 5 and isinstance(item[5], (int, float)) else 0
            )
            output_token_limit = (
                item[6] if len(item) > 6 and isinstance(item[6], (int, float)) else 0
            )
            methods = item[7] if len(item) > 7 and isinstance(item[7], list) else []
            supported_methods = [str(m) for m in methods if isinstance(m, str)]
            temperature = (
                float(item[8])
                if len(item) > 8
                and isinstance(item[8], (int, float))
                and not isinstance(item[8], bool)
                else 1.0
            )
            top_p = (
                float(item[9])
                if len(item) > 9
                and isinstance(item[9], (int, float))
                and not isinstance(item[9], bool)
                else 0.95
            )
            top_k = (
                int(item[10])
                if len(item) > 10
                and isinstance(item[10], (int, float))
                and not isinstance(item[10], bool)
                else 64
            )
            aliases = _extract_model_aliases(item[56]) if len(item) > 56 else []
            capability_codes = _extract_int_list(item[64]) if len(item) > 64 else []
            capabilities = [
                MODEL_CAPABILITY_NAMES[c]
                for c in capability_codes
                if c in MODEL_CAPABILITY_NAMES
            ]
            default_thinking_level: int | None = None
            thinking_levels: list[int] = []
            if len(item) > 71 and isinstance(item[71], list):
                t_cfg = item[71]
                if (
                    len(t_cfg) > 5
                    and isinstance(t_cfg[5], int)
                    and not isinstance(t_cfg[5], bool)
                ):
                    default_thinking_level = t_cfg[5]
                if len(t_cfg) > 6:
                    thinking_levels = _extract_int_list(t_cfg[6])
            paid = bool(len(item) > 77 and item[77] == 2)
            access_modes = _extract_int_list(item[82]) if len(item) > 82 else []
            trial_blocked = bool(len(item) > 95 and item[95] in (1, True))
            from aistudio_api.application.model_catalog import extract_released_at_from_raw

            released_at = extract_released_at_from_raw(item, model_id, version)

            # 过滤支持内容生成或决策评估的模型
            if not any(
                "generateContent" in str(m) or "createDecision" in str(m)
                for m in methods
            ) and not any(
                "image" in model_id
                or "veo" in model_id
                or "lyria" in model_id
                or "omni" in model_id
                or "tts" in model_id
                or "decision" in model_id
                for _ in [0]
            ):
                continue

            voices: list[str] = []
            if len(item) > 66 and isinstance(item[66], list):
                for v_row in item[66]:
                    if (
                        isinstance(v_row, list)
                        and v_row
                        and isinstance(v_row[0], str)
                        and v_row[0].strip()
                    ):
                        voices.append(v_row[0].strip())

            is_image = (
                21 in capability_codes or "image" in model_id or "imagen" in model_id
            )
            is_video = (
                20 in capability_codes
                or "veo" in model_id
                or "omni" in model_id
                or "video" in model_id
            )
            is_audio = (
                37 in capability_codes
                or 53 in capability_codes
                or "lyria" in model_id
                or "tts" in model_id
            )
            category = "flagship"
            if "createDecision" in supported_methods or "decision" in model_id:
                category = "decision"
            elif is_image:
                category = "image"
            elif is_video:
                category = "video"
            elif is_audio:
                category = "audio"
            elif "lite" in model_id or "8b" in model_id or "flash" in model_id:
                category = "flash"
            elif "gemma" in model_id:
                category = "gemma"

            models.append(
                {
                    "id": model_id,
                    "name": raw_id,
                    "version": version,
                    "displayName": display_name,
                    "description": description,
                    "category": category,
                    "inputTokenLimit": int(input_token_limit),
                    "outputTokenLimit": int(output_token_limit),
                    "supportedGenerationMethods": supported_methods
                    or [
                        "generateContent",
                        "countTokens",
                        "createCachedContent",
                    ],
                    "temperature": temperature,
                    "topP": top_p,
                    "topK": top_k,
                    "aliases": aliases,
                    "voices": voices,
                    "capabilities": capabilities,
                    "capabilityCodes": capability_codes,
                    "defaultThinkingLevel": default_thinking_level,
                    "thinkingLevels": thinking_levels,
                    "paid": paid,
                    "accessModes": access_modes,
                    "trialBlocked": trial_blocked,
                    "releasedAt": released_at,
                    "is_image_model": is_image,
                    "is_video_model": is_video,
                    "is_audio_model": is_audio,
                }
            )

        return models


# 单例实例
model_discovery = ModelDiscoveryService()
