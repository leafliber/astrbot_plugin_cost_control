"""成本计算 Mixin。

根据生效的定价结构（:func:`cost_control.config.get_pricing` 返回的
``{"defaults", "user", "multipliers"}``，运行时再附加 ``provider_clusters``）把
token 用量 / 调用次数 / 请求数换算为 USD 成本。

支持五种计费模式（``mode``）：
- ``per_token``：按 input / input_cached / output（+cache_creation）token 计费，
  USD / 百万 token。内置 ``DEFAULT_PRICING`` 即此模式（按模型名匹配）。
- ``per_turn``：每次 LLM 调用（每条 ProviderStat / CostSupplement 记录）固定 USD/次，
  仅计 LLM 调用次数（不含非 LLM tool 执行）。
- ``per_request``：每次用户请求固定 USD/次；一次请求可能含多次 function-calling LLM
  调用，按 distinct ``request_id`` 计数。
- ``per_tier``：基础价 + context tier（按上下文长度阶梯覆盖）+ service tier（倍率）。
- ``tiered_expr``：New API 兼容表达式动态计费（:mod:`cost_control.expr_eval`）。

匹配优先级（:func:`resolve_pricing`）：模型级手工价 ``provider_id|model`` → 用户确认/
保存过的候选选择（price_catalog）→ 旧 provider 级手工价（模糊）→ 自动匹配的唯一
高置信候选（低于一切手工价）→ 内置默认按模型名匹配（per_token）→ 未定价（成本 0）。
目录导入的 ``tiered_expr`` 规则在转换前先过本地求值器预检，静态非法者被禁用并
回落到后续优先级，避免静默零成本。

核心计算逻辑抽成模块级纯函数（``resolve_pricing`` / ``compute_cost_value``），便于
单元测试；``CostMixin`` 仅做配置读取与委托。

**per_request 数据局限**：``ProviderStat`` 主表无 ``request_id``，只有补充表
``CostSupplement`` 有。故 per_request 仅在 supplement 路径（records 明细、按用户成本）
精确；主表聚合路径（总览 / 预算 / 日报 / analytics）按 per_turn 近似——见各调用点。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from .config import get_enabled_price_sources, get_pricing

if TYPE_CHECKING:
    from astrbot.api.star import Context

# 生产环境经 root logger 汇入 astrbot/loguru；测试经 caplog 可捕获。
logger = logging.getLogger("cost_control.cost")


class TieredExprEvaluationError(ValueError):
    """tiered_expr 无法可靠求值；调用方不得把它当作零成本。"""


@lru_cache(maxsize=4096)
def _normalize_model_name(name: str) -> str:
    """把模型名 / provider_id 规范化为统一比较形式（用于模糊匹配）。

    处理实际调用中常见的写法差异：

    - **去命名空间前缀**：取最后一段路径（``a/b/c`` → ``c``）——剥离 OpenRouter /
      NewAPI 风格的厂商前缀（``minimax/MiniMax-M2.7`` → ``MiniMax-M2.7``、
      ``newapi/moonshotai/kimi-k2.6`` → ``kimi-k2.6``）。
    - **统一分隔符**：下划线 / 空格 / 点 → 连字符（``MiniMax_M2.7`` → ``MiniMax-M2-7``），
      随后折叠重复连字符、去首尾连字符——让 ``claude-sonnet-4-5``（连字符）与
      ``claude-sonnet-4.5``（点）这类版本号写法对齐。
    - **小写**。

    内置 ``DEFAULT_PRICING`` 的 key 是小写、连字符分隔、无前缀的 slug；本函数把 target
    拉到同形态，使精确 / 前缀匹配能直接命中（而非仅靠子串兜底）。对 key 自身也规范一遍，
    保证双向一致。结果带 ``lru_cache``，DEFAULT_PRICING 约 300 键重复调用零开销。
    """
    s = name.rsplit("/", 1)[-1].strip()
    s = s.replace("_", "-").replace(" ", "-").replace(".", "-")
    while "--" in s:
        s = s.replace("--", "-")
    return s.strip("-").lower()


def _best_match_key(target: str | None, table: Mapping[str, Any]) -> str | None:
    """在 ``table`` 的键中为 ``target`` 选最佳匹配键（模糊匹配，应对各种写法）。

    四级回退，每级取**最长候选**（最具体优先），命中即返回：

    1. **原样精确**（大小写敏感）：``target`` 原形直接命中 table；
    2. **规范化精确**：target 与 key 经 :func:`_normalize_model_name` 拉到同形态
       （剥前缀、统一分隔符、小写）后相等——命中厂商前缀（``minimax/MiniMax-M2.7``）、
       多层命名空间（``newapi/moonshotai/kimi-k2.6``）、下划线 / 空格分隔
       （``MiniMax_M2.7``）、大小写差异（``GLM-4.5``）；
    3. **规范化前缀**：规范化后的 target 以规范化后的 key 开头——处理版本 / 日期后缀
       （``claude-sonnet-4-5-20250929`` → ``claude-sonnet-4.5``、
       ``anthropic/claude-sonnet-4-5-20250929``、``qwen3-max-20241115``）；
    4. **规范化学串**：规范化后的 target 包含规范化后的 key——最后兜底。

    该函数同时驱动 :func:`match_pricing`（默认价按模型名匹配）与 :func:`resolve_pricing`
    的用户定价 provider_id 模糊匹配，故两者规则一致。
    """
    if not target:
        return None
    if target in table:
        return target
    nt = _normalize_model_name(target)
    if not nt:
        return None
    normed = [(_normalize_model_name(k), k) for k in table]
    exact = [k for nk, k in normed if nk == nt]
    if exact:
        exact.sort(key=len, reverse=True)
        return exact[0]
    candidates = [k for nk, k in normed if nk and nt.startswith(nk)]
    if not candidates:
        candidates = [k for nk, k in normed if nk and nk in nt]
    if candidates:
        candidates.sort(key=len, reverse=True)
        return candidates[0]
    return None


def match_pricing(
    model: str | None,
    pricing: dict[str, dict[str, float]],
) -> dict[str, float] | None:
    """按模型名匹配**默认单价表**（:func:`_best_match_key` 三级算法）。

    仅作用于 :func:`get_pricing` 返回的 ``defaults`` 空间（key=模型名，per_token）。
    用户按 provider_id 的覆盖在 :func:`resolve_pricing` 中优先处理，不经过本函数。

    Args:
        model: 实际模型名（可能带厂商前缀、版本 / 日期后缀、变体）。
        pricing: 默认单价表（``get_pricing(...)["defaults"]``）。

    Returns:
        匹配到的单价 dict，或 ``None``（无任何匹配）。
    """
    key = _best_match_key(model, pricing)
    return pricing[key] if key is not None else None


_PER_TOKEN_FIELDS: tuple[str, ...] = ("input", "input_cached", "output", "cache_creation")


def resolve_pricing(
    provider_id: str | None,
    model: str | None,
    pricing: dict[str, Any],
) -> dict[str, Any] | None:
    """解析生效的计费规则（六级优先级，见模块 docstring）。

    1. 模型级手工价 ``user["provider_id|model"]``（精确，不参与模糊匹配）。
    2. 持久化的价格选择（``selections`` → ``catalog``，用户在定价页确认过）。
    3. 旧 provider 级手工价 ``user[provider_id]`` 模糊匹配（精确 > 前缀 > 子串，最长优先）。
    4. 自动匹配的目录候选（唯一高置信、不落盘；低于一切手工价）。
    5. 内置默认表按模型名匹配（per_token）。
    6. 未定价 → None（成本 0）。

    ``pricing`` 通过注入 ``catalog`` / ``selections`` 键携带价格目录与选择（缺省为空）。
    用户 per_token 未配置字段经 :func:`_inherit_per_token` 从候选/默认价继承（AC7）。

    Returns:
        规范化规则 dict（``per_token``/``per_turn``/``per_request``/``per_tier``/
        ``tiered_expr``），或 ``None``。
    """
    rule = _resolve_base_pricing(provider_id, model, pricing)
    if rule is None:
        return None
    return _apply_cluster_multiplier(rule, provider_id, pricing)


def _resolve_base_pricing(
    provider_id: str | None,
    model: str | None,
    pricing: dict[str, Any],
) -> dict[str, Any] | None:
    """解析未套用供应商倍率与分时策略的基础规则。"""
    user = pricing.get("user") if isinstance(pricing, dict) else None
    user = user if isinstance(user, dict) else {}
    rule: dict[str, Any] | None = None
    if provider_id and model:
        # 1. 模型级手工价（精确 key）
        exact = user.get(f"{provider_id}|{model}")
        if isinstance(exact, dict) and exact.get("mode"):
            return _inherit_per_token(exact, provider_id, model, pricing)
    # 2. 持久化的价格选择（用户在定价页确认/保存过的候选，始终视为显式覆盖）
    if provider_id:
        sel = _persisted_selection(provider_id, model, pricing)
        if sel is not None:
            return sel
    # 3. 旧 provider 级手工价（模糊，排除模型级 key）——优先于未确认的自动候选
    if provider_id:
        legacy = {k: v for k, v in user.items() if "|" not in k}
        key = _best_match_key(provider_id, legacy)
        if key is not None:
            candidate = user[key]
            if isinstance(candidate, dict) and candidate.get("mode"):
                rule = _inherit_per_token(candidate, provider_id, model, pricing)
    if rule is not None:
        return rule
    # 4. 自动匹配的目录候选（唯一高置信、不落盘）——低于一切手工价
    if provider_id:
        auto = _auto_selection(provider_id, model, pricing)
        if auto is not None:
            return auto
    # 5. 内置默认表
    defaults = pricing.get("defaults") if isinstance(pricing, dict) else None
    matched_model: str | None = None
    if isinstance(defaults, dict):
        matched_model = _best_match_key(model, defaults)
        if matched_model is not None:
            prices = defaults[matched_model]
            if isinstance(prices, dict) and prices:
                rule = {"mode": "per_token", **prices}
    if rule is None:
        return None
    return rule


def resolve_effective_pricing(
    provider_id: str | None,
    model: str | None,
    pricing: dict[str, Any],
    created_at: Any,
) -> dict[str, Any] | None:
    """解析指定计费时刻的最终规则。

    分时策略是基础定价之上的正交层：模型级精确策略优先于 Provider 级精确策略；
    未命中时间段时原样使用基础规则。最后统一应用 Provider Source 聚类倍率。
    时间缺失时不会用当前时刻猜测，而是安全回退基础规则。
    """
    from .pricing_schedule import match_pricing_period

    base = _resolve_base_pricing(provider_id, model, pricing)
    schedules = pricing.get("schedules") if isinstance(pricing, dict) else None
    schedule: dict[str, Any] | None = None
    if provider_id and isinstance(schedules, dict):
        if model:
            exact = schedules.get(f"{provider_id}|{model}")
            if isinstance(exact, dict):
                schedule = exact
        if schedule is None:
            candidate = schedules.get(provider_id)
            if isinstance(candidate, dict):
                schedule = candidate
    period = None
    if schedule is not None:
        period = match_pricing_period(
            schedule,
            created_at,
            default_timezone=str(pricing.get("timezone") or "UTC"),
        )
    rule = base
    if isinstance(period, dict):
        adjustment = period.get("adjustment")
        if isinstance(adjustment, dict):
            kind = str(adjustment.get("type") or "")
            if kind == "multiplier" and rule is not None:
                # 0 是合法分时倍率（该时段计零成本），不能用 ``or`` 兜底，否则 0 会被吞成 1。
                raw_value = adjustment.get("value")
                value = float(raw_value) if raw_value is not None else 1.0
                rule = _apply_rule_multiplier(rule, value)
            elif kind == "override" and isinstance(adjustment.get("rule"), dict):
                override = dict(adjustment["rule"])
                if rule is not None and "currency" not in override:
                    override["currency"] = rule.get("currency", "USD")
                if (
                    rule is not None
                    and override.get("mode") == "per_token"
                    and rule.get("mode") == "per_token"
                ):
                    for field in _PER_TOKEN_FIELDS:
                        if override.get(field) is None:
                            override[field] = _inherited_price(
                                rule.get(field), rule, override, pricing
                            )
                rule = override
        if rule is not None:
            rule = dict(rule)
            rule["_pricing_period_id"] = str(period.get("id") or "")
            rule["_pricing_period_name"] = str(period.get("name") or period.get("id") or "")
    if rule is None:
        return None
    return _apply_cluster_multiplier(rule, provider_id, pricing)


def _apply_cluster_multiplier(
    rule: dict[str, Any],
    provider_id: str | None,
    pricing: dict[str, Any],
) -> dict[str, Any]:
    """按 AstrBot Provider Source 聚类倍率调整规则副本，不修改基础价格。"""
    multipliers = pricing.get("multipliers") if isinstance(pricing, dict) else None
    provider_clusters = pricing.get("provider_clusters") if isinstance(pricing, dict) else None
    if (
        not provider_id
        or not isinstance(multipliers, dict)
        or not isinstance(provider_clusters, dict)
    ):
        return rule
    cluster_id = provider_clusters.get(provider_id)
    if not cluster_id:
        return rule
    try:
        # 0 是合法聚类倍率（该分组计零成本），不能用 ``or`` 兜底，否则 0 会被吞成 1。
        raw = multipliers.get(cluster_id)
        multiplier = float(raw) if raw is not None else 1.0
    except (TypeError, ValueError):
        return rule
    if multiplier < 0 or abs(multiplier - 1.0) <= 1e-12:
        return rule
    return _apply_rule_multiplier(rule, multiplier)


def _apply_rule_multiplier(rule: dict[str, Any], multiplier: float) -> dict[str, Any]:
    """对任意现有定价模式应用倍率，返回深度足够的副本。"""
    out = dict(rule)
    mode = str(out.get("mode", "per_token") or "per_token")
    if mode == "per_token":
        for field in ("input", "input_cached", "output", "cache_creation"):
            value = out.get(field)
            if value is not None:
                out[field] = float(value or 0.0) * multiplier
        return out
    if mode in ("per_turn", "per_request"):
        if out.get("price") is not None:
            out["price"] = float(out.get("price", 0.0) or 0.0) * multiplier
        return out
    if mode == "per_tier":
        # 结构化深拷贝缩放，绝不修改持久化的 base/context_tiers/service_tiers。
        # 只缩放绝对单价；service tier 的 *_multiplier 是相对系数，必须原样保留，
        # 仅目录中无法换算倍率的绝对字段（如基础价为 0）随其它单价一起缩放。
        out["base"] = _scaled_price_map(rule.get("base"), multiplier)
        out["context_tiers"] = [
            _scaled_price_map(t, multiplier) if isinstance(t, dict) else t
            for t in rule.get("context_tiers") or []
        ]
        out["service_tiers"] = [
            _scaled_price_map(t, multiplier) if isinstance(t, dict) else t
            for t in rule.get("service_tiers") or []
        ]
        return out
    if mode == "tiered_expr":
        # 表达式语义不在单价层套倍率，改为在成本结果层乘回；分时与聚类倍率可叠加。
        # 0 是合法倍率（计零成本），不能用 ``or`` 兜底，否则 0 会被吞成 1。
        raw = out.get("cluster_multiplier")
        current = float(raw) if raw is not None else 1.0
        out["cluster_multiplier"] = current * multiplier
    return out


def _scaled_price_map(prices: Any, multiplier: float) -> dict[str, Any]:
    """复制并缩放一组价格字段；非数值/None 字段原样保留。"""
    src = prices if isinstance(prices, dict) else {}
    out: dict[str, Any] = dict(src)
    for field in _PER_TOKEN_FIELDS:
        value = src.get(field)
        if value is not None:
            try:
                out[field] = float(value) * multiplier
            except (TypeError, ValueError):
                continue
    return out


def _persisted_selection(
    provider_id: str | None, model: str | None, pricing: dict[str, Any]
) -> dict[str, Any] | None:
    """解析持久化的价格选择（定价页确认/保存过），始终视为用户的显式覆盖。"""
    if not provider_id or not model or not isinstance(pricing, dict):
        return None
    selections = pricing.get("selections")
    catalog = pricing.get("catalog")
    if not (isinstance(selections, dict) and isinstance(catalog, dict)):
        return None
    per_model = selections.get(provider_id)
    if not isinstance(per_model, dict):
        return None
    sel = per_model.get(model)
    if not isinstance(sel, dict):
        return None
    price_key = sel.get("price_key")
    price = catalog.get(price_key) if price_key else None
    if isinstance(price, dict):
        return _catalog_price_to_rule(price)
    return None


def _auto_selection(
    provider_id: str | None, model: str | None, pricing: dict[str, Any]
) -> dict[str, Any] | None:
    """解析自动匹配的目录候选（唯一高置信、不落盘）；优先级低于手工价。

    先查 get_pricing 预算的 ``auto_selected`` 热路径表，未命中才回退实时
    :func:`select_auto_candidate` 匹配。
    """
    if not provider_id or not model or not isinstance(pricing, dict):
        return None
    catalog_obj = pricing.get("catalog_obj")
    if catalog_obj is None:
        return None
    try:
        from .price_catalog import select_auto_candidate

        enabled_sources = pricing.get("enabled_sources")
        source_filter = (
            set(enabled_sources) if isinstance(enabled_sources, (list, set, tuple)) else None
        )
        # get_pricing 已按 (provider, model) 预算自动匹配，热路径直接查表；
        # 未命中才回退实时匹配（走 find_candidates 缓存）。
        auto_selected = pricing.get("auto_selected")
        if isinstance(auto_selected, dict):
            per_model = auto_selected.get(provider_id)
            if isinstance(per_model, dict):
                price_key = per_model.get(model)
                entry = pricing.get("catalog", {}).get(price_key) if price_key else None
                if isinstance(entry, dict):
                    return _catalog_price_to_rule(entry)
        auto = select_auto_candidate(catalog_obj.find_candidates(model, sources=source_filter))
        if auto is not None:
            return _catalog_price_to_rule(auto.price.to_dict())
    except Exception as e:
        logger.debug(
            "[cost_control] 自动价格候选解析失败 provider=%s model=%s class=%s",
            provider_id or "-",
            model or "-",
            type(e).__name__,
            exc_info=True,
        )
        pass
    return None


def catalog_field_values(price: dict[str, Any]) -> dict[str, Any]:
    """把目录的 prompt/completion 字段映射为计费规则的 input/output 字段。"""
    output = price.get("output")
    if output is None:
        output = price.get("completion")
    return {
        "input": price.get("input") if price.get("input") is not None else price.get("prompt"),
        "input_cached": (
            price.get("input_cached")
            if price.get("input_cached") is not None
            else (
                price.get("cache_read")
                if price.get("cache_read") is not None
                else price.get("cache")
            )
        ),
        "output": output,
        "cache_creation": price.get("cache_creation"),
    }


def _catalog_context_tier_to_rule(tier: dict[str, Any]) -> dict[str, Any] | None:
    """将 catalog context tier 转为 per_tier 的用户规则字段。"""
    try:
        threshold = int(tier["threshold_tokens"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return {"threshold_tokens": threshold, **catalog_field_values(tier)}


def _catalog_service_tier_to_rule(
    tier: dict[str, Any], base: dict[str, Any]
) -> dict[str, Any] | None:
    """将 catalog service tier 的绝对单价换算为 per_tier 的字段倍率。"""
    match = str(tier.get("match") or tier.get("service_tier") or "").strip()
    if not match:
        return None
    out: dict[str, Any] = {"match": match}
    absolute = catalog_field_values(tier)
    for field in _PER_TOKEN_FIELDS:
        multiplier_key = f"{field}_multiplier"
        if tier.get(multiplier_key) is not None:
            out[multiplier_key] = tier[multiplier_key]
            continue
        value = absolute.get(field)
        base_value = base.get(field)
        if value is None:
            continue
        if base_value is None or base_value == 0:
            # 免费或缺失的基础字段无法用除法换算倍率，但付费服务档的绝对价
            # 仍必须保留，不能因为分母为 0 就把该档也按免费算。
            out[field] = value
            continue
        try:
            out[multiplier_key] = float(value) / float(base_value)
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    return out if len(out) > 1 else None


@lru_cache(maxsize=512)
def _expr_validate_error(expr: str) -> str | None:
    """表达式本地校验错误文本（合法返回 None）。

    同时服务两个需求：目录导入/解析预检的合法性判定（避免热路径反复跑验证向量），
    以及 debug 日志的安全可诊断信息。返回值可能含表达式的片段——计费公式本身非敏感，
    但绝不含凭据/请求体；截断至 80 字符防日志膨胀。
    """
    from .expr_eval import validate_tiered_expr

    try:
        err = validate_tiered_expr(expr)
    except Exception as e:
        return f"{type(e).__name__}: {e}"[:120]
    return (err or None) if err is None else err.replace("\n", " ")[:80]


def _catalog_price_to_rule(price: dict[str, Any]) -> dict[str, Any] | None:
    """把目录价格条目转为内部计费规则，兼容 catalog 与用户规则的不同字段名。

    ``tiered_expr`` 条目在转换前做本地求值器预检：上游目录中历史导入的非法表达式
    在此被直接禁用（返回 None，优先级链继续向后回落），绝不落入“运行时失败→0 成本”
    的静默路径。合法性结果带 lru_cache，热路径零额外解析开销。
    """
    mode = str(price.get("mode") or "per_token")
    if mode == "tiered_expr":
        expr = str(price.get("expr") or "")
        err = _expr_validate_error(expr)
        if err is not None:
            logger.debug("[cost_control] 目录 tiered_expr 预检失败，规则禁用 reason=%s", err)
            return None
    cur = str(price.get("currency") or "USD").strip().upper() or "USD"
    if mode == "per_token":
        fields = catalog_field_values(price)
        if fields["input_cached"] is None:
            fields["input_cached"] = fields["input"]
        return {"mode": "per_token", "currency": cur, **fields}
    if mode == "per_tier":
        base = catalog_field_values(price)
        if base["input_cached"] is None:
            base["input_cached"] = base["input"]
        context_tiers = [
            converted
            for raw in (price.get("context_tiers") or [])
            if isinstance(raw, dict)
            if (converted := _catalog_context_tier_to_rule(raw)) is not None
        ]
        service_tiers = [
            converted
            for raw in (price.get("service_tiers") or [])
            if isinstance(raw, dict)
            if (converted := _catalog_service_tier_to_rule(raw, base)) is not None
        ]
        return {
            "mode": "per_tier",
            "currency": cur,
            "base": base,
            "context_tiers": context_tiers,
            "service_tiers": service_tiers,
        }
    if mode == "tiered_expr":
        return {"mode": "tiered_expr", "expr": price.get("expr"), "currency": cur}
    if mode in ("per_turn", "per_request"):
        return {"mode": mode, "price": price.get("price", 0.0), "currency": cur}
    return None


def _inherited_price(
    value: Any,
    source: dict[str, Any],
    target: dict[str, Any],
    pricing: dict[str, Any],
) -> Any:
    """继承字段时先统一币种，防止 USD 默认价被直接标记为用户的 CNY 单价。"""
    if value is None:
        return None
    from .exchange_rates import convert

    return convert(
        value,
        str(source.get("currency") or "USD"),
        str(target.get("currency") or "USD"),
        pricing.get("exchange_rates"),
    )


def _inherit_per_token(
    rule: dict[str, Any], provider_id: str | None, model: str | None, pricing: dict[str, Any]
) -> dict[str, Any]:
    """用户 per_token 未配置字段从候选/默认价继承；无回落时缺省字段按 0。

    仅作用于带 ``configured`` 标志的用户 per_token 规则；defaults/catalog 规则字段完整
    （无 ``configured``），直接返回。
    """
    if rule.get("mode") != "per_token":
        return rule
    configured = rule.get("configured")
    if not isinstance(configured, dict):
        return rule
    fallback = _fallback_per_token(provider_id, model, pricing) or {}
    out = dict(rule)
    for f in _PER_TOKEN_FIELDS:
        if configured.get(f) and out.get(f) is not None:
            continue  # 用户显式提供
        fb = fallback.get(f)
        if fb is not None:
            out[f] = _inherited_price(fb, fallback, out, pricing)
        elif f != "cache_creation":
            out[f] = 0.0  # cache_creation 留 None，由 _cost_per_token 回退 input
    return out


def _fallback_per_token(
    provider_id: str | None, model: str | None, pricing: dict[str, Any]
) -> dict[str, Any] | None:
    """per_token 继承的回落价：候选（持久化选择或自动候选的 per_token）优先，其次内置默认表。"""
    sel = _persisted_selection(provider_id, model, pricing)
    if sel is None and provider_id:
        sel = _auto_selection(provider_id, model, pricing)
    if sel is not None and sel.get("mode") == "per_token":
        return sel
    defaults = pricing.get("defaults") if isinstance(pricing, dict) else None
    if isinstance(defaults, dict):
        d = match_pricing(model, defaults)
        if d:
            return {"mode": "per_token", **d}
    return None


def _cache_creation_price(src: dict[str, Any], input_price: float) -> float:
    """读 cache_creation 单价；None / 非法值回退 input 价。

    0 是合法单价（显式免费，如 New API ``create_cache_ratio: 0``），不能用
    ``or`` 兜底，否则显式免费会被当成未配置而按 input 价多计费。
    """
    raw = src.get("cache_creation")
    if raw is None:
        return input_price
    try:
        return float(raw)
    except (TypeError, ValueError):
        return input_price


def _cost_per_token(usage: dict[str, Any], rule: dict[str, Any]) -> float:
    """per_token 模式成本（USD）。单价 USD / 百万 token。"""
    input_price = float(rule.get("input", 0.0) or 0.0)
    cached_price = float(rule.get("input_cached", 0.0) or 0.0)
    output_price = float(rule.get("output", 0.0) or 0.0)
    # cache_creation 单价缺省时按 input 价计（缓存写入通常等同或略高于输入）。
    creation_price = _cache_creation_price(rule, input_price)
    cost = (
        int(usage.get("token_input_other", 0) or 0) * input_price
        + int(usage.get("token_input_cached", 0) or 0) * cached_price
        + int(usage.get("token_output", 0) or 0) * output_price
        + int(usage.get("cache_creation") or 0) * creation_price
    ) / 1_000_000.0
    return float(cost)


def _tier_field_prices(usage: dict[str, Any], rule: dict[str, Any]) -> dict[str, Any]:
    """per_tier 当前生效字段价：base ⊕ context tier（阈值升序取最后 ``len > threshold``）。"""
    base = rule.get("base")
    prices: dict[str, Any] = dict(base) if isinstance(base, dict) else {}
    total_in = (
        int(usage.get("token_input_other", 0) or 0)
        + int(usage.get("token_input_cached", 0) or 0)
        + int(usage.get("cache_creation") or 0)
    )
    tiers = (x for x in (rule.get("context_tiers") or []) if isinstance(x, dict))
    for t in sorted(tiers, key=lambda x: int(x.get("threshold_tokens", 0) or 0)):
        try:
            thr = int(t.get("threshold_tokens", 0) or 0)
        except (TypeError, ValueError):
            continue
        if total_in > thr:
            for f in _PER_TOKEN_FIELDS:
                if t.get(f) is not None:
                    prices[f] = t[f]
    return prices


def _cost_per_tier(usage: dict[str, Any], rule: dict[str, Any]) -> float:
    """per_tier 模式成本（USD）：context tier 覆盖 + service tier 倍率，再四类 token 计价。"""
    prices = _tier_field_prices(usage, rule)
    # service tier 倍率：兼容旧扁平 billing_context.service_tier 与新 params 嵌套形态。
    ctx = usage.get("billing_context")
    if not isinstance(ctx, dict):
        ctx = {}
    ctx_params = ctx.get("params")
    svc = (
        (ctx_params.get("service_tier") if isinstance(ctx_params, dict) else None)
        or ctx.get("service_tier")
        or usage.get("service_tier")
    )
    if svc:
        for s in rule.get("service_tiers") or []:
            if not isinstance(s, dict):
                continue
            if str(s.get("match", "")).lower() != str(svc).lower():
                continue
            for f in _PER_TOKEN_FIELDS:
                if s.get(f) is not None:
                    prices[f] = s[f]
                m = s.get(f + "_multiplier")
                if m is not None and prices.get(f) is not None:
                    prices[f] = float(prices[f]) * float(m)
    input_price = float(prices.get("input") or 0.0)
    cached_price = float(prices.get("input_cached") or 0.0)
    output_price = float(prices.get("output") or 0.0)
    creation_price = _cache_creation_price(prices, input_price)
    cost = (
        int(usage.get("token_input_other", 0) or 0) * input_price
        + int(usage.get("token_input_cached", 0) or 0) * cached_price
        + int(usage.get("token_output", 0) or 0) * output_price
        + int(usage.get("cache_creation") or 0) * creation_price
    ) / 1_000_000.0
    return float(cost)


# New API 变量 opt-in 归一化：默认 p 吞并缓存读（cr）、5m 缓存写（cc）、1h 缓存写
# （cc1h）各细分桶；表达式一旦显式引用某个细分变量，对应桶才从 p 中拆出单独计费，
# 避免同一段 token 被 p 与细分变量双重计费。
def _expr_variables(usage: dict[str, Any], referenced: frozenset[str]) -> dict[str, float]:
    """按 opt-in 规则从 usage 构造表达式变量字典（纯函数）。"""
    other = int(usage.get("token_input_other", 0) or 0)
    cached = int(usage.get("token_input_cached", 0) or 0)
    output = int(usage.get("token_output", 0) or 0)
    creation_total = int(usage.get("cache_creation") or 0)
    creation_1h = min(int(usage.get("cache_creation_1h") or 0), creation_total)
    # 5 分钟创建只在 cc，1 小时创建只在 cc1h，不重复计入。
    cc_5m = creation_total - creation_1h
    p = float(other)
    if "cr" not in referenced:
        p += cached
    if "cc" not in referenced:
        p += cc_5m
    if "cc1h" not in referenced:
        p += creation_1h
    return {
        "p": p,
        "c": float(output),
        "len": float(other + cached + creation_total),
        "cr": float(cached),
        "cc": float(cc_5m),
        "cc1h": float(creation_1h),
        "img": 0.0,
        "img_o": 0.0,
        "ai": 0.0,
        "ao": 0.0,
    }


def _cost_tiered_expr(usage: dict[str, Any], rule: dict[str, Any]) -> float:
    """tiered_expr 模式成本（USD）：表达式原始输出 ``/1_000_000``，回填 ``_matched_tier``。

    失败路径（缺表达式 / 运行时异常）写入 debug 日志和 ``_expr_error``，随后抛出
    :class:`TieredExprEvaluationError`。调用方应保留 NULL/返回显式错误，不得写入假零成本。
    """
    from .expr_eval import eval_tiered_expr, referenced_variables

    expr = str(rule.get("expr") or "")
    if not expr:
        logger.debug(
            "[cost_control] tiered_expr 规则缺表达式 class=missing_expr provider=%s model=%s",
            usage.get("provider_id") or "-",
            usage.get("provider_model") or "-",
        )
        usage["_expr_error"] = "missing_expr"
        raise TieredExprEvaluationError("missing_expr")
    referenced = referenced_variables(expr)
    variables = _expr_variables(usage, referenced)
    ctx = usage.get("billing_context")
    context: dict[str, Any] = dict(ctx) if isinstance(ctx, dict) else {}
    if "created_at" not in context and usage.get("created_at") is not None:
        context["created_at"] = usage.get("created_at")
    try:
        raw, matched = eval_tiered_expr(expr, variables, context)
    except Exception as e:
        logger.debug(
            "[cost_control] tiered_expr 求值失败 class=%s len=%d provider=%s model=%s",
            type(e).__name__,
            len(expr),
            usage.get("provider_id") or "-",
            usage.get("provider_model") or "-",
        )
        usage["_expr_error"] = type(e).__name__
        raise TieredExprEvaluationError(type(e).__name__) from e
    logger.debug(
        "[cost_control] tiered_expr 归一化变量 categories=%s matched_tier=%s len=%d",
        {
            "p_includes_cached": "cr" not in referenced,
            "p_includes_cc5m": "cc" not in referenced,
            "p_includes_cc1h": "cc1h" not in referenced,
            "referenced": sorted(referenced),
        },
        matched or "-",
        len(expr),
    )
    usage["_matched_tier"] = matched  # 供持久化回填
    cost = float(raw) / 1_000_000.0
    # 0 是合法聚类倍率（计零成本），不能用 ``or`` 兜底，否则 0 会被吞成 1。
    raw_multiplier = rule.get("cluster_multiplier")
    multiplier = float(raw_multiplier) if raw_multiplier is not None else 1.0
    return cost * multiplier


def _mark_pricing_period(usage: dict[str, Any], rule: dict[str, Any]) -> None:
    """把命中的分时段写回 usage，供补充记录持久化与诊断。"""
    period_id = rule.get("_pricing_period_id")
    if period_id:
        usage["_pricing_period_id"] = str(period_id)
        usage["_pricing_period_name"] = str(rule.get("_pricing_period_name") or period_id)


def compute_cost_value(
    usage: dict[str, Any],
    provider_id: str | None,
    model: str | None,
    pricing: dict[str, Any],
) -> float:
    """按生效定价把单条 usage 换算为 USD 成本（纯函数，可单测）。

    单条记录场景下：

    - per_token：按 token 四类计算。
    - per_turn：一次调用固定 ``price``（单条 = 1 次）。
    - per_request：**返回 0**——单条无法独立计费（需 distinct request_id 聚合），
      聚合路径见调用方（按 count 近似或按 supplement distinct 精确）。

    Args:
        usage: 聚合用量 dict（``token_input_other`` / ``token_input_cached`` /
            ``token_output`` / ``cache_creation``?）。
        provider_id: Provider ID（用户定价匹配）。
        model: 模型名（默认表匹配）。
        pricing: :func:`get_pricing` 返回的 ``{"defaults", "user"}`` 结构。

    Returns:
        USD 成本（float）。未匹配定价 / per_request 单条时返回 0.0。

    .. note::

        本函数返回的是**原始计费货币金额**（当 entry 指定了 ``currency`` 时，
        实际是该货币金额而非 USD，但历史调用方均按 USD 处理）。新代码应优先使用
        :func:`compute_cost_with_currency` 获取金额 + 货币代码，再按需换算。
    """
    rule = resolve_effective_pricing(provider_id, model, pricing, usage.get("created_at"))
    if rule is None:
        return 0.0
    _mark_pricing_period(usage, rule)
    mode = rule.get("mode", "per_token")
    if mode == "per_token":
        return _cost_per_token(usage, rule)
    if mode == "per_turn":
        return float(rule.get("price", 0.0) or 0.0)
    if mode == "per_tier":
        return _cost_per_tier(usage, rule)
    if mode == "tiered_expr":
        return _cost_tiered_expr(usage, rule)
    # per_request：单条无法独立计费，聚合在调用方处理
    return 0.0


def compute_cost_with_currency(
    usage: dict[str, Any],
    provider_id: str | None,
    model: str | None,
    pricing: dict[str, Any],
) -> tuple[float, str]:
    """按生效定价把单条 usage 换算为**原始计费货币**成本，返回 (金额, 货币代码)（纯函数）。

    与 :func:`compute_cost_value` 的区别：返回值附带定价规则的 ``currency`` 字段
    （默认 ``"USD"``），便于调用方按汇率换算到主货币。

    Args:
        usage: 聚合用量 dict。
        provider_id: Provider ID（用户定价匹配）。
        model: 模型名（默认表匹配）。
        pricing: :func:`get_pricing` 返回的 ``{"defaults", "user"}`` 结构。

    Returns:
        ``(原始货币金额, 货币代码)``。未匹配定价返回 ``(0.0, "USD")``。
        per_request 单条返回 ``(0.0, 货币代码)``（聚合在调用方处理）。
    """
    rule = resolve_effective_pricing(provider_id, model, pricing, usage.get("created_at"))
    if rule is None:
        return 0.0, "USD"
    _mark_pricing_period(usage, rule)
    cur = str(rule.get("currency", "USD") or "USD").strip().upper() or "USD"
    mode = rule.get("mode", "per_token")
    if mode == "per_token":
        return _cost_per_token(usage, rule), cur
    if mode == "per_turn":
        return float(rule.get("price", 0.0) or 0.0), cur
    if mode == "per_tier":
        return _cost_per_tier(usage, rule), cur
    if mode == "tiered_expr":
        return _cost_tiered_expr(usage, rule), cur
    # per_request：单条无法独立计费
    return 0.0, cur


def compute_cost_in_main(
    usage: dict[str, Any],
    provider_id: str | None,
    model: str | None,
    pricing: dict[str, Any],
    main_currency: str,
    rates: dict[str, float],
) -> float:
    """按生效定价算成本并换算到主货币（纯函数）。

    先取原始计费货币金额（:func:`compute_cost_with_currency`），再按汇率换算到
    ``main_currency``。未匹配定价返回 0.0。

    Args:
        usage: 聚合用量 dict。
        provider_id: Provider ID（用户定价匹配）。
        model: 模型名（默认表匹配）。
        pricing: :func:`get_pricing` 返回的结构。
        main_currency: 主货币代码。
        rates: 生效汇率表。

    Returns:
        主货币成本（float，四舍五入 6 位）。
    """
    from .exchange_rates import convert

    raw_cost, cur = compute_cost_with_currency(usage, provider_id, model, pricing)
    if raw_cost <= 0:
        return 0.0
    return round(convert(raw_cost, cur, main_currency, rates), 6)


def compute_row_cost(row: dict[str, Any], pricing: dict[str, Any]) -> float:
    """算单条**聚合行**的成本（供 grouped 聚合路径，纯函数）。

    行须含 ``provider_id`` / ``provider_model`` / ``count`` / token 字段：

    - per_token：按 token 四类计算（token 已在该维度聚合）。
    - per_turn：``count × price``（count = LLM 调用次数）。
    - per_request：**主表无 request_id**，按 ``count × price`` 近似（精确仅 supplement 路径）。
    - 未匹配定价：0.0。
    """
    try:
        provider_id = row.get("provider_id") or None
        model = row.get("provider_model") or row.get("key")
        rule = resolve_effective_pricing(provider_id, model, pricing, row.get("created_at"))
        if rule is None:
            return 0.0
        mode = rule.get("mode", "per_token")
        if mode == "per_token":
            return _cost_per_token(row, rule)
        if mode == "per_tier":
            # 聚合近似：tier 按聚合 len 选择，无 per-record service_tier
            return _cost_per_tier(row, rule)
        if mode == "tiered_expr":
            return _cost_tiered_expr(row, rule)  # 聚合近似
        return int(row.get("count", 0) or 0) * float(rule.get("price", 0.0) or 0.0)
    except TieredExprEvaluationError:
        raise
    except Exception:
        return 0.0


def compute_row_cost_in_main(
    row: dict[str, Any],
    pricing: dict[str, Any],
    main_currency: str,
    rates: dict[str, float],
) -> float:
    """算单条聚合行的成本并换算到主货币（纯函数）。

    与 :func:`compute_row_cost` 同，但先取原始计费货币金额，再按汇率换算到
    ``main_currency``。
    """
    from .exchange_rates import convert

    try:
        provider_id = row.get("provider_id") or None
        model = row.get("provider_model") or row.get("key")
        rule = resolve_effective_pricing(provider_id, model, pricing, row.get("created_at"))
        if rule is None:
            return 0.0
        cur = str(rule.get("currency", "USD") or "USD").strip().upper() or "USD"
        mode = rule.get("mode", "per_token")
        if mode == "per_token":
            raw = _cost_per_token(row, rule)
        elif mode == "per_tier":
            raw = _cost_per_tier(row, rule)  # 聚合近似
        elif mode == "tiered_expr":
            raw = _cost_tiered_expr(row, rule)  # 聚合近似
        else:
            raw = int(row.get("count", 0) or 0) * float(rule.get("price", 0.0) or 0.0)
        return round(convert(raw, cur, main_currency, rates), 6)
    except TieredExprEvaluationError:
        raise
    except Exception:
        return 0.0


def compute_cost_grouped(
    rows: list[dict[str, Any]],
    pricing: dict[str, Any],
) -> float:
    """对 ``query_usage_grouped(by="provider_model")`` 返回的聚合行求总成本（纯函数）。

    等于各行 :func:`compute_row_cost` 之和（四舍五入 6 位）。per_request 在主表
    路径按 per_turn 近似（主表无 request_id）。
    """
    total = 0.0
    for r in rows or []:
        total += compute_row_cost(r, pricing)
    return round(total, 6)


def compute_cost_grouped_in_main(
    rows: list[dict[str, Any]],
    pricing: dict[str, Any],
    main_currency: str,
    rates: dict[str, float],
) -> float:
    """对聚合行求总成本并换算到主货币（纯函数）。

    等于各行 :func:`compute_row_cost_in_main` 之和（四舍五入 6 位）。
    """
    total = 0.0
    for r in rows or []:
        total += compute_row_cost_in_main(r, pricing, main_currency, rates)
    return round(total, 6)


class CostMixin:
    """按生效定价计算 USD 成本的 Mixin。"""

    context: Context
    _pricing_runtime_cache: dict[str, Any] | None = None

    def invalidate_pricing_cache(self, reason: str = "unspecified") -> None:
        """使运行时定价快照失效；同步和配置写入路径必须调用。"""
        self._pricing_runtime_cache = None
        logger.debug("[cost_control] 运行时定价缓存失效 reason=%s", reason)

    def get_pricing(self) -> dict[str, Any]:
        """返回当前生效的定价结构，并注入价格目录、候选选择与供应商聚类映射。

        ``catalog``/``selections`` 供 :func:`resolve_pricing` 做候选价格解析；
        ``provider_clusters`` 供 :func:`_apply_cluster_multiplier` 套用聚类倍率；
        目录不可用或损坏时降级为空（仅靠 defaults/user），保证成本计算永不被打断。
        """
        cached = self._pricing_runtime_cache
        if isinstance(cached, dict):
            logger.debug("[cost_control] 运行时定价缓存命中")
            return cached

        cfg = getattr(self, "cfg", None)
        pricing = get_pricing(cfg)
        pricing["timezone"] = "Asia/Shanghai"
        pricing["enabled_sources"] = get_enabled_price_sources(cfg)
        try:
            from .config import get_price_selections
            from .price_catalog import load_catalog
            from .pricing_clusters import provider_cluster_map_from_config

            pricing["selections"] = get_price_selections(cfg)
            astrbot_config = self.context.get_config() or {}
            try:
                from zoneinfo import ZoneInfo

                timezone = str(
                    astrbot_config.get("timezone", "Asia/Shanghai")
                    if hasattr(astrbot_config, "get")
                    else "Asia/Shanghai"
                )
                pricing["timezone"] = ZoneInfo(timezone).key
            except Exception:
                pricing["timezone"] = "Asia/Shanghai"
            pricing["provider_clusters"] = provider_cluster_map_from_config(astrbot_config)
            data_dir = getattr(self, "_data_dir", None)
            if not data_dir:
                get_data_dir = getattr(self, "get_data_dir", None)
                data_dir = str(get_data_dir()) if callable(get_data_dir) else None
            if data_dir:
                catalog = load_catalog(str(data_dir))
                pricing["catalog"] = {
                    price_key: price.to_dict() for price_key, price in catalog.prices.items()
                }
                pricing["catalog_obj"] = catalog
                pricing["auto_selected"] = self._compute_auto_selected(
                    astrbot_config, catalog, pricing
                )
        except Exception as e:
            pricing.setdefault("provider_clusters", {})
            logger.debug(
                "[cost_control] 运行时定价目录加载失败 class=%s",
                type(e).__name__,
                exc_info=True,
            )
            pass
        self._pricing_runtime_cache = pricing
        logger.debug(
            "[cost_control] 运行时定价缓存重建 catalog_models=%s selections=%s",
            len(pricing.get("catalog", {})),
            sum(
                len(models)
                for models in pricing.get("selections", {}).values()
                if isinstance(models, dict)
            ),
        )
        return pricing

    def _compute_auto_selected(
        self,
        astrbot_config: dict[str, Any],
        catalog: Any,
        pricing: dict[str, Any],
    ) -> dict[str, dict[str, str]]:
        """按 (provider_id, model) 预算自动匹配价格键，供热路径查表。

        与 /pricing 端点的实时计算同口径：主模型 + model_list 启用项，跳过已确认选择。
        """
        from .price_catalog import select_auto_candidate

        result: dict[str, dict[str, str]] = {}
        selections = pricing.get("selections") or {}
        enabled_sources = pricing.get("enabled_sources")
        source_filter = (
            set(enabled_sources) if isinstance(enabled_sources, (list, set, tuple)) else None
        )
        prov_list = astrbot_config.get("provider") if isinstance(astrbot_config, dict) else None
        if not isinstance(prov_list, list):
            return result
        for p in prov_list:
            try:
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("id") or "").strip()
                if not pid:
                    continue
                models: list[str] = []
                main_model = str(p.get("model") or "").strip()
                if main_model:
                    models.append(main_model)
                model_list = p.get("model_list")
                if isinstance(model_list, list):
                    for item in model_list:
                        if not isinstance(item, dict):
                            continue
                        if item.get("enable") is False:
                            continue
                        name = str(item.get("model_name") or item.get("model") or "").strip()
                        legacy_cfg = item.get("model_config")
                        if not name and isinstance(legacy_cfg, dict):
                            name = str(legacy_cfg.get("model") or "").strip()
                        if name and name not in models:
                            models.append(name)
                legacy_model_config = p.get("model_config")
                if isinstance(legacy_model_config, dict):
                    name = str(legacy_model_config.get("model") or "").strip()
                    if name and name not in models:
                        models.append(name)
                per_provider = selections.get(pid) if isinstance(selections, dict) else None
                confirmed = {
                    m
                    for m, sel in (per_provider.items() if isinstance(per_provider, dict) else [])
                    if isinstance(sel, dict) and sel.get("confirmed")
                }
                for model in models:
                    if model in confirmed:
                        continue
                    auto = select_auto_candidate(
                        catalog.find_candidates(model, sources=source_filter)
                    )
                    if auto is not None:
                        result.setdefault(pid, {})[model] = auto.price_key
            except Exception:
                continue
        return result

    def get_main_currency(self) -> str:
        """返回当前主货币代码（默认 ``"USD"``）。"""
        from .config import get_currency_symbol

        return get_currency_symbol(getattr(self, "cfg", None))

    def get_rates(self) -> dict[str, float]:
        """返回当前生效汇率表（合并 config 与 DEFAULT_RATES）。"""
        from .config import get_rates

        return get_rates(getattr(self, "cfg", None))

    async def compute_cost(
        self,
        usage: dict[str, Any],
        provider_id: str | None,
        model: str | None,
    ) -> float:
        """按生效定价把单条 usage 换算为 USD 成本。

        Args:
            usage: 聚合用量 dict。
            provider_id: Provider ID（用户定价匹配）。
            model: 模型名（默认表匹配）。

        Returns:
            USD 成本（float）。
        """
        return compute_cost_value(usage, provider_id, model, self.get_pricing())
