import asyncio
import copy
import io
import json
import logging
import math
import mimetypes
import os
import posixpath
import random
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from aiohttp import web
from PIL import Image

import execution
from server import PromptServer

try:
    import folder_paths
except Exception:
    folder_paths = None

from .tag_locator import find_tags_file

logger = logging.getLogger("ComfyUI-PocketNAI")

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = PLUGIN_ROOT / "dist"
WORKFLOWS_DIR = PLUGIN_ROOT / "saved_workflows"
ACTIVE_META_FILE = WORKFLOWS_DIR / "_active.json"
CONFIG_VERSION = "2.2.0"
MAX_SEED = 1125899906842624
MAX_SLOT_TARGETS = 64
MAX_TRIGGER_WORDS = 16
WORKFLOW_ID_MAX_LENGTH = 80
DEFAULT_COLLECTION_ID = "advanced"
DEFAULT_COLLECTION_TITLE = "高级参数"
MAIN_GROUP_TYPES = {"prompt", "negative", "lm_loras", "pv_tiles"}

PREVIEW_EXTS = (
    ".preview.png",
    ".preview.jpg",
    ".preview.jpeg",
    ".preview.webp",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
)
METADATA_EXTS = (".metadata.json", ".civitai.info", ".json")
LORA_FILE_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin")
PREVIEW_MIME_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".jxl"}
WINDOWS_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}
SLOT_TYPES = {
    "prompt",
    "negative",
    "text",
    "seed",
    "slider",
    "number",
    "toggle",
    "combo",
    "lm_loras",
    "pv_tiles",
    "resolution",
    "quick_group_manager",
}
EPHEMERAL_SLOT_TYPES = {"prompt", "negative", "pv_tiles"}
RESOLUTION_ALIGNMENTS = (8, 16, 32, 64)
RESOLUTION_CANVAS_LIMITS = (2048, 4096, 8192)
RESOLUTION_MIN = 16
RESOLUTION_MAX = 16384
INTEGRATION_ROUTES = {
    "prompt_vault": "/prompt_vault/api/library",
}

_state = {
    "api_prompt": None,
    "config": None,
    "graph_topology": {},
    "updated_at": None,
}
_state_lock = threading.RLock()


def _error(message: str, status: int = 400, details=None, node_errors=None):
    body = {
        "error": {"message": message, "details": details or ""},
        "node_errors": node_errors or {},
    }
    return web.json_response(body, status=status)


def _as_bool(value, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str) and value.lower() in {"true", "1", "on", "yes"}:
        return True
    if isinstance(value, str) and value.lower() in {"false", "0", "off", "no"}:
        return False
    raise ValueError(f"{label} 必须是布尔值")


def _as_float(value, label: str) -> float:
    if isinstance(value, bool) or value is None or value == "":
        raise ValueError(f"{label} 必须是数字")
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} 必须是数字") from None


def _coerce_lora_entries(value) -> dict:
    if not isinstance(value, list):
        return {"__value__": []}
    entries = []
    for raw in value:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        try:
            strength = _as_float(raw.get("strength", 1.0), f"{name} 的 strength")
        except ValueError:
            strength = 1.0
        try:
            clip_strength = _as_float(
                raw.get("clipStrength", strength), f"{name} 的 clipStrength"
            )
        except ValueError:
            clip_strength = strength
        try:
            active = _as_bool(raw.get("active", True), f"{name} 的 active")
        except ValueError:
            active = True
        entries = [entry for entry in entries if entry["name"] != name]
        entries.append(
            {
                "name": name,
                "strength": strength,
                "clipStrength": clip_strength,
                "active": active,
            }
        )
    return {"__value__": entries}


def _coerce_tile_entries(value) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = []
    if not isinstance(value, list):
        value = []

    tiles = []
    seen = set()
    for raw in value:
        if not isinstance(raw, dict):
            continue
        tile = copy.deepcopy(raw)
        instance_id = str(raw.get("instance_id") or uuid.uuid4().hex)
        if instance_id in seen:
            continue
        seen.add(instance_id)
        tile["instance_id"] = instance_id
        try:
            tile["enabled"] = _as_bool(raw.get("enabled", True), "磁贴的 enabled")
        except ValueError:
            tile["enabled"] = True
        try:
            tile["weight"] = _as_float(raw.get("weight", 1.0), "磁贴的 weight")
        except ValueError:
            tile["weight"] = 1.0
        tiles.append(tile)
    return json.dumps(tiles, ensure_ascii=False)


def _resolution_int(value, label: str) -> int:
    if isinstance(value, bool) or value is None or value == "":
        raise ValueError(f"{label} 必须是整数")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label} 必须是整数") from None
    if not math.isfinite(number):
        raise ValueError(f"{label} 必须是整数")
    return int(round(number))


def _resolution_alignment(value) -> int:
    try:
        alignment = int(value)
    except (TypeError, ValueError, OverflowError):
        return 8
    return alignment if alignment in RESOLUTION_ALIGNMENTS else 8


def _align_resolution(value: int, alignment: int) -> int:
    minimum = math.ceil(RESOLUTION_MIN / alignment) * alignment
    clamped = min(RESOLUTION_MAX, max(minimum, value))
    aligned = math.floor(clamped / alignment + 0.5) * alignment
    return int(min(RESOLUTION_MAX, max(minimum, aligned)))


