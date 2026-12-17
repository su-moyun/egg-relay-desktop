"""模型别名：用前缀选择「抗截断方案」。

约定：

    抗截断-gemini-4-argon   → 工具包裹（transport_tool）
                              正文塞进 functionCall.args 一次性交付。
                              ⚠ 生成超过 ~125 秒会踩上游空闲断连，适合短正文。

    流式扛截断-gemini-4-argon → 流式分段工具包裹（由 ``reply_tool.py`` 处理）

    gemini-4-argon          → 直连，不做任何抗截断处理

关键约束：**轮换按真实模型走**。别名只影响「用哪种抗截断方案」，必须在上游调用前剥掉，
否则 rotator 会把它当成另一个模型、单独开一个号池指针。

支持的前缀（大小写不敏感）：
    抗截断-   antitrunc-   anti-truncation-      → transport_tool
"""

from __future__ import annotations

# 前缀 → 模式。顺序有意义：先匹配长的，避免 "anti-" 吃掉 "anti-truncation-"
_PREFIX_MODE: tuple[tuple[str, str], ...] = (
    ("anti-truncation-", "transport_tool"),
    ("antitrunc-", "transport_tool"),
    ("抗截断-", "transport_tool"),
)

MODES: tuple[str, ...] = ("transport_tool",)

# 展示用主前缀
DISPLAY_PREFIX = "抗截断-"


def _strip_models_prefix(name: str) -> str:
    return name[7:] if name.startswith("models/") else name


def split_model_alias(name: str) -> tuple[str, str | None]:
    """拆出 (真实模型名, 模式)。

    模式取值：``"transport_tool"`` / ``None``（无前缀 = 直连）

    >>> split_model_alias("抗截断-gemini-4-argon")
    ('gemini-4-argon', 'transport_tool')
    >>> split_model_alias("models/抗截断-gemini-4-argon")
    ('gemini-4-argon', 'transport_tool')
    >>> split_model_alias("gemini-4-argon")
    ('gemini-4-argon', None)
    """
    raw = _strip_models_prefix((name or "").strip())
    lowered = raw.lower()
    for prefix, mode in _PREFIX_MODE:
        if lowered.startswith(prefix.lower()):
            base = raw[len(prefix) :].strip()
            return _strip_models_prefix(base), mode
    return raw, None


def is_anti_truncation_alias(name: str) -> bool:
    """是否带任何抗截断前缀。"""
    return split_model_alias(name)[1] is not None


def with_alias(base_model: str, mode: str | None = "transport_tool") -> str:
    """给真实模型名加前缀（不带 models/）。``mode=None`` 表示不加前缀。"""
    clean = _strip_models_prefix((base_model or "").strip())
    if mode == "transport_tool":
        return f"{DISPLAY_PREFIX}{clean}"
    return clean


def aliases_for(base_model: str) -> list[tuple[str, str | None]]:
    """列出某个真实模型对外暴露的别名：(显示名, 模式)。

    只暴露两个：``抗截断-`` 和裸名（直连）。
    """
    clean = _strip_models_prefix((base_model or "").strip())
    return [
        (f"{DISPLAY_PREFIX}{clean}", "transport_tool"),
        (clean, None),
    ]
