"""AI Studio wire grounding metadata parsing and OpenAI citation conversion.

AI Studio 把 Gemini 的 ``groundingMetadata`` 编码在 ``candidate[7]`` 的
protobuf-over-JSON 数组里：

    wire[0] = searchEntryPoint [renderedContent, sdkBlob]
    wire[1] = groundingChunks  [[ [uri, title?] ], ...]
    wire[2] = groundingSupports [[ [partIndex, startIndex, endIndex, text],
                                    [slotIndex, ...], [confidence, ...]? ], ...]
    wire[4] = webSearchQueries [query, ...]

本模块把它转换为 Gemini ``groundingMetadata`` 字典，并提供 OpenAI
``url_citation`` annotations 转换（UTF-8 字节偏移 -> Unicode 码点偏移）。
"""

from __future__ import annotations

import copy
import json

_MAX_SLOTS = 4096
_MAX_QUERIES = 1024


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _parse_entry_point(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, list):
        return None
    entry: dict[str, object] = {}
    if len(raw) > 0 and isinstance(raw[0], str) and raw[0]:
        entry["renderedContent"] = raw[0]
    if len(raw) > 1 and isinstance(raw[1], str) and raw[1]:
        entry["sdkBlob"] = raw[1]
    return entry or None


class GroundingAccumulator:
    """累积 AI Studio wire grounding 增量，输出 Gemini groundingMetadata。"""

    def __init__(self) -> None:
        self._entry_point: dict[str, object] | None = None
        self._chunks: list[dict[str, object]] = []
        self._uri_to_index: dict[str, int] = {}
        self._slots: list[int | None] = []
        self._supports: list[dict[str, object]] = []
        self._support_keys: set[str] = set()
        self._queries: list[str] = []
        self._query_set: set[str] = set()

    def add(self, raw_wire: list[object]) -> dict[str, object] | None:
        if not isinstance(raw_wire, list) or not raw_wire:
            return None

        delta: dict[str, object] = {}

        raw_entry = raw_wire[0] if len(raw_wire) > 0 else None
        entry_point = _parse_entry_point(raw_entry)
        if entry_point is not None and entry_point != self._entry_point:
            self._entry_point = entry_point
            delta["searchEntryPoint"] = copy.deepcopy(entry_point)

        raw_chunks = raw_wire[1] if len(raw_wire) > 1 else None
        new_chunks: list[dict[str, object]] = []
        if isinstance(raw_chunks, list):
            remaining_slots = _MAX_SLOTS - len(self._slots)
            for raw_entry_item in raw_chunks[: max(0, remaining_slots)]:
                if not isinstance(raw_entry_item, list) or not raw_entry_item:
                    self._slots.append(None)
                    continue
                head = raw_entry_item[0]
                if not isinstance(head, list) or not head:
                    self._slots.append(None)
                    continue
                raw_uri = head[0]
                if not isinstance(raw_uri, str) or not raw_uri.strip():
                    self._slots.append(None)
                    continue
                uri = raw_uri.strip()
                raw_title = head[1] if len(head) > 1 else None
                title = (
                    raw_title.strip()
                    if isinstance(raw_title, str) and raw_title.strip()
                    else None
                )
                index = self._uri_to_index.get(uri)
                if index is None:
                    if len(self._chunks) >= _MAX_SLOTS:
                        self._slots.append(None)
                        continue
                    index = len(self._chunks)
                    self._uri_to_index[uri] = index
                    web: dict[str, object] = {"uri": uri}
                    if title is not None:
                        web["title"] = title
                    chunk: dict[str, object] = {"web": web}
                    self._chunks.append(chunk)
                    new_chunks.append(chunk)
                self._slots.append(index)
        if new_chunks:
            delta["groundingChunks"] = copy.deepcopy(new_chunks)

        raw_supports = raw_wire[2] if len(raw_wire) > 2 else None
        new_supports: list[dict[str, object]] = []
        if isinstance(raw_supports, list):
            for raw_support in raw_supports:
                if not isinstance(raw_support, list) or len(raw_support) < 2:
                    continue
                raw_segment = raw_support[0]
                raw_indices = raw_support[1]
                if not isinstance(raw_segment, list) or not isinstance(
                    raw_indices, list
                ):
                    continue

                segment: dict[str, object] = {}
                if len(raw_segment) > 0:
                    part_index = _as_int(raw_segment[0])
                    if part_index is not None:
                        segment["partIndex"] = part_index
                if len(raw_segment) > 1:
                    start_index = _as_int(raw_segment[1])
                    if start_index is not None:
                        segment["startIndex"] = start_index
                if len(raw_segment) > 2:
                    end_index = _as_int(raw_segment[2])
                    if end_index is not None:
                        segment["endIndex"] = end_index
                if len(raw_segment) > 3 and isinstance(raw_segment[3], str):
                    if raw_segment[3]:
                        segment["text"] = raw_segment[3]
                if not segment:
                    continue

                raw_confs = (
                    raw_support[2]
                    if len(raw_support) > 2 and isinstance(raw_support[2], list)
                    else None
                )
                resolved: list[int] = []
                seen_indices: set[int] = set()
                confidences: list[float] = []
                for position, raw_slot in enumerate(raw_indices):
                    slot = _as_int(raw_slot)
                    if slot is None or slot < 0 or slot >= len(self._slots):
                        continue
                    chunk_index = self._slots[slot]
                    if chunk_index is None or chunk_index in seen_indices:
                        continue
                    seen_indices.add(chunk_index)
                    resolved.append(chunk_index)
                    if raw_confs is not None and position < len(raw_confs):
                        raw_conf = raw_confs[position]
                        if isinstance(raw_conf, (int, float)) and not isinstance(
                            raw_conf, bool
                        ):
                            confidences.append(float(raw_conf))
                if not resolved:
                    continue

                support: dict[str, object] = {
                    "segment": segment,
                    "groundingChunkIndices": resolved,
                }
                if (
                    raw_confs is not None
                    and len(raw_confs) == len(resolved)
                    and len(confidences) == len(resolved)
                ):
                    support["confidenceScores"] = confidences

                support_key = json.dumps(
                    support, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                )
                if support_key in self._support_keys:
                    continue
                self._support_keys.add(support_key)
                self._supports.append(support)
                new_supports.append(support)
        if new_supports:
            delta["groundingSupports"] = copy.deepcopy(new_supports)

        raw_queries = raw_wire[4] if len(raw_wire) > 4 else None
        new_queries: list[str] = []
        if isinstance(raw_queries, list):
            for raw_query in raw_queries:
                if not isinstance(raw_query, str) or not raw_query.strip():
                    continue
                query = raw_query.strip()
                if query in self._query_set:
                    continue
                if len(self._queries) >= _MAX_QUERIES:
                    break
                self._query_set.add(query)
                self._queries.append(query)
                new_queries.append(query)
        if new_queries:
            delta["webSearchQueries"] = new_queries

        return delta or None

    def to_dict(self) -> dict[str, object] | None:
        result: dict[str, object] = {}
        if self._entry_point is not None:
            result["searchEntryPoint"] = copy.deepcopy(self._entry_point)
        if self._chunks:
            result["groundingChunks"] = copy.deepcopy(self._chunks)
        if self._supports:
            result["groundingSupports"] = copy.deepcopy(self._supports)
        if self._queries:
            result["webSearchQueries"] = list(self._queries)
        return result or None


