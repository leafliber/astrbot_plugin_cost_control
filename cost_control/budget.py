"""预算 Mixin。

按会话 / 用户 / 模型 / 全局四维，日 / 月两个时间窗，检查 token 用量 / 花费是否
超出 ``budgets`` 与 ``budgets_cost`` 配置的阈值。

**评估顺序（重要）**：

1. **局部阈值**（``budget_overrides``）：按配置顺序扫每条启用的规则，第一条匹配
   当前请求（umo / provider / user）的规则生效。若其 token_limit 或 cost_limit
   任一超限 → 立即返回 ``{exceeded: True, dim: "override:<idx>", ...}``。
2. **全局 5 维**（``budgets`` / ``budgets_cost``）：未匹配 override 时按
   ``_DIM_ORDER`` 顺序逐维比较。首条匹配的局部规则替代全局预算。
3. **默认处理**：全局超限时使用 ``default_on_exceeded``（``"stop" | "fallback" |
   "warn"``）；override 超限时直接用 override 自身的 ``on_exceeded``。

执行动作（``apply_over_limit_chain``）：
- ``stop`` → 发送文案 + stop_event
- ``fallback`` → 遍历 override 自身的 ``fallback_provider_ids`` 逐个尝试
- ``warn`` → 仅发警告，不 stop_event（请求继续走原 Provider）

降级：所有路径 try/except 兜底，绝不阻断主流程。

时区：``ProviderStat.created_at`` 是 UTC aware；预算窗口按 astrbot 主配置
``timezone``（默认 ``Asia/Shanghai``）解释，详见 :func:`resolve_tz`。
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .attributor import _str_tokens
from .config import enabled_overrides, get_config
from .cost import compute_row_cost


def resolve_tz(context: Any) -> ZoneInfo:
    """从 astrbot 主配置读取 ``timezone``（IANA 名，默认 ``Asia/Shanghai``）。

    读 / 解析失败一律回退 ``Asia/Shanghai``，保证不抛异常。
    """
    tz_name = "Asia/Shanghai"
    try:
        cfg = context.get_config()
        val = cfg.get("timezone") if hasattr(cfg, "get") else None
        if val:
            tz_name = str(val)
    except Exception:
        pass
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo("Asia/Shanghai")


def day_window_start(refresh_time: str, now_utc: datetime, tz: ZoneInfo) -> datetime:
    """计算当前「日预算窗口」的起始 UTC 时刻（按本地时区 ``tz`` 解释 ``refresh_time``）。

    算法：把 ``now_utc`` 转到本地时区，取当日 ``refresh_time`` 时刻；若该时刻尚未
    到达则回退到昨日同时刻；最后转回 UTC（用于与 ``created_at`` 比较）。
    """
    hh, mm = 0, 0
    try:
        parts = str(refresh_time).strip().split(":")
        hh = int(parts[0])
        mm = int(parts[1])
    except (ValueError, IndexError):
        hh, mm = 0, 0
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        # 非法时刻（如 25:00）不得让 replace() 抛异常拖垮整个预算检查。
        hh, mm = 0, 0
    now_local = now_utc.astimezone(tz)
    start_local = now_local.replace(hour=hh, minute=mm, second=0, microsecond=0, fold=0)
    # DST 回拨的重复时刻取第一次；跳时产生的不存在时刻按 UTC 归一化后判断，
    # 不能直接比较同一 ZoneInfo 的本地墙上时间，否则可能返回未来的窗口起点。
    if start_local.astimezone(UTC) > now_utc:
        start_local -= timedelta(days=1)
    return start_local.astimezone(UTC)


def month_window_start(now_utc: datetime, tz: ZoneInfo) -> datetime:
    """计算当前「月预算窗口」的起始 UTC 时刻（本地时区本月 1 日 0 点）。"""
    now_local = now_utc.astimezone(tz)
    start_local = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(UTC)


# 维度检查顺序：越局部的越先（单会话 → 单用户 → 单模型 → 全局日 → 全局月）。
_DIM_ORDER = (
    "per_session_daily",
    "per_user_daily",
    "per_model_daily",
    "global_daily",
    "global_monthly",
)


def check_dimensions(
    used: dict[str, int],
    limits: dict[str, int],
) -> dict[str, Any]:
    """逐维比较用量与阈值，返回首个超限维度（纯函数）。"""
    for dim in _DIM_ORDER:
        limit = int(limits.get(dim, 0) or 0)
        if limit <= 0:
            continue
        u = int(used.get(dim, 0) or 0)
        if u >= limit:
            return {"exceeded": True, "dim": dim, "limit": limit, "used": u}
    return {"exceeded": False, "dim": None, "limit": 0, "used": 0}


def check_dimensions_dual(
    used_t: Mapping[str, float],
    used_c: Mapping[str, float],
    limits_t: Mapping[str, float],
    limits_c: Mapping[str, float],
) -> dict[str, Any]:
    """逐维比较 token / cost 用量与阈值，返回首个超限维度 + 指标（纯函数）。

    按 :data:`_DIM_ORDER` 逐维；某维 token 或 cost 任一超限即返回。同维两者都超
    优先报 token（更直观）。``limit <= 0`` 视为该指标不限，跳过。
    """
    for dim in _DIM_ORDER:
        lt = float(limits_t.get(dim, 0) or 0)
        lc = float(limits_c.get(dim, 0) or 0)
        if lt <= 0 and lc <= 0:
            continue
        ut = float(used_t.get(dim, 0) or 0)
        uc = float(used_c.get(dim, 0) or 0)
        if lt > 0 and ut >= lt:
            return {"exceeded": True, "dim": dim, "metric": "token", "limit": lt, "used": ut}
        if lc > 0 and uc >= lc:
            return {"exceeded": True, "dim": dim, "metric": "cost", "limit": lc, "used": uc}
    return {"exceeded": False, "dim": None, "metric": None, "limit": 0.0, "used": 0.0}


def _groups_cost(
    groups: list[dict[str, Any]],
    pricing: dict[str, Any],
) -> float:
    """把 ``query_usage_grouped(by="provider_model")`` 结果按行求和花费（纯函数）。

    每行含 ``provider_id`` / ``provider_model`` / ``count`` / token 字段，委托
    :func:`cost_control.cost.compute_row_cost`（按 provider_id 匹配用户定价、按 mode 计费）。
    """
    total = 0.0
    for g in groups or []:
        try:
            total += compute_row_cost(g, pricing)
        except Exception:
            continue
    return round(total, 6)


def total_tokens(usage: dict[str, Any]) -> int:
    """把三类 token 聚合为总数（纯函数）。"""
    return (
        int(usage.get("token_input_other", 0) or 0)
        + int(usage.get("token_input_cached", 0) or 0)
        + int(usage.get("token_output", 0) or 0)
    )


def truncate_contexts(contexts: Any, token_limit: int) -> list[Any]:
    """保留最近的对话历史，使估算 token 总数不超过 ``token_limit``（纯函数）。"""
    items = list(contexts or [])
    if token_limit <= 0:
        return items
    kept: list[Any] = []
    total = 0
    for c in reversed(items):
        est = _str_tokens(str(c))
        if total + est > token_limit:
            break
        kept.append(c)
        total += est
    kept.reverse()
    return kept


# ===== override 纯函数 =====


def match_override(
    ov: dict[str, Any],
    umo: str,
    user_id: str | None,
    provider_id: str | None,
) -> str | None:
    """判断 override 是否匹配当前请求上下文，返回命中的目标值；不匹配返回 ``None``。

    ``target_type``：
    - ``"umo"`` —— 匹配 ``umo == ov.target_value``
    - ``"provider"`` —— 匹配 ``provider_id == ov.target_value``
    - ``"user"`` —— 匹配 ``user_id == ov.target_value``（``user_id`` 为空时永远不命中）
    """
    if not isinstance(ov, dict):
        return None
    tt = str(ov.get("target_type") or "")
    tv = str(ov.get("target_value") or "")
    if not tv:
        return None
    if tt == "umo":
        return tv if umo == tv else None
    if tt == "provider":
        if not provider_id:
            return None
        return tv if provider_id == tv else None
    if tt == "user":
        if not user_id:
            return None
        return tv if user_id == tv else None
    return None


def default_on_exceeded(cfg: Any) -> str:
    """读取 ``default_on_exceeded``（默认 ``"stop"``；非 stop/fallback/warn 兜底 stop）。"""
    if isinstance(cfg, dict):
        v = str(cfg.get("default_on_exceeded") or "").strip().lower()
        if v in ("stop", "fallback", "warn"):
            return v
    return "stop"


def get_fallback_providers(cfg: Any) -> list[dict[str, Any]]:
    """读取 ``fallback_providers`` 列表（仅返回启用的，规范化字段）。"""
    from .config import enabled_fallback_providers

    raw = None
    if isinstance(cfg, dict):
        raw = cfg.get("fallback_providers")
    return enabled_fallback_providers(raw)


def get_budget_overrides(cfg: Any) -> list[dict[str, Any]]:
    """读取 ``budget_overrides``（仅返回启用的，规范化字段；保持原顺序）。"""
    raw = None
    if isinstance(cfg, dict):
        raw = cfg.get("budget_overrides")
    return enabled_overrides(raw)


class BudgetMixin:
    """四维预算阈值检查的 Mixin。

    依赖兄弟 ``UsageQueryMixin.query_usage`` / ``StoreMixin.query_user_token_total``
    / ``StoreMixin.query_user_cost_total``（由 ``Main`` 多继承提供）。
    """

    # 由 ``Main`` 宿主提供（Mixin 不定义 ``__init__``）。
    context: Any
    # 兄弟 Mixin 提供。
    query_usage: Any
    query_usage_grouped: Any
    query_usage_cost_rows: Callable[..., Awaitable[list[dict[str, Any]]]]
    query_supplements: Any
    query_user_token_total: Any
    query_user_cost_total: Any
    get_pricing: Any
    save_supplement: Any

    def get_budgets(self) -> dict[str, int]:
        """返回生效的预算阈值 dict（合并用户配置与默认值）。"""
        budgets = get_config(getattr(self, "cfg", None), "budgets", {}) or {}
        defaults: dict[str, int] = dict(get_config(None, "budgets", {}) or {})
        merged: dict[str, int] = dict(defaults)
        if isinstance(budgets, dict):
            for dim in _DIM_ORDER:
                val = budgets.get(dim)
                if val is None:
                    continue
                try:
                    merged[dim] = int(val)
                except (TypeError, ValueError):
                    continue
        return merged

    def get_budgets_cost(self) -> dict[str, float]:
        """返回生效的花费预算阈值 dict（USD float，合并用户配置与默认值）。"""
        budgets_cost = get_config(getattr(self, "cfg", None), "budgets_cost", {}) or {}
        defaults: dict[str, float] = dict(get_config(None, "budgets_cost", {}) or {})
        merged: dict[str, float] = dict(defaults)
        if isinstance(budgets_cost, dict):
            for dim in _DIM_ORDER:
                val = budgets_cost.get(dim)
                if val is None:
                    continue
                try:
                    merged[dim] = float(val)
                except (TypeError, ValueError):
                    continue
        return merged

    async def _provider_id_for_request(
        self,
        event: Any,
        umo: str,
    ) -> str | None:
        """尽力从 event / context 中获取当前请求所用 provider_id（用于 override 匹配）。

        失败兜底 ``None``（target_type=provider 的 override 不会命中，不阻断主流程）。
        """
        try:
            getter = getattr(self.context, "get_using_provider", None)
            if not callable(getter):
                return None
            prov = getter(umo)
            if prov is None:
                return None
            meta = getattr(prov, "meta", None)
            if not callable(meta):
                return None
            return str(getattr(meta(), "id", "") or "") or None
        except Exception:
            return None

    def _resolve_request_model(self, umo: str) -> str | None:
        """尽力解析当前会话实际生效的模型名（``per_model_daily`` 用）。

        ``ProviderRequest.model`` 常为 None（AstrBot 此时用 provider 默认模型），
        而 ``ProviderStat.provider_model`` 记的是 ``provider.get_model()``——
        预算查询必须用同一字符串才能对上账。优先 ``get_model()``，退化
        ``meta().model``；失败返回 ``None``（per_model 维度按 0 计，绝不拿
        会话用量冒充模型用量造成误拦截）。
        """
        try:
            getter = getattr(self.context, "get_using_provider", None)
            if not callable(getter):
                return None
            prov = getter(umo)
            if prov is None:
                return None
            get_model = getattr(prov, "get_model", None)
            if callable(get_model):
                m = str(get_model() or "").strip()
                if m:
                    return m
            meta = getattr(prov, "meta", None)
            if callable(meta):
                return str(getattr(meta(), "model", "") or "").strip() or None
            return None
        except Exception:
            return None

    async def _user_id_for_request(self, event: Any) -> str | None:
        """从 event 读取 user_id（封装 :func:`supplement._safe_sender_id`）。"""
        from .supplement import _safe_sender_id

        return _safe_sender_id(event)

    async def _override_used(
        self,
        ov: dict[str, Any],
        metric: str,
        umo: str,
        model: str | None,
        user_id: str | None,
        provider_id: str | None,
        d_start: datetime,
        pricing: dict[str, Any],
        main_cur: str = "USD",
        rates: dict[str, float] | None = None,
    ) -> float:
        """按 override target 聚合当前周期的 ``metric`` 用量（token 数 / 主货币花费）。

        cost 维度按各行计费货币算出原始金额后换算到 ``main_cur`` 累加（需传入
        ``main_cur`` 与 ``rates``；缺省时回退 USD 口径）。
        """
        tt = str(ov.get("target_type") or "")
        tv = str(ov.get("target_value") or "")
        if metric == "token":
            if tt == "umo":
                return float(total_tokens(await self.query_usage(umo=tv, start=d_start)))
            if tt == "provider":
                return float(total_tokens(await self.query_usage(provider=tv, start=d_start)))
            if tt == "user":
                if not user_id:
                    return 0.0
                return float(await self.query_user_token_total(tv, d_start))
            return 0.0
        # cost —— 换算到主货币
        from .cost import compute_cost_grouped_in_main

        _rates = rates if rates else {}
        if tt == "umo":
            return compute_cost_grouped_in_main(
                await self.query_usage_cost_rows(pricing, umo=tv, start=d_start),
                pricing,
                main_cur,
                _rates,
            )
        if tt == "provider":
            rows = await self.query_usage_cost_rows(pricing, provider=tv, start=d_start)
            return compute_cost_grouped_in_main(rows, pricing, main_cur, _rates)
        if tt == "user":
            if not user_id:
                return 0.0
            return round(
                await self.query_user_cost_total(tv, d_start, pricing, main_cur, _rates), 6
            )
        return 0.0

    async def check_budget(
        self,
        umo: str,
        model: str | None,
        event: Any | None = None,
    ) -> dict[str, Any]:
        """检查指定请求是否超出任一预算（override 优先于全局 5 维）。

        Args:
            umo: 会话标识。
            model: 当前请求所用模型名（用于 ``per_model_daily``）。
            event: 原始 ``AstrMessageEvent``（可选；用于读 user_id / provider_id，
                供 override 匹配）。不传则按 provider/user 类型的 override 退化为
                不命中（umo 仍可命中）。

        Returns:
            ``{"exceeded": bool, "dim": str|None, "metric": "token"|"cost"|None,
            "limit": float, "used": float, "on_exceeded": str,
            "fallback_provider_ids": list[str], "fallback_token_limit": int,
            "stop_message": str}``。任何异常都降级为「未超限」，绝不阻断主流程。
        """
        cfg = getattr(self, "cfg", None)
        # 主货币与汇率（用于 cost 维度换算）。
        from .config import get_currency_symbol, get_rates

        main_cur = get_currency_symbol(cfg)
        rates = get_rates(cfg)
        zero: dict[str, Any] = {
            "exceeded": False,
            "dim": None,
            "metric": None,
            "limit": 0.0,
            "used": 0.0,
            "currency": main_cur,
            "on_exceeded": default_on_exceeded(cfg),
            "fallback_provider_ids": [],
            "fallback_token_limit": 0,
            "stop_message": "",
            "rule_idx": -1,
        }
        try:
            limits_t = self.get_budgets()
            limits_c_raw = self.get_budgets_cost()
            overrides = get_budget_overrides(cfg)
            has_global_token = any(float(limits_t.get(d, 0) or 0) > 0 for d in _DIM_ORDER)
            has_global_cost = any(float(limits_c_raw.get(d, 0) or 0) > 0 for d in _DIM_ORDER)
            if not has_global_token and not has_global_cost and not overrides:
                return zero
            # 全局 cost 限额可能带每维度货币（budgets_cost_currency），统一换算到主货币。
            from .config import get_budgets_cost_currency
            from .exchange_rates import convert as _convert

            _bcc = get_budgets_cost_currency(cfg)
            limits_c: dict[str, float] = {}
            for _d in _DIM_ORDER:
                _lc_raw = float(limits_c_raw.get(_d, 0) or 0)
                _d_cur = str(_bcc.get(_d, "") or "") or main_cur
                limits_c[_d] = (
                    round(_convert(_lc_raw, _d_cur, main_cur, rates), 6)
                    if _lc_raw > 0 and _d_cur != main_cur
                    else _lc_raw
                )

            now = datetime.now(UTC)
            tz = resolve_tz(self.context)
            refresh = str(get_config(cfg, "refresh_time", "00:00"))
            d_start = day_window_start(refresh, now, tz)

            user_id = await self._user_id_for_request(event) if event is not None else None
            provider_id = (
                await self._provider_id_for_request(event, umo) if event is not None else None
            )
            # req.model 为 None 时 AstrBot 会用 provider 默认模型；解析出该模型，
            # per_model_daily 才能按真实模型用量评估（而非退化为会话用量误拦截）。
            if not model:
                model = self._resolve_request_model(umo)

            # ===== 1. 局部阈值（override）=====
            if overrides:
                for idx, ov in enumerate(overrides):
                    matched = match_override(ov, umo, user_id, provider_id)
                    if matched is None:
                        continue
                    # 命中一条规则 → 评估其 token / cost
                    lt = float(ov.get("token_limit") or 0)
                    lc = float(ov.get("cost_limit") or 0)
                    if lt <= 0 and lc <= 0:
                        # 首条匹配规则明确不限额，同样覆盖后续规则与全局默认预算。
                        return zero
                    used_t = 0.0
                    used_c = 0.0
                    pricing = self.get_pricing() if lc > 0 else {}
                    if lt > 0:
                        used_t = await self._override_used(
                            ov, "token", umo, model, user_id, provider_id, d_start, pricing
                        )
                    if lc > 0:
                        used_c = await self._override_used(
                            ov,
                            "cost",
                            umo,
                            model,
                            user_id,
                            provider_id,
                            d_start,
                            pricing,
                            main_cur,
                            rates,
                        )
                    if lt > 0 and used_t >= lt:
                        return {
                            "exceeded": True,
                            "dim": f"override:{idx}",
                            "metric": "token",
                            "limit": lt,
                            "used": used_t,
                            "on_exceeded": str(ov.get("on_exceeded") or "stop"),
                            "fallback_provider_ids": list(ov.get("fallback_provider_ids") or []),
                            "fallback_token_limit": int(ov.get("fallback_token_limit") or 0),
                            "stop_message": str(ov.get("stop_message") or ""),
                            "rule_idx": idx,
                        }
                    if lc > 0:
                        # override 的 cost_limit 可能带 cost_currency，先换算到主货币再比较
                        ov_cur = str(ov.get("cost_currency") or "") or main_cur
                        from .exchange_rates import convert as _convert

                        lc_main = (
                            _convert(lc, ov_cur, main_cur, rates) if ov_cur != main_cur else lc
                        )
                        if used_c >= lc_main:
                            return {
                                "exceeded": True,
                                "dim": f"override:{idx}",
                                "metric": "cost",
                                "limit": lc_main,
                                "used": used_c,
                                "currency": main_cur,
                                "on_exceeded": str(ov.get("on_exceeded") or "stop"),
                                "fallback_provider_ids": list(
                                    ov.get("fallback_provider_ids") or []
                                ),
                                "fallback_token_limit": int(ov.get("fallback_token_limit") or 0),
                                "stop_message": str(ov.get("stop_message") or ""),
                                "rule_idx": idx,
                            }
                    # 命中且未超限 → 不再继续扫其他 override，也不评估全局
                    return {
                        **zero,
                        "on_exceeded": default_on_exceeded(cfg),
                    }

            # ===== 2. 全局 5 维 =====
            if not has_global_token and not has_global_cost:
                return zero
            used_t_map: dict[str, float] = {d: 0.0 for d in _DIM_ORDER}
            used_c_map: dict[str, float] = {d: 0.0 for d in _DIM_ORDER}
            m_start = month_window_start(now, tz)
            # per_user_daily 是否配置了限额（决定是否需要按 user_id 跨会话聚合）。
            lt_user = int(limits_t.get("per_user_daily", 0) or 0)
            lc_user = float(limits_c.get("per_user_daily", 0) or 0)
            if has_global_token:
                session_usage = await self.query_usage(umo=umo, start=d_start)
                session_total = total_tokens(session_usage)
                # 模型未知时按 0 计（宁可不拦截，也不拿会话用量冒充模型用量）。
                model_total = 0.0
                if model:
                    model_total = total_tokens(await self.query_usage(model=model, start=d_start))
                # per_user_daily：有 user_id 且配置了限额时，从补充表按 user_id
                # 聚合该用户今日跨所有会话的 token（ProviderStat 无 user_id，唯此
                # 路径可得真实用户用量）；否则退化为会话维度（已知局限，与展示端一致）。
                user_total_t = session_total
                if user_id and lt_user > 0:
                    try:
                        user_total_t = await self.query_user_token_total(user_id, d_start)
                    except Exception:
                        user_total_t = session_total
                used_t_map = {
                    "per_session_daily": session_total,
                    "per_user_daily": user_total_t,
                    "per_model_daily": model_total,
                    "global_daily": total_tokens(await self.query_usage(start=d_start)),
                    "global_monthly": total_tokens(await self.query_usage(start=m_start)),
                }
            if has_global_cost:
                pricing = self.get_pricing()
                from .cost import compute_cost_grouped_in_main

                ses_cost = compute_cost_grouped_in_main(
                    await self.query_usage_cost_rows(pricing, umo=umo, start=d_start),
                    pricing,
                    main_cur,
                    rates,
                )
                # 模型未知时按 0 计（同 token 维度，不冒充）。
                mod_cost = 0.0
                if model:
                    mod_cost = compute_cost_grouped_in_main(
                        await self.query_usage_cost_rows(pricing, model=model, start=d_start),
                        pricing,
                        main_cur,
                        rates,
                    )
                # per_user_daily cost：同 token，有 user_id 时从补充表精确聚合
                # （含 per_request 按 distinct request_id 计数）。
                user_total_c = ses_cost
                if user_id and lc_user > 0:
                    try:
                        user_total_c = round(
                            await self.query_user_cost_total(
                                user_id, d_start, pricing, main_cur, rates
                            ),
                            6,
                        )
                    except Exception:
                        user_total_c = ses_cost
                used_c_map = {
                    "per_session_daily": ses_cost,
                    "per_user_daily": user_total_c,
                    "per_model_daily": mod_cost,
                    "global_daily": compute_cost_grouped_in_main(
                        await self.query_usage_cost_rows(pricing, start=d_start),
                        pricing,
                        main_cur,
                        rates,
                    ),
                    "global_monthly": compute_cost_grouped_in_main(
                        await self.query_usage_cost_rows(pricing, start=m_start),
                        pricing,
                        main_cur,
                        rates,
                    ),
                }
            result = check_dimensions_dual(used_t_map, used_c_map, limits_t, limits_c)
            result["on_exceeded"] = default_on_exceeded(cfg)
            result["currency"] = main_cur
            result["fallback_provider_ids"] = [p["id"] for p in get_fallback_providers(cfg)]
            result["fallback_token_limit"] = 0
            result["stop_message"] = ""
            result["rule_idx"] = -1
            return result
        except Exception as e:
            # 预算检查是资损防线：静默返回「未超限」等于防线失效，必须留痕。
            from astrbot import logger

            logger.warning("[cost_control] 预算检查异常，按未超限放行: %s", e, exc_info=True)
            return zero

    # ===== 执行动作派发 =====

    async def apply_over_limit_chain(
        self,
        event: Any,
        req: Any,
        result: dict[str, Any],
        _strategies: list[dict[str, Any]] | None = None,  # 兼容旧签名
    ) -> bool:
        """根据 ``result["on_exceeded"]`` 派发处理动作，返回是否已处理。

        - ``"stop"`` → 发文案 + stop_event
        - ``"fallback"`` → 按 ``result.fallback_provider_ids`` 逐个尝试
        - ``"warn"`` → 仅发警告（不 stop_event，请求继续）
        - 其他 / 异常 → 兜底 stop
        """
        from astrbot import logger
        from astrbot.api.event import MessageChain

        try:
            action = str(result.get("on_exceeded") or "stop").lower()
            if action == "fallback":
                pids = [
                    str(p) for p in (result.get("fallback_provider_ids") or []) if str(p).strip()
                ]
                if pids:
                    handled = await self._try_fallback(
                        event,
                        req,
                        pids,
                        int(result.get("fallback_token_limit") or 0),
                    )
                    if handled:
                        return True
                # fallback 未配 provider 列表，或全部备用 provider 调用失败 →
                # 降级 stop。绝不让已超限的原 Provider 继续执行（违背成本拦截意图）。
                if not pids:
                    logger.warning("[cost_control] fallback 未配置 provider，降级 stop")
                else:
                    logger.warning("[cost_control] fallback 全部 provider 失败，降级 stop")
                await self._do_stop(event, result, str(result.get("stop_message") or ""))
                return True
            if action == "warn":
                msg = self._format_message(result)
                try:
                    await event.send(MessageChain().message(f"⚠ {msg}（仅警告，继续执行）"))
                except Exception as e:
                    logger.warning("[cost_control] warn 发送失败: %s", e)
                return False  # 不 stop_event
            # stop
            msg = str(result.get("stop_message") or "").strip() or self._format_message(result)
            await self._do_stop(event, result, msg)
            return True
        except Exception as e:
            logger.warning("[cost_control] 超限派发异常，兜底 stop: %s", e)
            try:
                await self._do_stop(event, result, "")
            except Exception:
                pass
            return True

    def _format_message(self, result: dict[str, Any]) -> str:
        dim = result.get("dim") or ""
        used = result.get("used")
        limit = result.get("limit")
        if result.get("metric") == "cost":
            from .exchange_rates import currency_to_symbol, get_main_currency

            cur_raw = str(result.get("currency") or "")
            cur = cur_raw or get_main_currency(getattr(self, "cfg", None))
            sym = currency_to_symbol(cur)
            used_f = float(used or 0)
            limit_f = float(limit or 0)
            return f"⏸ 已超出花费预算（{dim}）：{sym}{used_f:.4f} / {sym}{limit_f:.2f}"
        # token 维度的 used/limit 来自 float() 包装，转 int 避免显示 "150.0"。
        return f"⏸ 已超出预算（{dim}）：用 {int(used or 0)} / 限 {int(limit or 0)} token"

    async def _try_fallback(
        self,
        event: Any,
        req: Any,
        pids: list[str],
        token_limit: int,
    ) -> bool:
        """遍历 ``pids`` 逐个调用，首个成功即返回 True；全失败返回 False。"""
        from astrbot import logger

        for pid in pids:
            prov = None
            try:
                getter = getattr(self.context, "get_provider_by_id", None)
                prov = getter(pid) if getter else None
            except Exception:
                prov = None
            if prov is None:
                logger.warning("[cost_control] fallback provider 未找到: %s", pid)
                continue
            try:
                resp = await self._call_fallback(prov, req, token_limit)
            except Exception as e:
                logger.warning("[cost_control] fallback provider %s 调用失败: %s", pid, e)
                continue
            # 空文本响应（例如工具调用）也可能产生费用，必须在决定是否尝试
            # 下一备用 Provider 前记录，避免从统计中漏掉已完成的调用。
            try:
                await self._record_fallback(event, prov, pid, resp)
            except Exception as e:
                logger.warning("[cost_control] fallback 记录失败: %s", e)
            if getattr(resp, "role", None) == "err":
                logger.warning("[cost_control] fallback provider %s 返回错误响应", pid)
                continue
            text = ""
            try:
                text = (getattr(resp, "completion_text", None) or "").strip()
            except Exception:
                text = ""
            if not text:
                continue
            try:
                event.stop_event()
            except Exception:
                pass
            try:
                from astrbot.api.event import MessageChain

                await event.send(MessageChain().message(text))
            except Exception as e:
                logger.warning("[cost_control] fallback 响应发送失败: %s", e)
            return True
        return False

    async def _call_fallback(self, prov: Any, req: Any, token_limit: int) -> Any:
        """用备用 Provider 执行本轮请求。"""
        prompt = getattr(req, "prompt", "") or ""
        system_prompt = getattr(req, "system_prompt", "") or ""
        contexts = truncate_contexts(getattr(req, "contexts", None), token_limit)
        kwargs = {"prompt": prompt, "system_prompt": system_prompt, "contexts": contexts}
        for field in ("image_urls", "audio_urls", "extra_user_content_parts"):
            value = getattr(req, field, None)
            if value:
                kwargs[field] = value
        # 兼容旧 Provider 签名必须在调用前判断；Provider 内部 TypeError 可能发生在
        # 已发出付费请求后，捕获后重试会造成重复计费。
        try:
            parameters = inspect.signature(prov.text_chat).parameters
        except (TypeError, ValueError):
            parameters = None
        if parameters is not None and not any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()
        ):
            kwargs = {key: value for key, value in kwargs.items() if key in parameters}
        return await prov.text_chat(**kwargs)

    async def _record_fallback(
        self,
        event: Any,
        prov: Any,
        pid: str,
        resp: Any,
    ) -> None:
        """把 fallback 调用的 usage 落补充表。"""
        from astrbot import logger

        from .cost import TieredExprEvaluationError, compute_cost_with_currency
        from .supplement import (
            _extract_billing_context,
            _extract_cache,
            _normalize_usage,
            _read_request_id,
            _safe_sender_id,
        )

        usage = getattr(resp, "usage", None)
        raw = getattr(resp, "raw_completion", None)
        cache_creation, cache_read, raw_usage, cache_creation_1h = _extract_cache(raw)
        token_input_other, token_input_cached, token_output = _normalize_usage(usage, cache_read)
        billing_context = _extract_billing_context(raw, cache_creation_1h)
        params = billing_context.get("params") if isinstance(billing_context, dict) else None
        params = params if isinstance(params, dict) else {}
        cache_creation_1h = int(cache_creation_1h or 0)
        if cache_creation_1h <= 0 and params.get("cache_ttl_1h"):
            cache_creation_1h = int(cache_creation or 0)

        provider_id = str(pid)
        provider_model = ""
        try:
            meta = prov.meta()
            provider_id = str(getattr(meta, "id", pid) or pid)
            provider_model = str(getattr(meta, "model", "") or "")
        except Exception:
            pass
        try:
            provider_model = str(prov.get_model() or provider_model)
        except Exception:
            pass

        umo = str(
            getattr(event, "unified_msg_origin", None) or getattr(event, "session_id", None) or ""
        )

        # 固化原始货币成本金额与符号。
        created = datetime.now(UTC)
        # 直接 text_chat 不经过 AstrBot agent pipeline，不会自动写 ProviderStat。
        # 补一条原生统计后，后续全局/会话/模型预算与报表才能看到降级费用。
        try:
            db = self.context.get_db()
            native = await db.insert_provider_stat(
                umo=umo,
                provider_id=provider_id,
                provider_model=provider_model or None,
                conversation_id=getattr(event, "conversation_id", None),
                status="error" if getattr(resp, "role", None) == "err" else "completed",
                stats={
                    "token_usage": {
                        "input_other": token_input_other,
                        "input_cached": token_input_cached,
                        "output": token_output,
                    }
                },
                agent_type="cost_control_fallback",
            )
            created = getattr(native, "created_at", None) or created
        except Exception as e:
            logger.warning("[cost_control] fallback 原生统计写入失败: %s", e)
        usage_dict = {
            "token_input_other": token_input_other,
            "token_input_cached": token_input_cached,
            "token_output": token_output,
            "cache_creation": cache_creation,
            "cache_creation_1h": cache_creation_1h,
            "billing_context": billing_context,
            "created_at": created,
        }
        try:
            raw_cost, cur = compute_cost_with_currency(
                usage_dict, provider_id or None, provider_model or None, self.get_pricing()
            )
        except TieredExprEvaluationError as e:
            # 动态表达式失败不得被 fallback 路径固化为假零成本；保留 NULL，
            # 让记录页/后续回填可以明确展示并重算。
            raw_cost, cur = None, "USD"
            logger.debug(
                "[cost_control] fallback tiered_expr 计价失败 class=%s provider=%s model=%s",
                str(e),
                provider_id or "-",
                provider_model or "-",
            )
        except Exception as e:
            raw_cost, cur = None, "USD"
            logger.warning("[cost_control] fallback 成本计算失败: %s", e)

        record = {
            "umo": umo,
            "provider_id": provider_id,
            "provider_model": provider_model,
            "conversation_id": getattr(event, "conversation_id", None),
            "token_input_other": token_input_other,
            "token_input_cached": token_input_cached,
            "token_output": token_output,
            "cache_creation": cache_creation,
            "cache_read": cache_read,
            "raw_usage": raw_usage,
            "response_id": getattr(resp, "id", None),
            "request_id": _read_request_id(event),
            "user_id": _safe_sender_id(event),
            "cost_amount": round(raw_cost, 6) if raw_cost is not None else None,
            "currency_symbol": cur,
            "billing_context": billing_context or None,
            "matched_tier": usage_dict.pop("_matched_tier", None),
            "pricing_period_id": usage_dict.pop("_pricing_period_id", None),
            "pricing_period_name": usage_dict.pop("_pricing_period_name", None),
            "created_at": created,
        }
        await self.save_supplement(record)

    async def _do_stop(
        self,
        event: Any,
        result: dict[str, Any],
        message: str,
    ) -> None:
        """硬拦截：发送文案 + stop_event。"""
        from astrbot import logger
        from astrbot.api.event import MessageChain

        msg = (message or "").strip() or self._format_message(result)
        try:
            event.stop_event()
        except Exception:
            pass
        try:
            await event.send(MessageChain().message(msg))
        except Exception as e:
            logger.warning("[cost_control] 超限提示发送失败: %s", e)


__all__ = [
    "resolve_tz",
    "day_window_start",
    "month_window_start",
    "check_dimensions",
    "check_dimensions_dual",
    "total_tokens",
    "truncate_contexts",
    "match_override",
    "default_on_exceeded",
    "get_budget_overrides",
    "get_fallback_providers",
    "BudgetMixin",
]