def _normalize_resolution_state(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise ValueError("分辨率数据必须是 JSON 对象") from None
    if not isinstance(value, dict):
        raise ValueError("分辨率数据必须是对象")

    alignment = _resolution_alignment(value.get("alignment"))
    width = _align_resolution(_resolution_int(value.get("width"), "宽度"), alignment)
    height = _align_resolution(_resolution_int(value.get("height"), "高度"), alignment)
    minimum_canvas = next(
        (limit for limit in RESOLUTION_CANVAS_LIMITS if max(width, height) <= limit),
        RESOLUTION_CANVAS_LIMITS[-1],
    )
    try:
        requested_canvas = int(value.get("canvasMax"))
    except (TypeError, ValueError, OverflowError):
        requested_canvas = RESOLUTION_CANVAS_LIMITS[0]
    if requested_canvas not in RESOLUTION_CANVAS_LIMITS:
        requested_canvas = RESOLUTION_CANVAS_LIMITS[0]
    canvas_max = max(minimum_canvas, requested_canvas)
    preset_id = value.get("presetId")
    if not isinstance(preset_id, str) or not preset_id.strip():
        preset_id = None
    else:
        preset_id = preset_id.strip()

    return {
        "version": 1,
        "width": width,
        "height": height,
        "alignment": alignment,
        "canvasMax": canvas_max,
        "presetId": preset_id,
    }


def _coerce_resolution_json(value) -> str:
    state = _normalize_resolution_state(value)
    return json.dumps(
        {"version": 1, "width": state["width"], "height": state["height"]},
        separators=(",", ":"),
    )


def _resolution_state_candidate(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    if not isinstance(value, dict):
        return None
    if value.get("version") != 1 or "width" not in value or "height" not in value:
        return None
    try:
        _resolution_int(value.get("width"), "宽度")
        _resolution_int(value.get("height"), "高度")
    except ValueError:
        return None
    return value


def _clean_resolution_presets(value) -> list:
    if not isinstance(value, list):
        return []
    presets = []
    seen = set()
    for raw in value[:128]:
        if not isinstance(raw, dict):
            continue
        preset_id = str(raw.get("id") or "").strip()
        if not preset_id or preset_id in seen:
            continue
        try:
            width = _resolution_int(raw.get("width"), "宽度")
            height = _resolution_int(raw.get("height"), "高度")
        except ValueError:
            continue
        if not (RESOLUTION_MIN <= width <= RESOLUTION_MAX):
            continue
        if not (RESOLUTION_MIN <= height <= RESOLUTION_MAX):
            continue
        group = str(raw.get("group") or "square")
        if group not in {"square", "portrait", "landscape", "personal"}:
            group = "square"
        seen.add(preset_id)
        presets.append(
            {
                "id": preset_id[:120],
                "name": str(raw.get("name") or f"{width}×{height}")[:48],
                "width": width,
                "height": height,
                "alignment": _resolution_alignment(raw.get("alignment")),
                "group": group,
            }
        )
    return presets


def _clean_resolution_choices(value, allowed, default) -> list:
    if not isinstance(value, list):
        return list(default)
    cleaned = set()
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            continue
        if not math.isfinite(item):
            continue
        number = int(item)
        if number in allowed:
            cleaned.add(number)
    return sorted(cleaned) or list(default)


def _default_resolution_state() -> dict:
    return {
        "version": 1,
        "width": 1024,
        "height": 1024,
        "alignment": 8,
        "canvasMax": 2048,
        "presetId": None,
    }


def _normalize_qgm_state(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise ValueError("分组管理状态必须是 JSON 对象") from None
    if not isinstance(value, dict):
        value = {}

    off_mode = "bypass" if value.get("offMode") == "bypass" else "mute"

    raw_filter = value.get("filter") if isinstance(value.get("filter"), dict) else {}
    colors = []
    seen_colors = set()
    for item in raw_filter.get("colors") or []:
        if isinstance(item, str) and item.strip():
            c = item.strip().lower()
            if c not in seen_colors:
                seen_colors.add(c)
                colors.append(c)
    custom_colors = []
    seen_custom = set()
    for item in raw_filter.get("customColors") or []:
        if isinstance(item, str) and item.strip():
            c = item.strip().lower()
            if c not in seen_custom:
                seen_custom.add(c)
                custom_colors.append(c)
    qgm_filter = {
        "mode": "selected" if raw_filter.get("mode") == "selected" else "all",
        "colors": colors,
        "customColors": custom_colors,
        "includeUncolored": bool(raw_filter.get("includeUncolored", False)),
    }

    group_order = []
    seen_order = set()
    for gid in value.get("groupOrder") or []:
        sid = str(gid)
        if sid not in seen_order:
            seen_order.add(sid)
            group_order.append(sid)

    rules = {}
    if isinstance(value.get("rules"), dict):
        for source_id, phases in value["rules"].items():
            if not isinstance(phases, dict):
                continue
            cleaned_phases = {}
            for phase_name in ("enable", "disable"):
                phase_map = {}
                raw_phase = phases.get(phase_name)
                if isinstance(raw_phase, dict):
                    for target_id, action in raw_phase.items():
                        if action in {"enable", "disable"}:
                            phase_map[str(target_id)] = action
                cleaned_phases[phase_name] = phase_map
            if cleaned_phases["enable"] or cleaned_phases["disable"]:
                rules[str(source_id)] = cleaned_phases

    groups = []
    seen_groups = set()
    if isinstance(value.get("groups"), list):
        for raw_group in value["groups"]:
            if not isinstance(raw_group, dict) or raw_group.get("id") is None:
                continue
            gid = str(raw_group["id"])
            if gid in seen_groups:
                continue
            seen_groups.add(gid)
            color = raw_group.get("color")
            color = (
                color.strip().lower()
                if isinstance(color, str) and color.strip()
                else None
            )
            nodes = []
            seen_nodes = set()
            if isinstance(raw_group.get("nodes"), list):
                for raw_member in raw_group["nodes"]:
                    if not isinstance(raw_member, dict) or raw_member.get("id") is None:
                        continue
                    nid = str(raw_member["id"])
                    if nid in seen_nodes:
                        continue
                    seen_nodes.add(nid)
                    try:
                        mode = int(raw_member.get("mode", 0))
                    except (TypeError, ValueError, OverflowError):
                        mode = 0
                    if mode not in {0, 2, 4}:
                        mode = 0
                    nodes.append({"id": nid, "mode": mode})
            groups.append(
                {
                    "id": gid,
                    "title": str(raw_group.get("title") or "未命名分组")[:120],
                    "color": color,
                    "nodes": nodes,
                }
            )

    return {
        "version": 1,
        "offMode": off_mode,
        "filter": qgm_filter,
        "groupOrder": group_order,
        "rules": rules,
        "groups": groups,
    }


def _clean_topology(raw) -> dict:
    if not isinstance(raw, dict):
        return {"nodes": {}, "subgraphs": {}, "qgm_targets": {}}

    nodes = {}
    if isinstance(raw.get("nodes"), dict):
        for exec_id, meta in raw["nodes"].items():
            if not isinstance(meta, dict):
                continue
            inputs = []
            for item in meta.get("inputs") or []:
                if not isinstance(item, dict):
                    continue
                entry = {
                    "name": str(item.get("name") or ""),
                    "type": str(item.get("type") or "*"),
                }
                if item.get("has_fallback"):
                    entry["has_fallback"] = True
                    entry["fallback"] = copy.deepcopy(item.get("fallback"))
                inputs.append(entry)
            outputs = []
            for item in meta.get("outputs") or []:
                if not isinstance(item, dict):
                    continue
                outputs.append(
                    {
                        "name": str(item.get("name") or ""),
                        "type": str(item.get("type") or "*"),
                    }
                )
            nodes[str(exec_id)] = {"inputs": inputs, "outputs": outputs}

    subgraphs = {}
    if isinstance(raw.get("subgraphs"), dict):
        for wrapper_id, sg in raw["subgraphs"].items():
            if not isinstance(sg, dict):
                continue
            inner_nodes = [str(nid) for nid in (sg.get("inner_nodes") or [])]
            inputs = []
            for item in sg.get("inputs") or []:
                if not isinstance(item, dict):
                    continue
                upstream = item.get("upstream")
                if (
                    isinstance(upstream, list)
                    and len(upstream) == 2
                    and isinstance(upstream[1], int)
                ):
                    upstream = [str(upstream[0]), upstream[1]]
                else:
                    upstream = None
                inputs.append(
                    {
                        "name": str(item.get("name") or ""),
                        "type": str(item.get("type") or "*"),
                        "upstream": upstream,
                        "passthrough_input_index": item.get("passthrough_input_index")
                        if isinstance(item.get("passthrough_input_index"), int)
                        else None,
                    }
                )
            outputs = []
            for item in sg.get("outputs") or []:
                if not isinstance(item, dict):
                    continue
                inner_source = item.get("inner_source")
                if (
                    isinstance(inner_source, list)
                    and len(inner_source) == 2
                    and isinstance(inner_source[1], int)
                ):
                    inner_source = [str(inner_source[0]), inner_source[1]]
                else:
                    inner_source = None
                outputs.append(
                    {
                        "name": str(item.get("name") or ""),
                        "type": str(item.get("type") or "*"),
                        "inner_source": inner_source,
                        "passthrough_input_index": item.get("passthrough_input_index")
                        if isinstance(item.get("passthrough_input_index"), int)
                        else None,
                    }
                )
            subgraphs[str(wrapper_id)] = {
                "wrapper_id": str(wrapper_id),
                "inner_nodes": inner_nodes,
                "inputs": inputs,
                "outputs": outputs,
            }

    qgm_targets = {}
    if isinstance(raw.get("qgm_targets"), dict):
        for slot_node_id, mapping in raw["qgm_targets"].items():
            if not isinstance(mapping, dict):
                continue
            cleaned_map = {}
            for member_id, target in mapping.items():
                if not isinstance(target, dict):
                    continue
                cleaned_map[str(member_id)] = {
                    "exec_ids": [str(eid) for eid in (target.get("exec_ids") or [])],
                    "wrapper_ids": [
                        str(wid) for wid in (target.get("wrapper_ids") or [])
                    ],
                }
            qgm_targets[str(slot_node_id)] = cleaned_map

    return {"nodes": nodes, "subgraphs": subgraphs, "qgm_targets": qgm_targets}


def _find_bypass_input_slot(
    inputs_meta: list,
    outputs_meta: list,
    out_idx: int,
    available_inputs: dict | None = None,
):
    if not inputs_meta:
        return None
    if not (0 <= out_idx < len(outputs_meta)):
        return inputs_meta[0] if len(inputs_meta) == 1 else None

    out_meta = outputs_meta[out_idx]
    out_type = str(out_meta.get("type") or "*")
    out_name = str(out_meta.get("name") or "").strip().lower()

    def is_compat(in_type: str) -> bool:
        return in_type == out_type or in_type == "*" or out_type == "*"

    def is_linked(in_name: str) -> bool:
        if available_inputs is None:
            return True
        return _is_link(available_inputs.get(in_name))

    # 1. 优先匹配端口名与类型完全一致的输入（如 ControlNetApplyAdvanced 的 positive/negative）
    if out_name:
        for item in inputs_meta:
            if str(item.get("name") or "").strip().lower() == out_name and is_compat(
                str(item.get("type") or "*")
            ):
                return item

    # 2. 按同类型顺序匹配第 K 个输出 -> 第 K 个同类型输入
    exact_type_inputs = [
        item for item in inputs_meta if str(item.get("type") or "*") == out_type
    ]
    if exact_type_inputs:
        ordinal = sum(
            1
            for idx in range(out_idx)
            if str(outputs_meta[idx].get("type") or "*") == out_type
        )
        if ordinal < len(exact_type_inputs):
            return exact_type_inputs[ordinal]

    # 3. 回退到首个已连接的兼容类型输入
    for item in inputs_meta:
        if is_compat(str(item.get("type") or "*")) and is_linked(
            str(item.get("name") or "")
        ):
            return item
    for item in inputs_meta:
        if is_compat(str(item.get("type") or "*")):
            return item
    return None


def _compile_prompt_with_groups(
    prompt: dict, topology: dict, config: dict, slots_data: dict
) -> None:
    qgm_slots = [
        slot
        for slot in (config or {}).get("slots", [])
        if slot.get("type") == "quick_group_manager"
    ]
    if not qgm_slots:
        return

    topology = topology if isinstance(topology, dict) else {}
    nodes_meta = topology.get("nodes") or {}
    subgraphs = topology.get("subgraphs") or {}
    qgm_targets = topology.get("qgm_targets") or {}

    exec_modes: dict[str, int] = {}
    wrapper_modes: dict[str, int] = {}

    for slot in qgm_slots:
        node_id = slot["node_id"]
        field = slot["field"]
        supplied = (
            isinstance(slots_data.get(node_id), dict) and field in slots_data[node_id]
        )
        raw_state = slots_data[node_id][field] if supplied else slot.get("default_val")
        state = _normalize_qgm_state(raw_state)
        target_map = qgm_targets.get(node_id) or {}

        for group in state["groups"]:
            for member in group["nodes"]:
                member_id = member["id"]
                mode = member["mode"]
                target = target_map.get(member_id)
                if target:
                    for eid in target.get("exec_ids") or []:
                        exec_modes[eid] = mode
                    for wid in target.get("wrapper_ids") or []:
                        wrapper_modes[wid] = mode
                elif member_id in prompt:
                    exec_modes[member_id] = mode
                elif member_id in subgraphs:
                    wrapper_modes[member_id] = mode

    removed_nodes = {nid for nid, mode in exec_modes.items() if mode in (2, 4)}
    bypassed_wrappers: list[tuple[str, dict]] = []
    wrapper_inner_sets: dict[str, set[str]] = {
        wid: set(sg.get("inner_nodes") or []) for wid, sg in subgraphs.items()
    }

    # 由外层到内层排序 Subgraph 包装节点
    for wid, w_mode in sorted(
        wrapper_modes.items(), key=lambda item: (item[0].count(":"), len(item[0]))
    ):
        if w_mode not in (2, 4):
            continue
        sg = subgraphs.get(wid)
        if not sg:
            continue
        for inner_id in sg.get("inner_nodes") or []:
            removed_nodes.add(inner_id)
            if w_mode == 2:
                exec_modes[inner_id] = 2
        if w_mode == 4:
            bypassed_wrappers.append((wid, sg))

    if not removed_nodes and not bypassed_wrappers:
        return

    def resolve_link(
        src_node_id: str, src_slot_idx: int, consumer_id: str, visited: set
    ):
        visit_key = (src_node_id, src_slot_idx)
        if visit_key in visited:
            return None
        next_visited = visited | {visit_key}

        # 1. 若源节点位于某个“对当前消费节点而言处于外层且被旁路的 Subgraph”内，则从该子图外部输入旁路穿过
        for wid, sg in bypassed_wrappers:
            if consumer_id in wrapper_inner_sets.get(wid, ()):
                continue
            sg_outputs = sg.get("outputs") or []
            sg_inputs = sg.get("inputs") or []
            for out_idx, out_meta in enumerate(sg_outputs):
                inner_src = out_meta.get("inner_source")
                if inner_src == [src_node_id, src_slot_idx]:
                    matched_in = _find_bypass_input_slot(sg_inputs, sg_outputs, out_idx)
                    if matched_in and matched_in.get("upstream"):
                        up_id, up_slot = matched_in["upstream"]
                        return resolve_link(
                            str(up_id), int(up_slot), consumer_id, next_visited
                        )
                    return None

        src_mode = exec_modes.get(src_node_id, 0)
        if src_mode == 2:
            return None

        if src_mode == 4:
            node_meta = nodes_meta.get(src_node_id)
            prompt_node = prompt.get(src_node_id)
            if not isinstance(node_meta, dict) or not isinstance(prompt_node, dict):
                return None
            prompt_inputs = prompt_node.get("inputs") or {}
            matched_in = _find_bypass_input_slot(
                node_meta.get("inputs") or [],
                node_meta.get("outputs") or [],
                src_slot_idx,
                available_inputs=prompt_inputs,
            )
            if not matched_in:
                return None
            upstream = prompt_inputs.get(matched_in.get("name"))
            if _is_link(upstream):
                return resolve_link(
                    str(upstream[0]), int(upstream[1]), consumer_id, next_visited
                )
            return None

        if src_node_id in removed_nodes:
            return None
        return [src_node_id, src_slot_idx]

    for node_id in list(prompt.keys()):
        if node_id in removed_nodes:
            continue
        node = prompt.get(node_id)
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue

        node_meta = nodes_meta.get(node_id) or {}
        fallback_map = {
            item.get("name"): item.get("fallback")
            for item in (node_meta.get("inputs") or [])
            if isinstance(item, dict) and item.get("has_fallback")
        }

        for input_name, val in list(inputs.items()):
            if not _is_link(val):
                continue
            resolved = resolve_link(str(val[0]), int(val[1]), node_id, set())
            if resolved is not None:
                inputs[input_name] = resolved
            elif input_name in fallback_map:
                inputs[input_name] = copy.deepcopy(fallback_map[input_name])
            else:
                del inputs[input_name]

    for node_id in removed_nodes:
        prompt.pop(node_id, None)


def _clean_targets(value):
    if not isinstance(value, list):
        return None
    targets = []
    seen = set()
    for raw in value:
        if not isinstance(raw, dict):
            continue
        node_id = str(raw.get("node_id", "")).strip()
        field = str(raw.get("field", "")).strip()
        if not node_id or not field:
            continue
        key = (node_id, field)
        if key in seen:
            continue
        seen.add(key)
        targets.append({"node_id": node_id, "field": field})
        if len(targets) >= MAX_SLOT_TARGETS:
            break
    return targets or None


def _slot_targets(slot: dict):
    targets = slot.get("targets")
    if isinstance(targets, list) and targets:
        return [(target["node_id"], target["field"]) for target in targets]
    return [(slot["node_id"], slot["field"])]


def _plain_slot_value(slot: dict, value):
    if slot["type"] == "lm_loras":
        return value.get("__value__", []) if isinstance(value, dict) else []
    if slot["type"] == "pv_tiles":
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return []
    if slot["type"] == "resolution":
        try:
            return _normalize_resolution_state(value)
        except ValueError:
            return _default_resolution_state()
    if slot["type"] == "quick_group_manager":
        return _normalize_qgm_state(value)
    return value


def _is_link(value) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[1], int)
        and not isinstance(value[1], bool)
        and isinstance(value[0], (str, int))
    )


def _slot_token(node_id: str, field: str) -> str:
    return f"slot:{node_id}::{field}"


def _divider_token(divider_id: str) -> str:
    return f"divider:{divider_id}"


def _clean_collections(raw_collections) -> list:
    collections = []
    seen = set()
    if isinstance(raw_collections, list):
        for raw in raw_collections[:64]:
            if not isinstance(raw, dict):
                continue
            cid = str(raw.get("id") or "").strip()[:64]
            if not cid or cid == "main" or cid in seen:
                continue
            seen.add(cid)
            title = str(raw.get("title") or "").strip()[:60] or "未命名集合"
            try:
                collapsed = _as_bool(
                    raw.get("collapsed", True), f"集合 {title} 的 collapsed"
                )
            except ValueError:
                collapsed = True
            collections.append(
                {
                    "id": cid,
                    "title": title,
                    "collapsed": collapsed,
                }
            )
    if not collections:
        collections.append(
            {
                "id": DEFAULT_COLLECTION_ID,
                "title": DEFAULT_COLLECTION_TITLE,
                "collapsed": True,
            }
        )
    return collections


def _resolve_group(
    raw_group, slot_type: str | None, valid_cids: set, default_cid: str
) -> str:
    group = str(raw_group or "").strip()
    if group == "main" or group in valid_cids:
        return group
    if slot_type in MAIN_GROUP_TYPES:
        return "main"
    return default_cid


def _clean_dividers(raw_dividers, valid_cids: set, default_cid: str) -> list:
    if not isinstance(raw_dividers, list):
        return []
    dividers = []
    seen = set()
    for raw in raw_dividers[:128]:
        if not isinstance(raw, dict):
            continue
        did = str(raw.get("id") or "").strip()[:64] or f"div_{uuid.uuid4().hex[:8]}"
        if did in seen:
            continue
        seen.add(did)
        group = _resolve_group(raw.get("group"), None, valid_cids, default_cid)
        label = str(raw.get("label") or "").strip()[:80]
        dividers.append(
            {
                "id": did,
                "group": group,
                "label": label,
            }
        )
    return dividers


def _clean_item_order(raw_order, slots: list, dividers: list) -> list:
    slot_tokens = [_slot_token(slot["node_id"], slot["field"]) for slot in slots]
    divider_tokens = [_divider_token(div["id"]) for div in dividers]
    valid_tokens = set(slot_tokens) | set(divider_tokens)

    ordered = []
    seen = set()
    if isinstance(raw_order, list):
        for raw in raw_order:
            token = str(raw or "").strip()
            if token in valid_tokens and token not in seen:
                seen.add(token)
                ordered.append(token)
    for token in slot_tokens + divider_tokens:
        if token not in seen:
            seen.add(token)
            ordered.append(token)
    return ordered


def _clean_slot(raw: dict, valid_cids: set, default_cid: str) -> dict:
    node_id = str(raw.get("node_id", "")).strip()
    field = str(raw.get("field", "")).strip()
    if not node_id or not field:
        raise ValueError("每个槽位都必须包含 node_id 与 field")

    slot_type = str(raw.get("type", "text"))
    default_candidate = _resolution_state_candidate(raw.get("default_val"))
    if (
        slot_type != "resolution"
        and field == "resolution_json"
        and default_candidate is not None
    ):
        slot_type = "resolution"
    if slot_type not in SLOT_TYPES:
        slot_type = "text"

    slot = {
        "node_id": node_id,
        "field": field,
        "label": str(raw.get("label") or field)[:120],
        "type": slot_type,
        "group": _resolve_group(raw.get("group"), slot_type, valid_cids, default_cid),
        "default_val": copy.deepcopy(raw.get("default_val")),
    }
    if raw.get("node_title"):
        slot["node_title"] = str(raw["node_title"])
    if raw.get("value_kind") in {"int", "float"}:
        slot["value_kind"] = raw["value_kind"]
    for key in ("min", "max", "step"):
        if raw.get(key) is not None:
            slot[key] = raw[key]
    if isinstance(raw.get("options"), list):
        slot["options"] = copy.deepcopy(raw["options"])
    if slot_type == "resolution":
        default_source = (
            default_candidate
            if default_candidate is not None
            else raw.get("default_val")
        )
        try:
            slot["default_val"] = _normalize_resolution_state(default_source)
        except ValueError:
            slot["default_val"] = _default_resolution_state()
        presets_value = raw.get("presets")
        if not isinstance(presets_value, list) and default_candidate is not None:
            presets_value = default_candidate.get("presets")
        alignments_value = raw.get("alignments")
        if not isinstance(alignments_value, list) and default_candidate is not None:
            alignments_value = default_candidate.get("alignments")
        limits_value = raw.get("canvas_limits")
        if not isinstance(limits_value, list) and default_candidate is not None:
            limits_value = default_candidate.get("canvas_limits")
        slot["presets"] = _clean_resolution_presets(presets_value)
        slot["alignments"] = _clean_resolution_choices(
            alignments_value, RESOLUTION_ALIGNMENTS, RESOLUTION_ALIGNMENTS
        )
        slot["canvas_limits"] = _clean_resolution_choices(
            limits_value, RESOLUTION_CANVAS_LIMITS, RESOLUTION_CANVAS_LIMITS
        )
    if slot_type == "quick_group_manager":
        try:
            slot["default_val"] = _normalize_qgm_state(raw.get("default_val"))
        except ValueError:
            slot["default_val"] = _normalize_qgm_state({})
    targets = _clean_targets(raw.get("targets"))
    if targets and slot_type != "quick_group_manager":
        slot["targets"] = targets
    return slot


def _clean_config(raw: dict) -> dict:
    slots = raw.get("slots", [])
    if not isinstance(slots, list):
        raise ValueError("pocket_config.slots 必须是数组")

    collections = _clean_collections(raw.get("collections"))
    valid_cids = {c["id"] for c in collections}
    default_cid = collections[0]["id"]

    cleaned_slots = []
    seen = set()
    for raw_slot in slots:
        if not isinstance(raw_slot, dict):
            continue
        slot = _clean_slot(raw_slot, valid_cids, default_cid)
        key = (slot["node_id"], slot["field"])
        if key in seen:
            continue
        seen.add(key)
        cleaned_slots.append(slot)

    dividers = _clean_dividers(raw.get("dividers"), valid_cids, default_cid)
    item_order = _clean_item_order(raw.get("item_order"), cleaned_slots, dividers)

    config = {
        "version": CONFIG_VERSION,
        "display_title": str(raw.get("display_title") or "ComfyUI 工作流")[:120],
        "output_node_id": None,
        "collections": collections,
        "slots": cleaned_slots,
        "dividers": dividers,
        "item_order": item_order,
    }
    output_node_id = raw.get("output_node_id")
    if output_node_id is not None and str(output_node_id).strip():
        config["output_node_id"] = str(output_node_id)
    if raw.get("output_node_title"):
        config["output_node_title"] = str(raw["output_node_title"])[:120]
    return config


def _merge_existing_layout(existing_config: dict, incoming_config: dict) -> dict:
    collections = copy.deepcopy(
        existing_config.get("collections") or incoming_config["collections"]
    )
    valid_cids = {c["id"] for c in collections if isinstance(c, dict) and c.get("id")}
    default_cid = collections[0]["id"] if collections else DEFAULT_COLLECTION_ID

    existing_slots = {
        (slot["node_id"], slot["field"]): slot
        for slot in existing_config.get("slots", [])
        if isinstance(slot, dict)
    }
    merged_slots = []
    for raw_slot in incoming_config.get("slots", []):
        slot = copy.deepcopy(raw_slot)
        prev = existing_slots.get((slot["node_id"], slot["field"]))
        if prev:
            if prev.get("label"):
                slot["label"] = prev["label"]
            prev_group = prev.get("group")
            if prev_group == "main" or prev_group in valid_cids:
                slot["group"] = prev_group
        else:
            slot["group"] = (
                "main" if slot.get("type") in MAIN_GROUP_TYPES else default_cid
            )
        merged_slots.append(slot)

    merged_raw = {
        "display_title": incoming_config.get("display_title"),
        "output_node_id": incoming_config.get("output_node_id"),
        "output_node_title": incoming_config.get("output_node_title"),
        "collections": collections,
        "slots": merged_slots,
        "dividers": copy.deepcopy(existing_config.get("dividers", [])),
        "item_order": copy.deepcopy(existing_config.get("item_order", [])),
    }
    # 按新槽位集合和原有顺序重整 item_order，确保新增槽位按默认归属进入对应集合末尾
    cleaned = _clean_config(merged_raw)
    if valid_cids and default_cid:
        return cleaned
    return cleaned


def _coerce_value(slot: dict, value):
    slot_type = slot["type"]

    if slot_type in {"prompt", "negative", "text"}:
        return "" if value is None else str(value)

    if slot_type == "toggle":
        return _as_bool(value, slot["label"])

    if slot_type == "lm_loras":
        return _coerce_lora_entries(value)

    if slot_type == "pv_tiles":
        return _coerce_tile_entries(value)

    if slot_type == "resolution":
        return _coerce_resolution_json(value)

    if slot_type == "quick_group_manager":
        return _normalize_qgm_state(value)

    if slot_type in {"seed", "slider", "number"}:
        if isinstance(value, bool) or value is None or value == "":
            raise ValueError(f"{slot['label']} 必须是数字")
        if (
            slot.get("value_kind") == "float"
            or slot_type == "slider"
            and any(
                isinstance(slot.get(key), float) and not float(slot[key]).is_integer()
                for key in ("min", "max", "step")
            )
        ):
            try:
                return float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{slot['label']} 必须是数字") from None
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{slot['label']} 必须是整数") from None

    if slot_type == "combo":
        options = slot.get("options") or []
        for option in options:
            if str(option) == str(value):
                return option
        return value

    return value


def _random_seed() -> int:
    return random.randint(1, MAX_SEED)


def _format_lora_strength(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 1.0
    text = f"{number:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _lora_syntax(entries) -> str:
    if isinstance(entries, dict):
        entries = entries.get("__value__", [])
    if not isinstance(entries, list):
        return ""
    parts = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name or entry.get("active") is False:
            continue
        strength = _format_lora_strength(entry.get("strength", 1.0))
        clip = _format_lora_strength(
            entry.get("clipStrength", entry.get("strength", 1.0))
        )
        parts.append(
            f"<lora:{name}:{strength}>"
            if strength == clip
            else f"<lora:{name}:{strength}:{clip}>"
        )
    return " ".join(parts)


def _sync_lora_text_input(inputs: dict, value) -> None:
    if not isinstance(inputs, dict):
        return
    current = inputs.get("text")
    if not isinstance(current, str):
        return
    next_text = _lora_syntax(value)
    if current != next_text:
        inputs["text"] = next_text


def _inject_slots(
    prompt: dict,
    config: dict,
    slots_data: dict,
    randomize_seed: bool = True,
    coerced: bool = False,
) -> list:
    skipped = []
    for slot in config["slots"]:
        if slot.get("type") == "quick_group_manager":
            continue
        node_id = slot["node_id"]
        field = slot["field"]
        supplied = (
            isinstance(slots_data.get(node_id), dict) and field in slots_data[node_id]
        )

        usable = []
        for target_node_id, target_field in _slot_targets(slot):
            node = prompt.get(target_node_id)
            if not isinstance(node, dict):
                if supplied:
                    skipped.append(
                        f"{slot['label']}（节点 {target_node_id} 不在当前模板）"
                    )
                continue
            inputs = node.get("inputs")
            if not isinstance(inputs, dict) and slot["type"] == "resolution":
                inputs = {}
                node["inputs"] = inputs
            if not isinstance(inputs, dict):
                if supplied:
                    skipped.append(
                        f"{slot['label']}（节点 {target_node_id} 缺少 inputs）"
                    )
                continue
            if target_field not in inputs and not (
                slot["type"] == "resolution" and target_field == "resolution_json"
            ):
                if supplied:
                    skipped.append(
                        f"{slot['label']}（节点 {target_node_id} 缺少 {target_field}）"
                    )
                continue
            if supplied and target_field in inputs and _is_link(inputs[target_field]):
                skipped.append(f"{slot['label']}（{target_field} 已被连线）")
                continue
            usable.append((inputs, target_field))

        if supplied and not usable:
            skipped.append(f"{slot['label']}（没有可写入的目标）")
            continue

        value = None
        if supplied:
            if coerced:
                value = slots_data[node_id][field]
            else:
                try:
                    value = _coerce_value(slot, slots_data[node_id][field])
                except ValueError as err:
                    raise ValueError(f"{slot['label']}：{err}") from None

        seed_value = None
        for inputs, target_field in usable:
            if supplied:
                inputs[target_field] = value
                if slot["type"] == "lm_loras":
                    _sync_lora_text_input(inputs, value)
            if randomize_seed and slot["type"] == "seed" and inputs[target_field] == -1:
                if seed_value is None:
                    seed_value = _random_seed()
                inputs[target_field] = seed_value
    return skipped


async def _config_response() -> web.Response:
    with _state_lock:
        config = copy.deepcopy(_state["config"])
        updated_at = _state["updated_at"]
    return web.json_response(
        {
            "config": config,
            "has_template": config is not None,
            "updated_at": updated_at,
        }
    )


def _static_file(tail: str, cache: bool) -> web.FileResponse:
    root = DIST_DIR.resolve()
    target = (root / tail).resolve()
    if not target.is_relative_to(root):
        raise web.HTTPNotFound()
    if not target.is_file():
        raise web.HTTPNotFound()

    response = web.FileResponse(target)
    if cache:
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        response.headers["Cache-Control"] = "no-cache"
    if target.name == "sw.js":
        response.headers["Service-Worker-Allowed"] = "/pocket/"
    return response


def _missing_build_response() -> web.Response:
    return web.Response(
        status=503,
        text="PocketNAI 前端尚未构建，请在 mobile_web 目录执行 npm install && npm run build。",
        content_type="text/plain",
    )


def _write_json_atomic(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp_path, path)


def _read_json_file(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


class WorkflowStore:
    lock = threading.RLock()

    @staticmethod
    def _safe_id(title: str) -> str:
        cleaned = re.sub(r'[\x00-\x1f\x7f\\/*?:"<>|]+', "_", str(title or ""))
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        cleaned = re.sub(r"[^\w\-. ]+", "_", cleaned, flags=re.UNICODE)
        cleaned = cleaned.strip(" ._")
        if not cleaned:
            return "default_workflow"
        cleaned = cleaned[:WORKFLOW_ID_MAX_LENGTH].strip(" ._") or "default_workflow"
        if cleaned.casefold() in WINDOWS_RESERVED_NAMES:
            cleaned = f"wf_{cleaned}"
        return cleaned.casefold()

    @classmethod
    def _path(cls, file_id: str) -> Path:
        return WORKFLOWS_DIR / f"{file_id}.json"

    @classmethod
    def _find_target(cls, file_id: str) -> Path | None:
        raw_id = str(file_id or "").strip()
        candidates = []
        if (
            raw_id
            and not raw_id.startswith(".")
            and not re.search(r'[\\/*?:"<>|]', raw_id)
        ):
            candidates.append(raw_id)
        normalized_id = cls._safe_id(raw_id)
        if normalized_id not in candidates:
            candidates.append(normalized_id)

        return next(
            (
                cls._path(candidate)
                for candidate in candidates
                if cls._path(candidate).is_file()
            ),
            None,
        )

    @classmethod
    def save(
        cls,
        title: str,
        api_prompt: dict,
        config: dict,
        updated_at: str,
        graph_topology: dict | None = None,
    ) -> str:
        file_id = cls._safe_id(title)
        payload = {
            "id": file_id,
            "title": str(title or config.get("display_title") or file_id)[:120],
            "api_prompt": api_prompt,
            "pocket_config": config,
            "graph_topology": graph_topology
            if isinstance(graph_topology, dict)
            else {},
            "updated_at": updated_at,
        }
        with cls.lock:
            _write_json_atomic(cls._path(file_id), payload)
            _write_json_atomic(ACTIVE_META_FILE, {"active_id": file_id})
        return file_id

    @classmethod
    def list_all(cls) -> list:
        if not WORKFLOWS_DIR.is_dir():
            return []
        results = []
        for path in WORKFLOWS_DIR.glob("*.json"):
            if path.name.startswith(("_", ".")):
                continue
            data = _read_json_file(path)
            if not isinstance(data, dict):
                continue
            config = data.get("pocket_config")
            if not isinstance(config, dict):
                config = {}
            slots = config.get("slots")
            if not isinstance(slots, list):
                slots = []
            results.append(
                {
                    "id": str(data.get("id") or path.stem),
                    "title": str(
                        data.get("title") or config.get("display_title") or path.stem
                    ),
                    "slots_count": len(slots),
                    "updated_at": str(data.get("updated_at") or ""),
                }
            )
        results.sort(key=lambda item: (item["updated_at"], item["title"]), reverse=True)
        return results

    @classmethod
    def active_id(cls) -> str | None:
        data = _read_json_file(ACTIVE_META_FILE)
        if not isinstance(data, dict):
            return None
        active = str(data.get("active_id") or "").strip()
        return active or None

    @classmethod
    def mark_active(cls, file_id: str) -> None:
        with cls.lock:
            _write_json_atomic(ACTIVE_META_FILE, {"active_id": str(file_id)})

    @classmethod
    def read(cls, file_id: str) -> dict:
        target = cls._find_target(file_id)
        if target is None:
            raise FileNotFoundError(f"找不到工作流: {file_id}")
        cleaned_id = target.stem
        data = _read_json_file(target)
        if not isinstance(data, dict):
            raise ValueError(f"工作流文件不是合法 JSON: {target.name}")

        api_prompt = data.get("api_prompt")
        raw_config = data.get("pocket_config")
        if not isinstance(api_prompt, dict):
            raise ValueError(f"工作流缺少 api_prompt: {target.name}")
        if not isinstance(raw_config, dict):
            raise ValueError(f"工作流缺少 pocket_config: {target.name}")

        try:
            config = _clean_config(raw_config)
        except ValueError as err:
            raise ValueError(f"工作流槽位数据损坏: {err}") from None

        return {
            "id": cleaned_id,
            "title": str(data.get("title") or config["display_title"])[:120],
            "api_prompt": api_prompt,
            "pocket_config": config,
            "graph_topology": data.get("graph_topology")
            if isinstance(data.get("graph_topology"), dict)
            else {},
            "updated_at": str(data.get("updated_at") or ""),
        }

    @classmethod
    def load(cls, file_id: str) -> dict:
        workflow = cls.read(file_id)
        with cls.lock:
            _write_json_atomic(ACTIVE_META_FILE, {"active_id": workflow["id"]})
        return workflow

    @classmethod
    def update_layout(
        cls,
        file_id: str,
        raw_collections,
        raw_slots,
        raw_dividers,
        raw_item_order,
        updated_at: str,
    ) -> dict:
        with cls.lock:
            workflow = cls.read(file_id)
            cleaned_id = workflow["id"]
            config = workflow["pocket_config"]

            patch_map = {}
            if isinstance(raw_slots, list):
                for item in raw_slots:
                    if not isinstance(item, dict):
                        continue
                    nid = str(item.get("node_id") or "").strip()
                    fld = str(item.get("field") or "").strip()
                    if nid and fld:
                        patch_map[(nid, fld)] = item

            updated_slots = []
            for slot in config.get("slots", []):
                next_slot = copy.deepcopy(slot)
                patch = patch_map.get((next_slot["node_id"], next_slot["field"]))
                if patch:
                    if isinstance(patch.get("label"), str):
                        trimmed = patch["label"].strip()[:120]
                        if trimmed:
                            next_slot["label"] = trimmed
                    if "group" in patch:
                        next_slot["group"] = patch.get("group")
                updated_slots.append(next_slot)

            merged_raw = {
                "display_title": config.get("display_title"),
                "output_node_id": config.get("output_node_id"),
                "output_node_title": config.get("output_node_title"),
                "collections": raw_collections
                if isinstance(raw_collections, list)
                else config.get("collections"),
                "slots": updated_slots,
                "dividers": raw_dividers
                if isinstance(raw_dividers, list)
                else config.get("dividers"),
                "item_order": raw_item_order
                if isinstance(raw_item_order, list)
                else config.get("item_order"),
            }
            next_config = _clean_config(merged_raw)

            payload = {
                "id": cleaned_id,
                "title": workflow["title"],
                "api_prompt": workflow["api_prompt"],
                "pocket_config": next_config,
                "graph_topology": workflow.get("graph_topology", {}),
                "updated_at": updated_at,
            }
            _write_json_atomic(cls._path(cleaned_id), payload)
            return {
                "id": cleaned_id,
                "title": workflow["title"],
                "api_prompt": workflow["api_prompt"],
                "pocket_config": next_config,
                "updated_at": updated_at,
            }

    @classmethod
    def delete(cls, file_id: str) -> dict:
        target = cls._find_target(file_id)
        if target is None:
            raise FileNotFoundError(f"找不到工作流: {file_id}")

        cleaned_id = target.stem
        with cls.lock:
            try:
                target.unlink(missing_ok=True)
            except OSError as err:
                raise OSError(f"删除工作流文件失败: {err}") from err

            active = cls.active_id()
            is_active_deleted = active == cleaned_id

            if not is_active_deleted:
                return {
                    "deleted_id": cleaned_id,
                    "active_id": active,
                    "active_changed": False,
                }

            remaining = cls.list_all()
            if remaining:
                next_active_id = remaining[0]["id"]
                next_workflow = cls.load(next_active_id)
                with _state_lock:
                    _state["api_prompt"] = next_workflow["api_prompt"]
                    _state["config"] = next_workflow["pocket_config"]
                    _state["graph_topology"] = next_workflow.get("graph_topology", {})
                    _state["updated_at"] = next_workflow["updated_at"]
                sync_payload = {
                    "title": next_workflow["pocket_config"]["display_title"],
                    "slots": len(next_workflow["pocket_config"]["slots"]),
                    "updated_at": next_workflow["updated_at"],
                }
                PromptServer.instance.send_sync("pocket:template_synced", sync_payload)
                return {
                    "deleted_id": cleaned_id,
                    "active_id": next_active_id,
                    "active_changed": True,
                    "new_active": sync_payload,
                }

            ACTIVE_META_FILE.unlink(missing_ok=True)
            with _state_lock:
                _state["api_prompt"] = None
                _state["config"] = None
                _state["graph_topology"] = {}
                _state["updated_at"] = None
            PromptServer.instance.send_sync(
                "pocket:template_synced",
                {"title": None, "slots": 0, "updated_at": None},
            )
            return {
                "deleted_id": cleaned_id,
                "active_id": None,
                "active_changed": True,
                "new_active": None,
            }

    @classmethod
    def restore_active(cls) -> dict | None:
        candidates = []
        active_id = cls.active_id()
        if active_id:
            candidates.append(active_id)
        candidates.extend(item["id"] for item in cls.list_all())
        for file_id in dict.fromkeys(candidates):
            try:
                return cls.load(file_id)
            except (FileNotFoundError, ValueError) as err:
                logger.warning("PocketNAI 跳过无法恢复的工作流 %s：%s", file_id, err)
        return None


def _restore_active_workflow() -> None:
    try:
        restored = WorkflowStore.restore_active()
    except Exception:
        logger.exception("PocketNAI 恢复活动工作流时发生异常")
        return
    if not restored:
        return
    cfg = restored["pocket_config"]
    with _state_lock:
        _state["api_prompt"] = restored["api_prompt"]
        _state["config"] = cfg
        _state["graph_topology"] = restored.get("graph_topology", {})
        _state["updated_at"] = restored["updated_at"]
    logger.info(
        "PocketNAI 已恢复活跃工作流「%s」（%d 个槽位）",
        cfg["display_title"],
        len(cfg["slots"]),
    )


def _store_workflow_safely(
    api_prompt: dict,
    config: dict,
    updated_at: str,
    graph_topology: dict | None = None,
) -> str | None:
    try:
        return WorkflowStore.save(
            config["display_title"],
            api_prompt,
            config,
            updated_at,
            graph_topology=graph_topology,
        )
    except Exception:
        logger.exception(
            "PocketNAI 工作流落盘失败（标题「%s」）", config.get("display_title")
        )
        return None


def _resolve_image_path(request: web.Request) -> Path | None:
    filename = request.query.get("filename", "")
    subfolder = request.query.get("subfolder", "")
    folder_type = request.query.get("type", "output")

    if not filename or ".." in filename or ".." in subfolder:
        return None

    subfolder = subfolder.replace("\\", "/").lstrip("/")

    if folder_paths is not None:
        try:
            full_path = folder_paths.get_annotated_filepath(filename)
            if full_path and os.path.isfile(full_path):
                return Path(full_path)
        except Exception:
            pass

        base_dir = None
        if folder_type == "input":
            base_dir = folder_paths.get_input_directory()
        elif folder_type == "temp":
            base_dir = folder_paths.get_temp_directory()
        else:
            base_dir = folder_paths.get_output_directory()

        if base_dir:
            target = (Path(base_dir) / subfolder / filename).resolve()
            base_root = Path(base_dir).resolve()
            if target.is_relative_to(base_root) and target.is_file():
                return target

    return None


_restore_active_workflow()

_lora_meta_cache: dict[str, tuple[tuple, dict]] = {}
_lora_meta_lock = threading.Lock()


def _lora_identifier(name: str) -> str:
    normalized = str(name or "").replace("\\", "/")
    lowered = normalized.lower()
    for ext in LORA_FILE_EXTS:
        if lowered.endswith(ext):
            return normalized[: -len(ext)]
    return normalized


def _lora_preview_url(preview_rel: str) -> str:
    return f"/pocket/api/lora_preview?name={quote(preview_rel)}"


def _first_text(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _iter_metadata_sources(meta: dict):
    yield meta
    for key in ("civitai", "modelVersion", "model", "version"):
        nested = meta.get(key)
        if isinstance(nested, dict):
            yield nested


def _extract_trigger_words(meta: dict) -> list:
    words: list[str] = []
    seen = set()
    for source in _iter_metadata_sources(meta):
        for key in (
            "trainedWords",
            "trigger_words",
            "triggerWords",
            "activation_text",
            "activationText",
        ):
            raw = source.get(key)
            if isinstance(raw, str):
                raw = re.split(r"[,\n;，；]", raw)
            if not isinstance(raw, list):
                continue
            for item in raw:
                word = str(item).strip()
                if not word or word in seen:
                    continue
                seen.add(word)
                words.append(word)
                if len(words) >= MAX_TRIGGER_WORDS:
                    return words
    return words


def _extract_preferred_weight(meta: dict) -> float:
    for source in _iter_metadata_sources(meta):
        for key in (
            "preferredWeight",
            "preferred_weight",
            "recommended_weight",
            "weight",
        ):
            candidate = source.get(key)
            if candidate is None or isinstance(candidate, bool):
                continue
            try:
                return round(float(candidate), 2)
            except (TypeError, ValueError):
                continue
        tips = source.get("usage_tips") or source.get("usageTips")
        if isinstance(tips, str):
            try:
                tips = json.loads(tips)
            except (json.JSONDecodeError, TypeError):
                tips = None
        if isinstance(tips, dict):
            for key in ("strength", "clipStrength", "weight"):
                candidate = tips.get(key)
                if candidate is None or isinstance(candidate, bool):
                    continue
                try:
                    return round(float(candidate), 2)
                except (TypeError, ValueError):
                    continue
    return 1.0


def _extract_base_model(meta: dict) -> str | None:
    for source in _iter_metadata_sources(meta):
        for key in ("base_model", "baseModel"):
            value = _first_text(source.get(key))
            if value:
                return value
    return None


def _read_lora_sidecar(meta_path: Path) -> dict | None:
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _lora_cache_signature(full_path: Path) -> tuple:
    try:
        return (full_path.stat().st_mtime_ns, full_path.parent.stat().st_mtime_ns)
    except OSError:
        return (0, 0)


def _empty_lora_info(lora_name: str) -> dict:
    normalized = str(lora_name or "").replace("\\", "/")
    folder = posixpath.dirname(normalized)
    return {
        "name": _lora_identifier(normalized),
        "file_name": normalized,
        "base_name": Path(normalized).stem,
        "folder": folder,
        "has_meta": False,
        "trigger_words": [],
        "preferred_weight": 1.0,
        "base_model": None,
        "preview_url": None,
    }


def _inspect_lora_metadata(lora_name: str) -> dict:
    info = _empty_lora_info(lora_name)
    if folder_paths is None:
        return info

    try:
        full_path = folder_paths.get_full_path("loras", str(lora_name))
    except Exception:
        logger.exception("PocketNAI 解析 LoRA 路径失败：%s", lora_name)
        return info
    if not full_path or not os.path.isfile(full_path):
        return info

    path = Path(full_path)
    signature = _lora_cache_signature(path)
    with _lora_meta_lock:
        cached = _lora_meta_cache.get(str(lora_name))
    if cached and cached[0] == signature:
        return copy.deepcopy(cached[1])

    directory = posixpath.dirname(str(lora_name).replace("\\", "/"))

    def sidecar_relative(file_name: str) -> str:
        return f"{directory}/{file_name}" if directory else file_name

    for ext in PREVIEW_EXTS:
        candidate = path.with_name(f"{path.stem}{ext}")
        if candidate.is_file():
            info["preview_url"] = _lora_preview_url(sidecar_relative(candidate.name))
            break

    for ext in METADATA_EXTS:
        candidate = path.with_name(f"{path.stem}{ext}")
        if not candidate.is_file():
            continue
        meta = _read_lora_sidecar(candidate)
        if meta is None:
            continue
        info["has_meta"] = True
        info["trigger_words"] = _extract_trigger_words(meta)
        info["preferred_weight"] = _extract_preferred_weight(meta)
        info["base_model"] = _extract_base_model(meta)
        break

    with _lora_meta_lock:
        _lora_meta_cache[str(lora_name)] = (signature, info)
    return copy.deepcopy(info)


def _build_lora_list() -> list:
    if folder_paths is None:
        return []
    try:
        names = folder_paths.get_filename_list("loras")
    except Exception:
        logger.exception("PocketNAI 读取 LoRA 列表失败")
        return []

    items = []
    for name in sorted(names):
        try:
            items.append(_inspect_lora_metadata(name))
        except Exception:
            logger.exception("PocketNAI 解析 LoRA 元数据失败：%s", name)
            items.append(_empty_lora_info(name))
    return items


def register_routes():
    routes = PromptServer.instance.routes

    def _route(method: str, suffix: str):
        def decorator(handler):
            routes.route(method, f"/pocket{suffix}")(handler)
            return handler

        return decorator

    @_route("GET", "/api/config")
    async def get_config(request: web.Request):
        return await _config_response()

    @_route("GET", "/api/integrations")
    async def get_integrations(request: web.Request):
        registered = {
            resource.canonical
            for resource in PromptServer.instance.app.router.resources()
        }
        return web.json_response(
            {name: path in registered for name, path in INTEGRATION_ROUTES.items()}
        )

    @_route("GET", "/api/workflows")
    async def get_workflows(request: web.Request):
        with _state_lock:
            current_title = (
                _state["config"].get("display_title") if _state["config"] else None
            )
        workflows = await asyncio.to_thread(WorkflowStore.list_all)
        active_id = await asyncio.to_thread(WorkflowStore.active_id)
        return web.json_response(
            {
                "ok": True,
                "active_id": active_id,
                "active_title": current_title,
                "workflows": workflows,
            }
        )

    @_route("GET", "/api/workflows/detail")
    async def get_workflow_detail(request: web.Request):
        target_id = str(request.query.get("id") or "").strip()
        if not target_id:
            return _error("缺少 workflow id")
        try:
            workflow = await asyncio.to_thread(WorkflowStore.read, target_id)
        except FileNotFoundError:
            return _error("指定的工作流不存在", status=404)
        except ValueError as err:
            return _error("工作流数据损坏", details=str(err))

        return web.json_response(
            {
                "ok": True,
                "workflow": {
                    "id": workflow["id"],
                    "title": workflow["title"],
                    "updated_at": workflow["updated_at"],
                    "pocket_config": workflow["pocket_config"],
                },
            }
        )

    @_route("POST", "/api/workflows/update_layout")
    async def update_workflow_layout(request: web.Request):
        try:
            data = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _error("请求体不是合法 JSON")
        if not isinstance(data, dict):
            return _error("请求体必须是 JSON 对象")

        target_id = str(data.get("id") or "").strip()
        if not target_id:
            return _error("缺少 workflow id")

        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            updated = await asyncio.to_thread(
                WorkflowStore.update_layout,
                target_id,
                data.get("collections"),
                data.get("slots"),
                data.get("dividers"),
                data.get("item_order"),
                updated_at,
            )
        except FileNotFoundError:
            return _error("指定的工作流不存在", status=404)
        except ValueError as err:
            return _error("工作流布局参数不合法", details=str(err))
        except OSError as err:
            return _error("保存工作流布局失败", status=500, details=str(err))

        next_config = updated["pocket_config"]
        is_active = False
        with _state_lock:
            active_id = WorkflowStore.active_id()
            if active_id == updated["id"]:
                _state["api_prompt"] = updated["api_prompt"]
                _state["config"] = copy.deepcopy(next_config)
                _state["updated_at"] = updated_at
                is_active = True

        if is_active:
            sync_payload = {
                "title": next_config["display_title"],
                "slots": len(next_config["slots"]),
                "updated_at": updated_at,
            }
            PromptServer.instance.send_sync("pocket:template_synced", sync_payload)

        logger.info(
            "PocketNAI 已更新工作流「%s」布局（集合 %d 个，槽位 %d 个，分割线 %d 条）",
            next_config["display_title"],
            len(next_config["collections"]),
            len(next_config["slots"]),
            len(next_config["dividers"]),
        )
        return web.json_response(
            {
                "ok": True,
                "id": updated["id"],
                "title": next_config["display_title"],
                "slots": len(next_config["slots"]),
                "updated_at": updated_at,
                "active_synced": is_active,
                "pocket_config": next_config,
            }
        )

    @_route("POST", "/api/workflows/switch")
    async def switch_workflow(request: web.Request):
        try:
            data = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _error("非法 JSON 请求")
        if not isinstance(data, dict):
            return _error("请求体必须是 JSON 对象")

        target_id = str(data.get("id") or "").strip()
        if not target_id:
            return _error("缺少 workflow id")

        try:
            workflow = await asyncio.to_thread(WorkflowStore.load, target_id)
        except FileNotFoundError:
            return _error("指定的工作流不存在", status=404)
        except ValueError as err:
            return _error("工作流数据损坏", details=str(err))

        config = workflow["pocket_config"]
        with _state_lock:
            _state["api_prompt"] = workflow["api_prompt"]
            _state["config"] = config
            _state["graph_topology"] = workflow.get("graph_topology", {})
            _state["updated_at"] = workflow["updated_at"]
            try:
                WorkflowStore.mark_active(workflow["id"])
            except OSError:
                logger.exception("PocketNAI 写入活动工作流指针失败")

        logger.info(
            "PocketNAI 已切换到工作流「%s」（%d 个槽位）",
            config["display_title"],
            len(config["slots"]),
        )
        sync_payload = {
            "title": config["display_title"],
            "slots": len(config["slots"]),
            "updated_at": workflow["updated_at"],
        }
        PromptServer.instance.send_sync("pocket:template_synced", sync_payload)
        return web.json_response(
            {
                "ok": True,
                "id": workflow["id"],
                "title": config["display_title"],
                "slots": len(config["slots"]),
                "updated_at": workflow["updated_at"],
            }
        )

    @_route("POST", "/api/workflows/delete")
    async def delete_workflow(request: web.Request):
        try:
            data = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _error("请求体不是合法 JSON")
        if not isinstance(data, dict):
            return _error("请求体必须是 JSON 对象")

        target_id = str(data.get("id") or "").strip()
        if not target_id:
            return _error("缺少 workflow id")

        try:
            result = await asyncio.to_thread(WorkflowStore.delete, target_id)
        except FileNotFoundError:
            return _error("指定的工作流不存在", status=404)
        except OSError as err:
            return _error("删除工作流失败", details=str(err))

        return web.json_response({"ok": True, **result})

    @_route("GET", "/api/preview_fast")
    async def preview_fast(request: web.Request):
        image_path = _resolve_image_path(request)
        if not image_path:
            return web.Response(status=404)

        def generate_thumbnail(path: Path) -> bytes:
            with Image.open(path) as img:
                target_width = 256
                if img.width > target_width:
                    target_height = max(1, int(img.height * (target_width / img.width)))
                    img = img.resize(
                        (target_width, target_height), Image.Resampling.BILINEAR
                    )
                output = io.BytesIO()
                if img.mode in ("RGBA", "LA") or (
                    img.mode == "P" and "transparency" in img.info
                ):
                    img.save(output, format="WEBP", quality=45, method=0)
                else:
                    img = img.convert("RGB")
                    img.save(output, format="WEBP", quality=45, method=0)
                return output.getvalue()

        try:
            thumb_bytes = await asyncio.to_thread(generate_thumbnail, image_path)
            return web.Response(
                body=thumb_bytes,
                content_type="image/webp",
                headers={
                    "Cache-Control": "public, max-age=31536000, immutable",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except Exception:
            logger.exception("PocketNAI 生成微缩略图失败: %s", image_path)
            return web.FileResponse(image_path)

    @_route("GET", "/api/view_stream")
    async def view_stream(request: web.Request):
        image_path = _resolve_image_path(request)
        if not image_path:
            return web.Response(status=404)

        mime_type, _ = mimetypes.guess_type(str(image_path))
        mime_type = mime_type or "application/octet-stream"

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": mime_type,
                "Cache-Control": "public, max-age=31536000, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )
        response.enable_chunked_encoding()
        await response.prepare(request)

        try:
            with open(image_path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    await response.write(chunk)
            await response.write_eof()
            return response
        except (
            ConnectionResetError,
            asyncio.CancelledError,
            BrokenPipeError,
            ConnectionError,
        ):
            return response
        except OSError as exc:
            # 捕获 Windows 特有的客户端中途断开错误代码 (WinError 64 / 1236 / 10054)
            if getattr(exc, "winerror", None) in (64, 1236, 10054):
                return response
            raise

    @_route("GET", "/api/loras")
    async def list_available_loras(request: web.Request):
        if request.query.get("refresh"):
            with _lora_meta_lock:
                _lora_meta_cache.clear()
        items = await asyncio.to_thread(_build_lora_list)
        return web.json_response({"ok": True, "loras": items})

    @_route("GET", "/api/lora_preview")
    async def serve_lora_preview(request: web.Request):
        name = str(request.query.get("name") or "").strip()
        if not name or folder_paths is None:
            return web.Response(status=404)
        if Path(name).suffix.lower() not in PREVIEW_MIME_EXTS:
            return web.Response(status=404)
        try:
            full_path = folder_paths.get_full_path("loras", name)
        except Exception:
            logger.exception("PocketNAI 读取 LoRA 封面失败：%s", name)
            return web.Response(status=404)
        if not full_path or not os.path.isfile(full_path):
            return web.Response(status=404)
        response = web.FileResponse(full_path)
        response.headers["Cache-Control"] = "public, max-age=3600"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @_route("POST", "/api/sync_template")
    async def sync_template(request: web.Request):
        try:
            data = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _error("请求体不是合法 JSON")
        if not isinstance(data, dict):
            return _error("请求体必须是 JSON 对象")

        api_prompt = data.get("api_prompt")
        raw_config = data.get("pocket_config")
        if not isinstance(api_prompt, dict):
            return _error("api_prompt 必须是对象")
        if not isinstance(raw_config, dict):
            return _error("pocket_config 必须是对象")

        try:
            config = _clean_config(raw_config)
        except ValueError as err:
            return _error("pocket_config 格式错误", details=str(err))

        target_id = WorkflowStore._safe_id(config["display_title"])
        try:
            existing = await asyncio.to_thread(WorkflowStore.read, target_id)
        except (FileNotFoundError, ValueError):
            existing = None
        if existing and isinstance(existing.get("pocket_config"), dict):
            config = _merge_existing_layout(existing["pocket_config"], config)

        topology = _clean_topology(data.get("graph_topology"))
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        api_copy = copy.deepcopy(api_prompt)
        with _state_lock:
            _state["api_prompt"] = api_copy
            _state["config"] = config
            _state["graph_topology"] = topology
            _state["updated_at"] = updated_at
            workflow_id = _store_workflow_safely(
                api_copy, config, updated_at, graph_topology=topology
            )

        logger.info(
            "PocketNAI 已同步模板「%s」，槽位 %d 个",
            config["display_title"],
            len(config["slots"]),
        )
        sync_payload = {
            "title": config["display_title"],
            "slots": len(config["slots"]),
            "updated_at": updated_at,
        }
        PromptServer.instance.send_sync("pocket:template_synced", sync_payload)
        return web.json_response(
            {
                "ok": True,
                "id": workflow_id,
                "title": config["display_title"],
                "slots": len(config["slots"]),
                "updated_at": updated_at,
            }
        )

    @_route("POST", "/api/apply_slots")
    async def apply_slots(request: web.Request):
        try:
            data = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _error("请求体不是合法 JSON")
        if not isinstance(data, dict):
            return _error("请求体必须是 JSON 对象")
        slots_data = data.get("slots_data", {})
        if not isinstance(slots_data, dict):
            return _error("slots_data 必须是对象")

        with _state_lock:
            template = copy.deepcopy(_state["api_prompt"])
            config = copy.deepcopy(_state["config"])
            if template is None or config is None:
                return _error(
                    "尚未同步工作流模板，请先在 PC 端打开并保存工作流", status=409
                )

            slot_map = {
                (slot["node_id"], slot["field"]): slot for slot in config["slots"]
            }
            requested = {}
            for node_id, fields in slots_data.items():
                if not isinstance(fields, dict):
                    continue
                for field, raw in fields.items():
                    slot = slot_map.get((str(node_id), str(field)))
                    if slot is None:
                        continue
                    key = (slot["node_id"], slot["field"])
                    try:
                        requested[key] = _coerce_value(slot, raw)
                    except ValueError as err:
                        return _error(
                            "槽位参数不合法", details=f"{slot['label']}：{err}"
                        )

            if not requested:
                return web.json_response({"ok": True, "applied": 0, "skipped": 0})

            filtered = {}
            for slot in config["slots"]:
                key = (slot["node_id"], slot["field"])
                if key not in requested:
                    continue
                filtered.setdefault(slot["node_id"], {})[slot["field"]] = requested[key]

            try:
                skipped = _inject_slots(
                    template, config, filtered, randomize_seed=False, coerced=True
                )
            except ValueError as err:
                return _error("槽位参数不合法", details=str(err))

            for slot in config["slots"]:
                key = (slot["node_id"], slot["field"])
                if key not in requested:
                    continue
                slot["default_val"] = _plain_slot_value(slot, requested[key])

            updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            _state["api_prompt"] = template
            _state["config"] = config
            _state["updated_at"] = updated_at

            disk_template = copy.deepcopy(template)
            disk_config = copy.deepcopy(config)

            active_id = WorkflowStore.active_id()
            if active_id:
                try:
                    on_disk = WorkflowStore.read(active_id)
                    disk_orig_prompt = on_disk.get("api_prompt", {})
                    disk_orig_config = on_disk.get("pocket_config", {})
                    orig_slot_map = {
                        (s["node_id"], s["field"]): s.get("default_val")
                        for s in disk_orig_config.get("slots", [])
                    }

                    for slot in disk_config.get("slots", []):
                        if slot["type"] in EPHEMERAL_SLOT_TYPES:
                            orig_val = orig_slot_map.get(
                                (slot["node_id"], slot["field"])
                            )
                            if orig_val is not None:
                                slot["default_val"] = copy.deepcopy(orig_val)

                    for node_id, node_data in disk_orig_prompt.items():
                        if node_id in disk_template and isinstance(node_data, dict):
                            orig_inputs = node_data.get("inputs", {})
                            template_inputs = disk_template[node_id].get("inputs", {})
                            for slot in config["slots"]:
                                if (
                                    slot["node_id"] == node_id
                                    and slot["type"] in EPHEMERAL_SLOT_TYPES
                                ):
                                    field = slot["field"]
                                    if field in orig_inputs:
                                        template_inputs[field] = copy.deepcopy(
                                            orig_inputs[field]
                                        )
                except Exception:
                    pass

            workflow_id = _store_workflow_safely(
                disk_template,
                disk_config,
                updated_at,
                graph_topology=copy.deepcopy(_state.get("graph_topology") or {}),
            )

        if skipped:
            logger.warning(
                "PocketNAI 写回时跳过 %d 个失效槽位：%s",
                len(skipped),
                "；".join(skipped[:6]),
            )
        return web.json_response(
            {
                "ok": True,
                "id": workflow_id,
                "applied": len(requested),
                "skipped": len(skipped),
                "updated_at": updated_at,
            }
        )

    @_route("GET", "/api/tags.csv")
    async def get_tags(request: web.Request):
        path = find_tags_file()
        if not path.is_file():
            return _error("找不到 Danbooru 词库", status=404)
        response = web.FileResponse(path)
        response.headers["Cache-Control"] = "no-cache"
        return response

    @_route("POST", "/api/execute")
    async def execute(request: web.Request):
        try:
            data = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _error("请求体不是合法 JSON")
        if not isinstance(data, dict):
            return _error("请求体必须是 JSON 对象")

        with _state_lock:
            template = copy.deepcopy(_state["api_prompt"])
            config = copy.deepcopy(_state["config"])
            topology = copy.deepcopy(_state.get("graph_topology") or {})
        if template is None or config is None:
            return _error(
                "尚未同步工作流模板，请先在 PC 端打开并保存工作流", status=409
            )

        slots_data = data.get("slots_data", {})
        if not isinstance(slots_data, dict):
            return _error("slots_data 必须是对象")
        client_id = str(data.get("client_id") or uuid.uuid4().hex)[:128]

        prompt = template
        try:
            skipped = _inject_slots(prompt, config, slots_data)
            _compile_prompt_with_groups(prompt, topology, config, slots_data)
        except ValueError as err:
            return _error("槽位或分组参数不合法", details=str(err))
        if skipped:
            logger.warning(
                "PocketNAI 跳过 %d 个失效槽位：%s",
                len(skipped),
                "；".join(skipped[:6]),
            )

        prompt_id = str(uuid.uuid4())
        try:
            valid = await execution.validate_prompt(prompt_id, prompt, None)
        except Exception as err:
            logger.exception("PocketNAI 校验模板时发生异常")
            return _error("模板校验失败", status=500, details=str(err))

        if not valid[0]:
            return _error(
                "模板校验未通过",
                details=str(valid[1]),
                node_errors=valid[3] if len(valid) > 3 else {},
            )

        outputs = valid[2]
        server = PromptServer.instance
        extra_data = {
            "client_id": client_id,
            "create_time": int(time.time() * 1000),
            "preview_method": "taesd",
        }
        with _state_lock:
            number = server.number
            server.number += 1
            server.prompt_queue.put(
                (number, prompt_id, prompt, extra_data, outputs, {})
            )

        logger.info(
            "PocketNAI 已提交任务 %s（模板「%s」）", prompt_id, config["display_title"]
        )
        return web.json_response(
            {
                "prompt_id": prompt_id,
                "number": number,
                "title": config["display_title"],
                "skipped": len(skipped),
            }
        )

    @_route("POST", "/api/cancel")
    async def cancel_generation(request: web.Request):
        try:
            data = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _error("请求体不是合法 JSON")
        if not isinstance(data, dict):
            return _error("请求体必须是 JSON 对象")
        prompt_id = str(data.get("prompt_id") or "").strip()
        if not prompt_id:
            return _error("缺少 prompt_id")

        queue = PromptServer.instance.prompt_queue
        interrupted = False
        removed = False

        interrupt = getattr(queue, "interrupt_if_running", None)
        try:
            if callable(interrupt):
                interrupted = bool(interrupt(prompt_id))
            else:
                import nodes

                nodes.interrupt_processing()
                interrupted = True
        except Exception:
            logger.exception("PocketNAI 中断任务失败：%s", prompt_id)

        try:
            removed = bool(queue.delete_queue_item(lambda item: item[1] == prompt_id))
        except Exception:
            logger.exception("PocketNAI 清理排队任务失败：%s", prompt_id)

        stopped = interrupted or removed
        if stopped:
            logger.info(
                "PocketNAI 已停止任务 %s（interrupt=%s, dequeue=%s）",
                prompt_id,
                interrupted,
                removed,
            )
        else:
            logger.info("PocketNAI 任务 %s 已结束，无需停止", prompt_id)
        return web.json_response(
            {
                "ok": True,
                "stopped": stopped,
                "interrupted": interrupted,
                "removed": removed,
            }
        )

    @routes.get("/pocket")
    @routes.get("/pocket/")
    async def pocket_index(request: web.Request):
        if not (DIST_DIR / "index.html").is_file():
            return _missing_build_response()
        return _static_file("index.html", cache=False)

    @routes.get("/pocket/{tail:.*}")
    async def pocket_static(request: web.Request):
        tail = request.match_info.get("tail", "")
        if tail.startswith("api/"):
            return _error("接口不存在", status=404)
        if not DIST_DIR.is_dir():
            return _missing_build_response()
        cache = tail.startswith("assets/")
        try:
            return _static_file(tail, cache=cache)
        except web.HTTPNotFound:
            return _error("文件不存在", status=404)