def merge_grounding_metadata(
    base: dict[str, object] | None,
    delta: dict[str, object] | None,
) -> dict[str, object] | None:
    """合并 Gemini SSE 中增量下发的 groundingMetadata 分片。"""
    if not isinstance(delta, dict) or not delta:
        return copy.deepcopy(base) if isinstance(base, dict) and base else None
    if not isinstance(base, dict) or not base:
        return copy.deepcopy(delta)

    merged = copy.deepcopy(base)

    entry_point = delta.get("searchEntryPoint")
    if isinstance(entry_point, dict) and entry_point:
        merged["searchEntryPoint"] = copy.deepcopy(entry_point)

    chunks = delta.get("groundingChunks")
    if isinstance(chunks, list) and chunks:
        existing_chunks = merged.get("groundingChunks")
        if not isinstance(existing_chunks, list):
            existing_chunks = []
        existing_chunks.extend(
            copy.deepcopy(item) for item in chunks if isinstance(item, dict)
        )
        merged["groundingChunks"] = existing_chunks

    supports = delta.get("groundingSupports")
    if isinstance(supports, list) and supports:
        existing_supports = merged.get("groundingSupports")
        if not isinstance(existing_supports, list):
            existing_supports = []
        existing_supports.extend(
            copy.deepcopy(item) for item in supports if isinstance(item, dict)
        )
        merged["groundingSupports"] = existing_supports

    queries = delta.get("webSearchQueries")
    if isinstance(queries, list) and queries:
        existing_queries = merged.get("webSearchQueries")
        combined = (
            list(existing_queries) if isinstance(existing_queries, list) else []
        ) + list(queries)
        deduped: list[object] = []
        seen: set[str] = set()
        for query in combined:
            if not isinstance(query, str) or query in seen:
                continue
            seen.add(query)
            deduped.append(query)
        if deduped:
            merged["webSearchQueries"] = deduped

    return merged or None


