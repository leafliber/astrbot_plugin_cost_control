"""缓存破坏诊断 Mixin。

识别四类导致 prompt cache 失效的原因，并在命中率低于阈值时触发告警：

1. **上下文重置**（``context_reset``）：本轮历史长度远小于上一轮，历史缓存全失效。
2. **system prompt 变更**（``system_prompt_change``）：多轮间 system prompt 内容变化，前缀不匹配。
3. **工具定义变更**（``tools_change``）：``func_tool`` 集合在多轮间变化，破坏缓存键。
4. **上下文顺序漂移**（``order_drift``）：消息顺序变化导致前缀不匹配。

源码约束（已核对）：``Conversation`` 仅持久化 ``history`` 字符串，**无
``system_prompt`` / ``tools`` / ``contexts`` 字段**。故本 Mixin 自行在内存
``_last_ctx[umo]`` 缓存上一轮上下文签名（system_prompt / func_tool / 各 message
content 的确定性 hash + 历史长度），用于跨轮对比。重启丢失可接受（诊断是实时的）。

命中率口径：``cache_read / (cache_read + input_other + cache_creation)``。
Anthropic 的 ``cache_creation`` 在 ``raw_completion`` 不可得（源未设置），
``supplement`` 已降级为 None，此时分母退化为 ``cache_read + input_other``。

可测性设计：``hit_rate`` 与 ``diagnose_changes`` 抽成模块级纯函数，不依赖
astrbot，可单测。
"""

from __future__ import annotations

import difflib
import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from astrbot.api.provider import ProviderRequest

from .config import get_config

MAX_CACHE_EVENT_BLOB_CHARS = 2048
_TINY_TOOLS_TEXT_CHARS = 512
_MAX_DIFF_NAMES = 20
CACHE_DISTORTED_NOTE = "中转流式未上报真实计量（不代表上游未命中缓存，已豁免低命中告警）"

_GOOGLE_PROVIDER_HINTS = ("googlegenai", "google_genai", "gemini", "vertex")
_ANTHROPIC_PROVIDER_HINTS = (
    "anthropic",
    "claude",
    "kimi_code",
    "minimax_token_plan",
    "xiaomi_token_plan",
)


def detect_wire_protocol(provider: Any = None, *, provider_type: str | None = None) -> str:
    """识别 Provider 实际使用的线协议族：``"google"`` / ``"anthropic"`` / ``"openai"``（纯函数）。

    按以下信号综合判定：
    1. 显式传入的 ``provider_type``；
    2. ``provider.meta().type`` / ``provider.provider_config["type"]`` / ``provider.type``；
    3. ``provider`` 类的继承链（MRO），兼容继承自 ``ProviderAnthropic`` 或
       ``ProviderGoogleGenAI`` 的衍生适配器。
    默认回退 ``"openai"``。
    """
    candidates: list[str] = []
    if provider_type:
        candidates.append(str(provider_type))
    if provider is not None:
        try:
            meta_fn = getattr(provider, "meta", None)
            meta = meta_fn() if callable(meta_fn) else None
            mt = getattr(meta, "type", None) if meta is not None else None
            if mt:
                candidates.append(str(mt))
        except Exception:
            pass
        try:
            cfg = getattr(provider, "provider_config", None)
            if isinstance(cfg, dict) and cfg.get("type"):
                candidates.append(str(cfg["type"]))
        except Exception:
            pass
        try:
            pt = getattr(provider, "type", None)
            if isinstance(pt, str) and pt:
                candidates.append(pt)
        except Exception:
            pass
        try:
            for cls in type(provider).__mro__:
                cname = getattr(cls, "__name__", "")
                if cname and cname not in ("object", "SimpleNamespace", "dict"):
                    candidates.append(cname)
        except Exception:
            pass

    for raw in candidates:
        lower = raw.strip().lower()
        if not lower:
            continue
        if lower == "google" or any(h in lower for h in _GOOGLE_PROVIDER_HINTS):
            return "google"
        if any(h in lower for h in _ANTHROPIC_PROVIDER_HINTS):
            return "anthropic"
    return "openai"


def extract_tools_wire_schema(func_tool: Any, wire_protocol: str = "openai") -> Any:
    """按实际线协议提取工具定义 schema 供确定性缓存键哈希（纯函数）。

    - ``"google"``：优先 ``google_schema()`` / ``get_func_desc_google_genai_style()``；
    - ``"anthropic"``：优先 ``anthropic_schema()`` / ``get_func_desc_anthropic_style()``；
    - ``"openai"``：优先 ``openai_schema()`` / ``get_func_desc_openai_style()``。

    当 ``func_tool`` 缺少对应方法或抛异常时平滑回退到 ``openai_schema()`` 或原始工具列表，
    绝不阻断诊断流程。
    """
    if func_tool is None:
        return []
    proto = (wire_protocol or "openai").strip().lower()
    if proto == "google":
        methods = (
            "google_schema",
            "get_func_desc_google_genai_style",
            "openai_schema",
            "get_func_desc_openai_style",
        )
    elif proto == "anthropic":
        methods = (
            "anthropic_schema",
            "get_func_desc_anthropic_style",
            "openai_schema",
            "get_func_desc_openai_style",
        )
    else:
        methods = ("openai_schema", "get_func_desc_openai_style")

    for method_name in methods:
        fn = getattr(func_tool, method_name, None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                continue

    return [
        t
        if isinstance(t, dict)
        else {
            "name": getattr(t, "name", ""),
            "description": getattr(t, "description", ""),
            "parameters": getattr(t, "parameters", {}),
        }
        for t in (func_tool or [])
    ]


def _json_size(obj: Any) -> int:
    """计算紧凑 JSON 序列化的最大字节/字符长度（纯函数）。"""
    if obj is None:
        return 0
    try:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
        return max(len(raw), len(raw.encode("utf-8", errors="ignore")))
    except Exception:
        return len(str(obj).encode("utf-8", errors="ignore"))


def _truncate_utf8_text(
    text: str,
    max_bytes: int,
    suffix: str = "…(truncated)",
) -> str:
    """按 JSON 序列化后的 UTF-8 字节预算二分截断文本，绝不截断半个字符（纯函数）。"""
    if max_bytes <= 0 or not text:
        return ""
    if _json_size(text) <= max_bytes:
        return text
    if _json_size(suffix) >= max_bytes:
        return ""
    lo, hi = 0, len(text)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid].rstrip() + suffix
        if _json_size(candidate) <= max_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _parse_formatted_tools(tools_text: str) -> list[tuple[str, str]]:
    """把 ``_format_tools`` 输出解析为 ``[(tool_name, block_text), ...]``（纯函数）。"""
    if not tools_text:
        return []
    lines = tools_text.splitlines()
    has_bracket_header = any(
        line.startswith("[") and "]" in line and not line.startswith("  ")
        for line in lines
    )
    if not has_bracket_header:
        return [(line.strip(), line) for line in lines if line.strip()]

    blocks: list[tuple[str, str]] = []
    cur_name: str | None = None
    cur_lines: list[str] = []
    for line in lines:
        if line.startswith("[") and "]" in line and not line.startswith("  "):
            if cur_name is not None:
                blocks.append((cur_name, "\n".join(cur_lines)))
            end = line.find("]")
            cur_name = line[1:end].strip() or line[:end]
            cur_lines = [line]
        elif cur_name is not None:
            cur_lines.append(line)
        elif line.strip():
            blocks.append((line.strip(), line))
    if cur_name is not None:
        blocks.append((cur_name, "\n".join(cur_lines)))
    return blocks


def _compact_diff_lines(
    diff_lines: list[dict[str, Any]],
    *,
    max_lines: int = 32,
    max_line_len: int = 160,
    context_lines: int = 1,
    max_bytes: int | None = None,
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """裁剪行级 diff：优先全保留非上下文变更行及紧邻上下文，不回填大段未变更前缀（纯函数）。

    保留上游 PR #14 的核心保障：变更行优先于上下文行（避免 200+ 行 system prompt
    尾部插件注入变更被前段稳定上下文挤掉），剩余额度按距离取每个变更点前后各
    ``context_lines`` 行紧邻上下文，输出维持原文顺序不重排；同时不再机械回填前部
    大段未变更前缀，并支持 UTF-8 字节预算避免落库载荷膨胀。
    """
    normalized: list[dict[str, str]] = []
    for item in diff_lines or []:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or " ")
        if op not in ("+", "-", " "):
            op = " "
        text = str(item.get("text") or "")
        if len(text) > max_line_len:
            text = text[:max_line_len] + "…"
        normalized.append({"op": op, "text": text})

    total = len(normalized)
    changed_idx = [i for i, d in enumerate(normalized) if d["op"] != " "]
    added_count = sum(1 for i in changed_idx if normalized[i]["op"] == "+")
    removed_count = sum(1 for i in changed_idx if normalized[i]["op"] == "-")
    counts = {
        "added_lines": added_count,
        "removed_lines": removed_count,
        "original_diff_lines": total,
    }
    if not changed_idx:
        return [], counts

    if len(changed_idx) > max_lines:
        keep = set(changed_idx[:max_lines])
        omitted_changed = len(changed_idx) - max_lines
    else:
        keep = set(changed_idx)
        omitted_changed = 0
        if context_lines > 0:
            offsets = [
                d
                for step in range(1, context_lines + 1)
                for d in (-step, step)
            ]
            for i in changed_idx:
                for delta in offsets:
                    if len(keep) >= max_lines:
                        break
                    j = i + delta
                    if 0 <= j < total:
                        keep.add(j)

    out = [normalized[i] for i in sorted(keep)]
    truncated = omitted_changed > 0

    if max_bytes is not None and max_bytes > 0:
        notice_reserve = 96
        budget = max(64, max_bytes - notice_reserve)
        trimmed: list[dict[str, str]] = []
        used = 2  # []
        for entry in out:
            entry_size = _json_size(entry) + 1
            if used + entry_size <= budget:
                trimmed.append(entry)
                used += entry_size
            else:
                if not trimmed and entry["op"] != " ":
                    shorter = _truncate_utf8_text(
                        entry["text"], max(24, budget - 28)
                    )
                    if shorter:
                        trimmed.append({"op": entry["op"], "text": shorter})
                truncated = True
                break
        out = trimmed

    if truncated:
        out.append(
            {
                "op": " ",
                "text": f"…（已截断，共 {len(changed_idx)} 行变更 / {total} 行 diff）",
            }
        )
    return out, counts