def build_openai_annotations(
    grounding: dict[str, object] | None,
    parts: list[dict[str, object]],
) -> list[dict[str, object]]:
    """把 Gemini groundingMetadata 转成 OpenAI ``url_citation`` annotations。"""
    if not isinstance(grounding, dict) or not isinstance(parts, list):
        return []
    supports = grounding.get("groundingSupports")
    chunks = grounding.get("groundingChunks")
    if not isinstance(supports, list) or not isinstance(chunks, list):
        return []

    # 保留与 Gemini parts 列表一致的下标，同时记录每个可见文本 part 在拼接正文中的字符偏移。
    visible: list[tuple[str, int] | None] = []
    char_offset = 0
    for part in parts:
        if not isinstance(part, dict):
            visible.append(None)
            continue
        text = part.get("text")
        if isinstance(text, str) and text and not part.get("thought"):
            visible.append((text, char_offset))
            char_offset += len(text)
        else:
            visible.append(None)

    first_visible = next((entry for entry in visible if entry is not None), None)

    annotations: list[dict[str, object]] = []
    seen_annotations: set[tuple[str, str, int, int]] = set()
    for support in supports:
        if not isinstance(support, dict):
            continue
        segment = support.get("segment")
        if not isinstance(segment, dict):
            continue
        raw_part_index = segment.get("partIndex")
        if isinstance(raw_part_index, int) and not isinstance(raw_part_index, bool):
            if raw_part_index < 0 or raw_part_index >= len(visible):
                continue
            target_entry = visible[raw_part_index]
        else:
            target_entry = visible[0] if visible and visible[0] is not None else first_visible
        if target_entry is None:
            continue
        target, part_offset = target_entry

        start_index = segment.get("startIndex")
        end_index = segment.get("endIndex")
        if (
            not isinstance(start_index, int)
            or isinstance(start_index, bool)
            or not isinstance(end_index, int)
            or isinstance(end_index, bool)
        ):
            continue
        if start_index < 0 or start_index >= end_index:
            continue
        raw_bytes = target.encode("utf-8")
        if end_index > len(raw_bytes):
            continue
        try:
            prefix_text = raw_bytes[:start_index].decode("utf-8")
            segment_text = raw_bytes[start_index:end_index].decode("utf-8")
        except UnicodeDecodeError:
            continue
        expected_text = segment.get("text")
        if (
            isinstance(expected_text, str)
            and expected_text
            and segment_text != expected_text
        ):
            continue

        lower = part_offset + len(prefix_text)
        upper = lower + len(segment_text)

        raw_indices = support.get("groundingChunkIndices")
        if not isinstance(raw_indices, list):
            continue
        for raw_chunk_index in raw_indices:
            chunk_index = _as_int(raw_chunk_index)
            if chunk_index is None or chunk_index < 0 or chunk_index >= len(chunks):
                continue
            chunk = chunks[chunk_index]
            if not isinstance(chunk, dict):
                continue
            web = chunk.get("web")
            if not isinstance(web, dict):
                continue
            uri = web.get("uri")
            if not isinstance(uri, str) or not uri.strip():
                continue
            raw_title = web.get("title")
            title = raw_title if isinstance(raw_title, str) else ""
            key = (uri, title, lower, upper)
            if key in seen_annotations:
                continue
            seen_annotations.add(key)
            annotations.append(
                {
                    "type": "url_citation",
                    "url_citation": {
                        "url": uri,
                        "title": title,
                        "start_index": lower,
                        "end_index": upper,
                    },
                }
            )
    return annotations


__all__ = [
    "GroundingAccumulator",
    "build_openai_annotations",
    "merge_grounding_metadata",
]