def build_compact_tools_diff(
    old_text: str,
    new_text: str,
    *,
    max_blob_chars: int = MAX_CACHE_EVENT_BLOB_CHARS,
    force_diff: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """为 ``tools_change`` 构建紧凑结构化差异与有界摘录（纯函数）。

    避免把完整工具表直接塞进 ``before`` / ``after``：
    - 总是产出 ``tools_count``、``tools_chars`` 与 ``tools_diff_summary``
      （增/删/改工具名、计数与是否仅顺序变化）；
    - 超小工具文本（非压缩路径且 ``<= 512`` 字符）保留原文兼容前端/单测；
    - 较大工具列表只保留变更工具块摘录，并严格受 ``max_blob_chars`` 约束。
    """
    old_str = str(old_text or "")
    new_str = str(new_text or "")
    old_blocks = _parse_formatted_tools(old_str)
    new_blocks = _parse_formatted_tools(new_str)

    old_order = [name for name, _ in old_blocks]
    new_order = [name for name, _ in new_blocks]
    old_map: dict[str, str] = {}
    for name, block in old_blocks:
        old_map[name] = f"{old_map[name]}\n{block}" if name in old_map else block
    new_map: dict[str, str] = {}
    for name, block in new_blocks:
        new_map[name] = f"{new_map[name]}\n{block}" if name in new_map else block

    seen_added: set[str] = set()
    added: list[str] = []
    for n in new_order:
        if n not in old_map and n not in seen_added:
            seen_added.add(n)
            added.append(n)
    seen_removed: set[str] = set()
    removed: list[str] = []
    for n in old_order:
        if n not in new_map and n not in seen_removed:
            seen_removed.add(n)
            removed.append(n)
    seen_mod: set[str] = set()
    modified: list[str] = []
    for n in new_order:
        if n in old_map and old_map[n] != new_map[n] and n not in seen_mod:
            seen_mod.add(n)
            modified.append(n)

    reordered = not added and not removed and not modified and old_order != new_order
    summary: dict[str, Any] = {
        "before_count": len(old_blocks),
        "after_count": len(new_blocks),
        "before_chars": len(old_str),
        "after_chars": len(new_str),
        "added": added[:_MAX_DIFF_NAMES],
        "removed": removed[:_MAX_DIFF_NAMES],
        "modified": modified[:_MAX_DIFF_NAMES],
        "added_count": len(added),
        "removed_count": len(removed),
        "modified_count": len(modified),
        "reordered": reordered,
    }

    keep_verbatim = (
        not force_diff
        and len(old_str) <= _TINY_TOOLS_TEXT_CHARS
        and len(new_str) <= _TINY_TOOLS_TEXT_CHARS
        and _json_size(old_str) <= max(128, max_blob_chars // 2)
        and _json_size(new_str) <= max(128, max_blob_chars // 2)
    )
    if keep_verbatim:
        before_excerpt = old_str
        after_excerpt = new_str
    else:
        excerpt_budget = max(256, max_blob_chars - 640)
        if reordered:
            diverge = 0
            for idx, (a, b) in enumerate(zip(old_order, new_order)):
                if a != b:
                    diverge = idx
                    break
            before_excerpt = _truncate_utf8_text(
                f"# {len(old_blocks)} tools reordered at #{diverge}: "
                + ", ".join(old_order[diverge : diverge + 8]),
                excerpt_budget,
            )
            after_excerpt = _truncate_utf8_text(
                f"# {len(new_blocks)} tools reordered at #{diverge}: "
                + ", ".join(new_order[diverge : diverge + 8]),
                excerpt_budget,
            )
        elif not added and not removed and not modified:
            before_excerpt = f"# {len(old_blocks)} tools (schema-only change; {len(old_str)} chars)"
            after_excerpt = f"# {len(new_blocks)} tools (schema-only change; {len(new_str)} chars)"
        else:
            b_blocks = [old_map[n] for n in removed + modified if n in old_map]
            a_blocks = [new_map[n] for n in added + modified if n in new_map]
            b_header = f"# {len(old_blocks)} tools (-{len(removed)} ~{len(modified)})"
            a_header = f"# {len(new_blocks)} tools (+{len(added)} ~{len(modified)})"
            before_excerpt = _truncate_utf8_text(
                b_header + ("\n" + "\n".join(b_blocks) if b_blocks else ""),
                excerpt_budget,
            )
            after_excerpt = _truncate_utf8_text(
                a_header + ("\n" + "\n".join(a_blocks) if a_blocks else ""),
                excerpt_budget,
            )

    before_extra: dict[str, Any] = {
        "tools_count": len(old_blocks),
        "tools_chars": len(old_str),
        "tools_text": before_excerpt,
    }
    after_extra: dict[str, Any] = {
        "tools_count": len(new_blocks),
        "tools_chars": len(new_str),
        "tools_text": after_excerpt,
        "tools_diff_summary": summary,
    }
    return before_extra, after_extra


def compact_event_payload(
    payload: dict[str, Any] | None,
    *,
    max_chars: int = MAX_CACHE_EVENT_BLOB_CHARS,
) -> dict[str, Any] | None:
    """对单侧 ``before`` / ``after`` dict 施加硬大小上限（纯函数，默认 <= 2048 字节）。"""
    if payload is None or not isinstance(payload, dict):
        return payload
    limit = max(128, int(max_chars or MAX_CACHE_EVENT_BLOB_CHARS))
    if _json_size(payload) <= limit:
        return payload

    out: dict[str, Any] = dict(payload)

    # 1. 优先压缩最易膨胀的 tools_text
    if isinstance(out.get("tools_text"), str):
        base_size = _json_size({k: v for k, v in out.items() if k != "tools_text"})
        budget = max(0, limit - base_size - 24)
        out["tools_text"] = _truncate_utf8_text(out["tools_text"], budget)
        if _json_size(out) <= limit:
            return out

    # 2. 压缩 system_diff 行列表
    if isinstance(out.get("system_diff"), list):
        base_size = _json_size({k: v for k, v in out.items() if k != "system_diff"})
        budget = max(64, limit - base_size - 24)
        trimmed, _ = _compact_diff_lines(
            out["system_diff"],
            max_lines=24,
            max_line_len=140,
            context_lines=1,
            max_bytes=budget,
        )
        out["system_diff"] = trimmed
        if _json_size(out) <= limit:
            return out

    # 3. 缩减 tools_diff_summary 中的名称列表（保留精确计数）
    if isinstance(out.get("tools_diff_summary"), dict):
        summary = dict(out["tools_diff_summary"])
        for list_key in ("added", "removed", "modified"):
            vals = summary.get(list_key)
            if isinstance(vals, list) and len(vals) > 5:
                summary[list_key] = vals[:5]
        out["tools_diff_summary"] = summary
        if _json_size(out) <= limit:
            return out

    # 4. 通用兜底：截断其它非核心大字段，最后只保留核心签名键
    core_keys = {
        "history_len",
        "system_hash",
        "tools_hash",
        "contexts_count",
        "first_diverge_at",
        "tools_count",
        "tools_chars",
        "system_chars",
        "system_lines",
        "diff_summary",
        "tools_diff_summary",
        "compacted",
    }
    for key in list(out.keys()):
        if key in core_keys:
            continue
        val = out[key]
        if isinstance(val, str):
            base_size = _json_size({k: v for k, v in out.items() if k != key})
            out[key] = _truncate_utf8_text(val, max(0, limit - base_size - 24))
        elif isinstance(val, list):
            out.pop(key, None)
        if _json_size(out) <= limit:
            return out

    if _json_size(out) > limit:
        minimal_keys = (
            "history_len",
            "system_hash",
            "tools_hash",
            "contexts_count",
            "first_diverge_at",
            "tools_count",
            "system_chars",
        )
        minimal = {k: out[k] for k in minimal_keys if k in out}
        minimal["compacted"] = True
        return minimal
    return out


def compact_cache_event_blobs(
    event_type: str,
    before: Any,
    after: Any,
    *,
    max_blob_chars: int = MAX_CACHE_EVENT_BLOB_CHARS,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
    """将单条缓存事件的 ``before`` / ``after`` 压缩到 ``max_blob_chars`` 以内（纯函数，幂等）。

    用于两处：
    - 写入侧兜底防膨胀；
    - 历史数据压缩（``StoreMixin.compact_legacy_cache_events``）把旧版大体积工具表与
      未裁剪 system_diff 压缩成紧凑结构化摘要 diff。

    Returns:
        ``(new_before, new_after, changed)``。若两侧原本就 ``<= max_blob_chars``，
        原样返回且 ``changed=False``。
    """
    limit = max(128, int(max_blob_chars or MAX_CACHE_EVENT_BLOB_CHARS))

    def _parse(val: Any) -> dict[str, Any] | None:
        if val is None:
            return None
        if isinstance(val, dict):
            return val
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
                return parsed if isinstance(parsed, dict) else {"value": parsed}
            except Exception:
                return {"raw": _truncate_utf8_text(val, max(64, limit - 48))}
        return {"value": str(val)}

    b_dict = _parse(before)
    a_dict = _parse(after)
    if _json_size(b_dict) <= limit and _json_size(a_dict) <= limit:
        return b_dict, a_dict, False

    if event_type == "tools_change":
        old_text = str((b_dict or {}).get("tools_text") or "")
        new_text = str((a_dict or {}).get("tools_text") or "")
        b_extra, a_extra = build_compact_tools_diff(
            old_text, new_text, max_blob_chars=limit, force_diff=True
        )
        a_extra["tools_diff_summary"]["compacted"] = True
        new_b = {k: v for k, v in (b_dict or {}).items() if k != "tools_text"}
        new_b.update(b_extra)
        new_a = {
            k: v
            for k, v in (a_dict or {}).items()
            if k not in ("tools_text", "tools_diff_summary")
        }
        new_a.update(a_extra)
        return (
            compact_event_payload(new_b, max_chars=limit),
            compact_event_payload(new_a, max_chars=limit),
            True,
        )

    if event_type == "system_prompt_change":
        new_b = compact_event_payload(dict(b_dict) if b_dict is not None else None, max_chars=limit)
        new_a = dict(a_dict) if a_dict is not None else None
        if new_a is not None and isinstance(new_a.get("system_diff"), list):
            base_size = _json_size({k: v for k, v in new_a.items() if k != "system_diff"})
            trimmed, counts = _compact_diff_lines(
                new_a["system_diff"],
                max_lines=24,
                max_line_len=140,
                context_lines=1,
                max_bytes=max(128, limit - base_size - 160),
            )
            new_a["system_diff"] = trimmed
            summary = dict(new_a.get("diff_summary") or {})
            summary.update(counts)
            summary["compacted"] = True
            new_a["diff_summary"] = summary
        new_a = compact_event_payload(new_a, max_chars=limit)
        return new_b, new_a, True

    return (
        compact_event_payload(b_dict, max_chars=limit),
        compact_event_payload(a_dict, max_chars=limit),
        True,
    )


def _hash_text(s: Any) -> str:
    """对文本取确定性短 hash（md5 前 8 位），用于跨轮对比（纯函数）。"""
    try:
        text = json.dumps(s, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:16]
    except Exception:
        return ""


def _format_tools(func_tool: Any) -> str:
    """将工具列表格式化为可读的多行文本，供行级 diff 精确定位变更（纯函数）。

    输出格式::

        [tool_name] description
          param_name*(type): param_description
          ...

    每个工具占一行、每个参数占一行，这样 ``_line_diff`` 就能精确到
    "哪个工具的哪个参数的描述变了"，而不是整段工具列表一起增删。

    参数名后的 ``*`` 标记表示 required。单行超过 200 字符截断。
    """
    if not func_tool:
        return ""
    lines: list[str] = []
    try:
        for tool in func_tool:
            name = getattr(tool, "name", None)
            desc = getattr(tool, "description", None)
            params = getattr(tool, "parameters", None)
            if name is None and isinstance(tool, dict):
                name = tool.get("name", "")
                desc = tool.get("description", "")
                params = tool.get("parameters", {})
            name = str(name or "")
            desc = str(desc or "")
            params = params if isinstance(params, dict) else {}
            lines.append(f"[{name}] {desc}")
            props = params.get("properties", {}) if isinstance(params, dict) else {}
            required = set(params.get("required", []) if isinstance(params, dict) else [])
            for pname, pinfo in props.items():
                if isinstance(pinfo, dict):
                    ptype = pinfo.get("type", "")
                    pdesc = pinfo.get("description", "")
                    req = "*" if pname in required else ""
                    lines.append(f"  {pname}{req}({ptype}): {pdesc}")
    except Exception:
        return str(func_tool)
    # 截断超长行
    return "\n".join(line[:200] + "…" if len(line) > 200 else line for line in lines)


def _summarize(sig: dict[str, Any]) -> dict[str, Any]:
    """把上下文签名裁剪为紧凑、可对比的结构（纯函数）。

    不保留完整 ``contexts_hashes`` 列表（可能很长且对展示无价值），只取长度。
    输出供 ``CacheEvent.before/after`` 落库，前端做结构化前后对比展示。
    """
    hashes = list(sig.get("contexts_hashes", []) or [])
    return {
        "history_len": int(sig.get("history_len", 0) or 0),
        "system_hash": str(sig.get("system_hash", "") or ""),
        "tools_hash": str(sig.get("tools_hash", "") or ""),
        "contexts_count": len(hashes),
    }


def _line_diff(
    old: Any,
    new: Any,
    max_lines: int = 40,
    max_line_len: int = 160,
    *,
    context_lines: int = 2,
    max_chars: int | None = None,
) -> list[dict[str, str]] | None:
    """对两段文本做行级 diff，返回 git 风格 hunk 行列表（纯函数）。

    返回 ``[{"op": "+" | "-" | " ", "text": line}, ...]``：``+`` 新增、``-``
    删除、``" "`` 上下文。任一输入为空、无增删行或出错时返回 ``None``（前端据此
    不渲染 diff 块）。

    优先保住所有非上下文变更行（包括 200+ 行 system prompt 尾部的插件注入变更），
    并仅保留每个变更点前后 ``context_lines`` 行紧邻上下文（不再从文本头部回填
    大段未变更前缀），按原文顺序输出。超过 ``max_lines`` 或 ``max_chars`` 时
    截断并追加一条提示行。
    """
    try:
        o = str(old or "")
        n = str(new or "")
        if not o or not n:
            return None
        raw_out: list[dict[str, str]] = []
        for line in difflib.ndiff(o.splitlines(), n.splitlines()):
            raw = line.rstrip("\n")
            if not raw or raw.startswith("?"):  # ? 是 ndiff 行内提示行，跳过
                continue
            op = raw[0]
            text = raw[2:] if len(raw) >= 2 else ""
            if len(text) > max_line_len:
                text = text[:max_line_len] + "…"
            if op == "+":
                raw_out.append({"op": "+", "text": text})
            elif op == "-":
                raw_out.append({"op": "-", "text": text})
            else:
                raw_out.append({"op": " ", "text": text})
        if not any(d["op"] != " " for d in raw_out):
            return None
        compacted, _ = _compact_diff_lines(
            raw_out,
            max_lines=max_lines,
            max_line_len=max_line_len,
            context_lines=context_lines,
            max_bytes=max_chars,
        )
        return compacted or None
    except Exception:
        return None


def _non_neg_int(value: Any) -> int | None:
    """将非负整数兼容转为 int（拒绝 bool 与负数，纯函数）。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = int(value)
        return num if num >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _is_positive_number(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    try:
        return float(value) > 0
    except (TypeError, ValueError, OverflowError):
        return False


def _extract_raw_reported_output(raw_usage: Any) -> int | None:
    """从序列化的 ``raw_usage`` 字典提取供应商原始上报输出 token 数（纯函数）。

    兼容 Gemini ``usage_metadata``（``candidates_token_count + thoughts_token_count``，
    若 ``total_token_count > prompt_token_count + tool_use_prompt_token_count`` 则视为
    可推导真实输出而非畸变占位 0）以及 OpenAI/Anthropic 的 ``completion_tokens`` /
    ``output_tokens``。无法识别时返回 None。
    """
    if not isinstance(raw_usage, Mapping):
        return None
    candidates = _non_neg_int(raw_usage.get("candidates_token_count"))
    thoughts = _non_neg_int(raw_usage.get("thoughts_token_count"))
    if candidates is not None or thoughts is not None:
        reported_out = (candidates or 0) + (thoughts or 0)
        if reported_out == 0:
            prompt = _non_neg_int(raw_usage.get("prompt_token_count"))
            tools = _non_neg_int(raw_usage.get("tool_use_prompt_token_count")) or 0
            total = _non_neg_int(raw_usage.get("total_token_count"))
            if prompt is not None and total is not None and total > (prompt + tools):
                return total - (prompt + tools)
        return reported_out
    for key in ("completion_tokens", "output_tokens"):
        val = _non_neg_int(raw_usage.get(key))
        if val is not None:
            return val
    return None


def is_cache_metering_distorted(record: Any) -> bool:
    """判断记录是否属于「中转流式未上报真实计量」的畸变样本（纯函数）。

    命中任一强证据即判定为畸变样本（不代表上游未命中缓存，豁免低命中告警）：
    1. 记录或 ``billing_context`` 显式标记 ``cache_metering_distorted=True``；
    2. 未观测到正缓存命中（``cache_read`` 与 ``token_input_cached`` 均 <= 0 或缺失），
       且 ``usage_source``（顶层或 ``billing_context.usage_source``）为 ``"estimated"``；
    3. 缓存为 0 或缺失，且供应商上报输出显式为 0（``token_output_reported == 0`` /
       ``reported_output == 0`` / ``raw_usage`` 报告输出为 0），并伴随流式标记
       （``streaming`` / ``time_to_first_chunk`` / ``time_to_first_token > 0``）或
       本地估算/实际输出 > 0 的直接矛盾。

    若上游已上报真实正缓存命中（``cache_read > 0`` 或 ``token_input_cached > 0``），
    即使输出走本地估算（``usage_source == "estimated"``），也直接返回 False 保留真实命中。
    对真实 ``usage_source == "provider"`` 且回报真实输出（``token_output_reported > 0``）
    的 0% 缓存样本（如非流式或支持回报的通道）严格返回 False，绝不掩盖真缓存问题。
    """
    if record is None:
        return False
    get = (
        record.get
        if isinstance(record, Mapping)
        else lambda k, default=None: getattr(record, k, default)
    )
    bc = get("billing_context")
    bc = bc if isinstance(bc, Mapping) else {}

    if get("cache_metering_distorted") is True or bc.get("cache_metering_distorted") is True:
        return True

    cache_read = _non_neg_int(get("cache_read"))
    token_cached = _non_neg_int(get("token_input_cached"))
    if (cache_read is not None and cache_read > 0) or (
        token_cached is not None and token_cached > 0
    ):
        return False

    usage_source = str(get("usage_source") or bc.get("usage_source") or "").strip().lower()
    if usage_source == "estimated":
        return True

    reported_output = _non_neg_int(get("token_output_reported"))
    if reported_output is None:
        reported_output = _non_neg_int(get("reported_output"))
    if reported_output is None:
        reported_output = _non_neg_int(bc.get("token_output_reported"))
    if reported_output is None:
        reported_output = _extract_raw_reported_output(get("raw_usage"))
    if reported_output != 0:
        return False

    is_streaming = bool(
        get("streaming") is True
        or bc.get("streaming") is True
        or get("time_to_first_chunk") is not None
        or _is_positive_number(get("time_to_first_token"))
    )
    if is_streaming:
        return True

    estimated_output = _non_neg_int(get("token_output_estimated"))
    if estimated_output is None:
        estimated_output = _non_neg_int(get("estimated_output"))
    if estimated_output is None:
        estimated_output = _non_neg_int(bc.get("token_output_estimated"))
    actual_output = _non_neg_int(get("token_output")) or 0
    return (estimated_output is not None and estimated_output > 0) or actual_output > 0


def reported_cache(record: Any) -> int | None:
    """保留供应商明确上报的零；旧记录默认的零无足够证据，中转流式畸变样本豁免返回 None。"""
    if is_cache_metering_distorted(record):
        return None
    get = record.get if isinstance(record, Mapping) else lambda k: getattr(record, k, None)
    bc = get("billing_context")
    bc = bc if isinstance(bc, Mapping) else {}
    if bc.get("cache_reported") is False:
        return None
    explicit = get("cache_read")
    if explicit is not None:
        return int(explicit)
    cached = get("token_input_cached")
    if cached is None:
        return None
    cached_int = int(cached)
    if cached_int > 0:
        return cached_int
    usage_source = str(get("usage_source") or bc.get("usage_source") or "").strip().lower()
    if usage_source == "provider" or bc.get("cache_reported") is True:
        return 0
    return None


def summarize_cache_samples(records: Iterable[Any]) -> dict[str, Any]:
    """统一聚合缓存命中率、有效样本、真 0% 样本、中转流式畸变豁免样本与未知样本（纯函数）。"""
    rates: list[float] = []
    cache_zero = 0
    distorted = 0
    unknown = 0
    for rec in records or ():
        if is_cache_metering_distorted(rec):
            distorted += 1
            continue
        get = rec.get if isinstance(rec, Mapping) else lambda k: getattr(rec, k, None)
        cache_read = reported_cache(rec)
        rate = hit_rate(
            cache_read,
            get("token_input_other"),
            get("cache_creation"),
        )
        if rate >= 0:
            rates.append(rate)
            if cache_read == 0:
                cache_zero += 1
        else:
            unknown += 1
    samples = len(rates)
    return {
        "cache_hit_rate": round(sum(rates) / samples, 1) if samples else 0.0,
        "cache_samples": samples,
        "cache_zero": cache_zero,
        "cache_unreported_distorted": distorted,
        "cache_unknown": unknown,
    }


def hit_rate(
    cache_read: int | None,
    input_other: int | None,
    cache_creation: int | None,
) -> float:
    """计算缓存命中率百分比（纯函数）。

    口径：``cache_read / (cache_read + input_other + cache_creation) * 100``。
    ``cache_read`` 为 None 或分母为 0 时返回 -1（表示「无数据」，不计入告警）。
    """
    if cache_read is None:
        return -1.0
    cr = int(cache_read)
    io = int(input_other or 0)
    cc = int(cache_creation or 0)
    denom = cr + io + cc
    if denom <= 0:
        return -1.0
    return cr * 100.0 / denom


def diagnose_changes(
    current: dict[str, Any],
    last: dict[str, Any],
    flags: dict[str, bool],
) -> list[dict[str, Any]]:
    """对比当前与上一轮上下文签名，返回四类破坏事件（纯函数）。

    Args:
        current: 当前轮签名（``_context_signature`` 产出）。
        last: 上一轮签名（同结构）。
        flags: 各类检测开关，键 ``detect_context_reset`` /
            ``detect_system_prompt_change`` / ``detect_tools_change`` /
            ``detect_order_drift``，缺省视为 True。

    Returns:
        事件列表，每项 ``{"type", "severity", "detail", "before", "after"}``；
        ``before``/``after`` 为裁剪后的上一轮 / 本轮上下文签名（见
        :func:`_summarize`），供前端做结构化前后对比展示；``order_drift`` 的
        ``after`` 额外含 ``first_diverge_at``（首个不一致下标）。无问题返回空。
    """
    events: list[dict[str, Any]] = []
    before = _summarize(last)
    after = _summarize(current)

    def on(name: str) -> bool:
        return bool(flags.get(name, True))

    if on("detect_context_reset"):
        cur_len = int(current.get("history_len", 0) or 0)
        last_len = int(last.get("history_len", 0) or 0)
        if last_len >= 4 and cur_len < last_len * 0.5:
            events.append(
                {
                    "type": "context_reset",
                    "severity": "high",
                    "detail": f"历史长度骤降 {last_len} → {cur_len}，缓存大概率全失效",
                    "before": before,
                    "after": after,
                }
            )

    if on("detect_system_prompt_change"):
        if current.get("system_hash") or last.get("system_hash"):
            if current.get("system_hash") != last.get("system_hash"):
                old_sys = str(last.get("system_text") or "")
                new_sys = str(current.get("system_text") or "")
                ev_before = dict(before)
                ev_after = dict(after)
                if old_sys or new_sys:
                    ev_before["system_chars"] = len(old_sys)
                    ev_before["system_lines"] = len(old_sys.splitlines()) if old_sys else 0
                    ev_after["system_chars"] = len(new_sys)
                    ev_after["system_lines"] = len(new_sys.splitlines()) if new_sys else 0
                sd = _line_diff(
                    old_sys,
                    new_sys,
                    max_lines=24,
                    max_line_len=160,
                    context_lines=2,
                    max_chars=MAX_CACHE_EVENT_BLOB_CHARS - 512,
                )
                if sd is not None:
                    ev_after["system_diff"] = sd
                    ev_after["diff_summary"] = {
                        "added_lines": sum(1 for d in sd if d.get("op") == "+"),
                        "removed_lines": sum(1 for d in sd if d.get("op") == "-"),
                        "before_chars": len(old_sys),
                        "after_chars": len(new_sys),
                    }
                events.append(
                    {
                        "type": "system_prompt_change",
                        "severity": "high",
                        "detail": "system prompt 内容变化，前缀缓存失效",
                        "before": compact_event_payload(ev_before),
                        "after": compact_event_payload(ev_after),
                    }
                )

    if on("detect_tools_change"):
        if current.get("tools_hash") != last.get("tools_hash"):
            # 仅当至少一轮有 tools 才报（避免空对空误报）
            if current.get("tools_hash") or last.get("tools_hash"):
                # 工具定义变更：存储紧凑结构化差异与有界摘录（<= 2KB），
                # 避免把超大工具定义全文直接写入 DB。
                b_extra, a_extra = build_compact_tools_diff(
                    str(last.get("tools_text") or ""),
                    str(current.get("tools_text") or ""),
                    max_blob_chars=MAX_CACHE_EVENT_BLOB_CHARS,
                )
                ev_before = {**before, **b_extra}
                ev_after = {**after, **a_extra}
                events.append(
                    {
                        "type": "tools_change",
                        "severity": "medium",
                        "detail": "工具定义变化，破坏缓存键",
                        "before": compact_event_payload(ev_before),
                        "after": compact_event_payload(ev_after),
                    }
                )

    if on("detect_order_drift"):
        cur_hashes = list(current.get("contexts_hashes", []) or [])
        last_hashes = list(last.get("contexts_hashes", []) or [])
        if last_hashes and len(cur_hashes) >= len(last_hashes):
            # 正常追加：本轮前 len(last) 条应与上一轮完全一致
            if cur_hashes[: len(last_hashes)] != last_hashes:
                # 找首个不一致下标，供前端精确定位漂移位置
                diverge = 0
                for i, h in enumerate(last_hashes):
                    if i >= len(cur_hashes) or cur_hashes[i] != h:
                        diverge = i
                        break
                events.append(
                    {
                        "type": "order_drift",
                        "severity": "medium",
                        "detail": "历史消息顺序或内容漂移，前缀缓存失效",
                        "before": before,
                        "after": {**after, "first_diverge_at": diverge},
                    }
                )

    return events


class CacheDiagMixin:
    """缓存破坏四类诊断的 Mixin。"""

    # 由 ``Main`` 宿主提供（Mixin 不定义 ``__init__``）。
    context: Any
    config: Any
    # 兄弟 StoreMixin 提供（事件落库）。
    save_cache_event: Any
    query_cache_events: Any

    # 上一轮上下文签名：key=umo（用于跨轮对比；事件本身落库 CacheEvent）。
    _last_ctx: dict[str, dict[str, Any]]

    def __init_cache_diag__(self) -> None:
        """惰性初始化上下文签名字典（多 Mixin 安全，幂等）。"""
        if getattr(self, "_last_ctx", None) is None:
            self._last_ctx = {}

    def _cache_diag_flags(self) -> dict[str, bool]:
        cfg = get_config(getattr(self, "cfg", None), "cache_diag", {}) or {}
        return cfg if isinstance(cfg, dict) else {}

    def _hit_rate_threshold(self) -> float:
        cfg = self._cache_diag_flags()
        try:
            return float(cfg.get("cache_hit_rate_alert_threshold", 30) or 0)
        except (TypeError, ValueError):
            return 30.0

    def _resolve_diag_provider(self, umo: str, *, event: Any = None) -> Any:
        """解析本次请求对应的 Provider 对象，供线协议工具 schema 哈希使用。"""
        ctx = getattr(self, "context", None)
        getter = getattr(ctx, "get_using_provider", None)
        if callable(getter):
            try:
                return getter(umo)
            except Exception:
                return None
        return None

    def _context_signature(
        self,
        req: ProviderRequest,
        *,
        provider: Any = None,
        wire_protocol: str | None = None,
    ) -> dict[str, Any]:
        """从 req 提取上下文签名（确定性 hash + 历史长度）。

        工具定义按实际线协议（Gemini ``google_schema()`` / Anthropic
        ``anthropic_schema()`` / OpenAI ``openai_schema()``）提取并哈希，
        精确捕获各协议下的工具顺序漂移与 schema 变换。

        除 hash 外，额外保留 ``system_text`` / ``tools_text`` 原始文本——这两者只进
        内存 ``_last_ctx[umo]``（供下一轮计算紧凑 diff），**不**经 :func:`_summarize`
        全量落库，避免 DB 行膨胀。
        """
        try:
            system = getattr(req, "system_prompt", "") or ""
            func_tool = getattr(req, "func_tool", None)
            contexts = list(getattr(req, "contexts", None) or [])
            contexts_hashes = [_hash_text(m) for m in contexts]
            proto = (
                wire_protocol.strip().lower()
                if isinstance(wire_protocol, str) and wire_protocol.strip()
                else detect_wire_protocol(provider)
            )
            # 展示文本会裁切长行且省略 enum/nested schema，必须按实际线协议 schema 哈希。
            tools_signature = extract_tools_wire_schema(func_tool, proto)
            return {
                "system_hash": _hash_text(system) if system else "",
                "tools_hash": _hash_text(tools_signature) if tools_signature else "",
                "wire_protocol": proto,
                "contexts_hashes": contexts_hashes,
                "history_len": len(contexts),
                "system_text": system,
                "tools_text": _format_tools(func_tool) if func_tool is not None else "",
            }
        except Exception:
            return {
                "system_hash": "",
                "tools_hash": "",
                "wire_protocol": "openai",
                "contexts_hashes": [],
                "history_len": 0,
                "system_text": "",
                "tools_text": "",
            }

    async def run_cache_diag(
        self,
        req: ProviderRequest,
        umo: str,
        *,
        event: Any = None,
    ) -> list[dict[str, Any]]:
        """对比上一轮上下文签名做四类诊断，事件落库。

        在 ``on_llm_request_tail`` 调用（此时 req 为最终态）。返回事件列表，同时
        把每个事件写入 ``CacheEvent`` 表（重载不丢，可查询）。任何异常降级为空。
        """
        self.__init_cache_diag__()
        try:
            provider = self._resolve_diag_provider(umo, event=event)
            current = self._context_signature(req, provider=provider)
            last = self._last_ctx.get(umo, {}) if umo else {}
            events = diagnose_changes(current, last, self._cache_diag_flags()) if last else []
            for ev in events:
                ev["umo"] = umo
                try:
                    await self.save_cache_event(
                        {
                            "umo": umo,
                            "type": ev.get("type", ""),
                            "severity": ev.get("severity", "medium"),
                            "detail": ev.get("detail", ""),
                            "before": ev.get("before"),
                            "after": ev.get("after"),
                        }
                    )
                except Exception:
                    pass
            if umo:
                self._last_ctx[umo] = current
            return events
        except Exception:
            return []

    def check_hit_rate(self, record: Any) -> tuple[float, bool]:
        """基于补充记录或用量行的 cache 字段计算命中率，判断是否低于阈值需告警。

        ``cache_read`` 显式为 0（provider 报告零命中）时按 0 参与计算；仅当其缺失
        （None）时才回退到 ``token_input_cached``（TokenUsage 的缓存 token 数）。
        若记录属于中转流式未上报真实计量的畸变样本（见 :func:`is_cache_metering_distorted`），
        返回 ``(-1.0, False)`` 豁免低缓存命中告警。

        告警需同时满足：``cache_hit_rate_alert_enabled`` 开关开启 + 阈值 > 0 +
        命中率低于阈值。开关默认关闭，避免误刷屏。

        Returns:
            ``(rate, should_alert)``。``rate`` 为百分比；无数据或畸变豁免时为 -1 且不告警。
        """
        try:
            get = record.get if isinstance(record, Mapping) else lambda k: getattr(record, k, None)
            cache_read = reported_cache(record)
            rate = hit_rate(
                cache_read,
                get("token_input_other"),
                get("cache_creation"),
            )
            if rate < 0:
                return rate, False
            cfg = self._cache_diag_flags()
            if not bool(cfg.get("cache_hit_rate_alert_enabled", False)):
                return rate, False
            threshold = self._hit_rate_threshold()
            return rate, threshold > 0 and rate < threshold
        except Exception:
            return -1.0, False

    async def recent_events(self, umo: str, limit: int = 10) -> list[dict[str, Any]]:
        """返回指定会话最近的缓存诊断事件（供 ``/cache`` 命令展示，读 DB）。"""
        try:
            rows = await self.query_cache_events(umo=umo, limit=limit)
            return [
                {
                    "umo": getattr(r, "umo", "") or "",
                    "type": getattr(r, "type", "") or "",
                    "severity": getattr(r, "severity", "medium") or "medium",
                    "detail": getattr(r, "detail", "") or "",
                    "created_at": getattr(r, "created_at", None),
                }
                for r in rows
            ]
        except Exception:
            return []
