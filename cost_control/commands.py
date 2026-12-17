"""命令 Mixin。

注册本插件提供的交互命令：

- ``/cost`` —— 本会话今日 token 用量 + 按模型成本。
- ``/budget`` —— 预算配置与当前超限状态。
- ``/optimize`` —— system prompt 静态分析；带 ``rewrite`` 参数触发 LLM 改写。
- ``/cache`` —— 本会话最近缓存命中率与四类破坏诊断事件。
- ``/report [daily|weekly|monthly]`` —— 用量 / 成本 / 缓存 / 归因综合报表。
- ``/attribution`` —— 最近一次请求的上下文注入归因。

命令 handler 为 ``async`` generator，通过 ``yield event.plain_result(...)``
返回文本（走 ``call_handler`` 洋葱模型，已核对 ``astrbot/core/star/`` 内置插件写法）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from astrbot.api.event import AstrMessageEvent, filter

from .attributor import ESTIMATION_NOTE
from .budget import _DIM_ORDER, day_window_start, get_budget_overrides, resolve_tz
from .cache_diag import CACHE_DISTORTED_NOTE, is_cache_metering_distorted
from .config import get_budgets_cost_currency, get_config
from .cost import compute_row_cost_in_main
from .exchange_rates import convert, currency_to_symbol, get_main_currency, get_rates

# 插件主模块路径（``main.py``）。AstrBot 的 ``star_map`` 以 ``Main.__module__``
# 为键，而 ``update_command_permission`` 等管理接口通过 ``handler.__module__``
# 反查 ``star_map``。Mixin 模式下命令定义在子模块，``__module__`` 默认指向本子
# 模块，导致：① 修改指令权限报 400「未找到指令所属插件」；② 命令不会被绑定到
# 插件实例（``functools.partial(handler, star_cls)`` 仅对模块路径匹配的 handler
# 生效），调用时也会失败。在 ``@filter.command`` 之前改写 ``__module__`` 即修复。
_MAIN_MODULE = __package__.rsplit(".", 1)[0] + ".main"


def _command(name: str, *args, **kwargs):
    """``@filter.command`` 的包装：先把 handler 的 ``__module__`` 改写为插件
    主模块，再委托给 ``@filter.command`` 注册。"""

    def decorator(fn):
        fn.__module__ = _MAIN_MODULE
        return filter.command(name, *args, **kwargs)(fn)

    return decorator


class CommandsMixin:
    """注册 ``/cost`` ``/budget`` ``/optimize`` ``/cache`` ``/report``
    ``/attribution`` 命令的 Mixin。"""

    # 由 ``Main`` 宿主提供（Mixin 不定义 ``__init__``）。
    context: Any
    # 兄弟 Mixin 提供。
    query_usage: Any
    query_usage_grouped: Any
    query_usage_cost_rows: Any
    query_plugin_leaderboard: Any
    query_supplements: Any
    get_budgets: Any
    get_budgets_cost: Any
    get_fallback_providers: Any
    default_on_exceeded: Any
    check_budget: Any
    consume_last_injection: Any
    last_system_prompt: Any
    check_hit_rate: Any
    recent_events: Any
    build_report: Any
    get_pricing: Any

    def _umo(self, event: AstrMessageEvent) -> str:
        return str(getattr(event, "unified_msg_origin", None) or "")

    def _day_start(self) -> datetime:
        refresh = str(get_config(getattr(self, "cfg", None), "refresh_time", "00:00"))
        return day_window_start(refresh, datetime.now(UTC), resolve_tz(self.context))

    @staticmethod
    def _format_plugin_row(item: dict[str, Any], sym: str) -> str:
        """格式化单条按插件成本与缓存命中率排行行。"""
        pid = str(item.get("plugin_id") or "<core>")
        count = int(item.get("count", 0) or 0)
        err_cnt = int(item.get("error_count", 0) or 0)
        in_other = int(item.get("token_input_other", 0) or 0)
        in_cached = int(item.get("token_input_cached", 0) or 0)
        out_tok = int(item.get("token_output", 0) or 0)
        hit = float(item.get("cache_hit_rate", 0.0) or 0.0)
        samples = item.get("cache_samples")
        distorted = int(item.get("cache_unreported_distorted", 0) or 0)
        cost_val = float(item.get("cost", 0.0) or 0.0)
        err_note = f"（异常{err_cnt}）" if err_cnt > 0 else ""
        if distorted > 0 and samples is not None and int(samples) == 0:
            hit_str = f"命中 未知（{distorted}条流式未上报已豁免）"
        elif distorted > 0:
            hit_str = f"命中 {hit:.1f}%（另{distorted}条流式未上报已豁免）"
        else:
            hit_str = f"命中 {hit:.1f}%"
        return (
            f"  · {pid}：{count}次{err_note} / {hit_str} / "
            f"输{in_other} 缓{in_cached} 出{out_tok} / {sym}{cost_val:.4f}"
        )

    @_command("cost")
    async def cmd_cost(self, event: AstrMessageEvent, scope: str = ""):
        """``/cost [plugins]``：查询当前会话今日用量与成本，或全局按插件成本与缓存命中排行。"""
        try:
            umo = self._umo(event)
            d_start = self._day_start()
            pricing = self.get_pricing()
            main_cur = get_main_currency(getattr(self, "cfg", None))
            rates = get_rates(getattr(self, "cfg", None))
            sym = currency_to_symbol(main_cur)

            mode = str(scope or "").strip().lower()
            if mode in ("plugins", "plugin", "插件", "leaderboard", "all"):
                plugin_query = getattr(self, "query_plugin_leaderboard", None)
                if not callable(plugin_query):
                    yield event.plain_result("当前运行环境暂不支持按插件维度查询。")
                    return
                items = await plugin_query(
                    pricing,
                    start=d_start,
                    main_cur=main_cur,
                    rates=rates,
                    limit=15,
                )
                if not items:
                    yield event.plain_result("🏆 今日按插件成本排行（全局）\n暂无用量数据")
                    return
                total_calls = sum(int(i.get("count", 0) or 0) for i in items)
                total_cost = sum(float(i.get("cost", 0.0) or 0.0) for i in items)
                lines = [
                    "🏆 今日按插件成本与缓存命中排行（全局）",
                    f"合计 {total_calls} 次调用，成本 ≈ {sym}{total_cost:.4f}",
                ]
                for item in items:
                    lines.append(self._format_plugin_row(item, sym))
                yield event.plain_result("\n".join(lines))
                return

            usage = await self.query_usage(umo=umo, start=d_start)
            rows = await self.query_usage_cost_rows(pricing, umo=umo, start=d_start)
            by_model: dict[str, dict[str, Any]] = {}
            cost = 0.0
            errors = 0
            for row in rows:
                if not isinstance(row, dict):
                    errors += 1
                    continue
                name = str(row.get("provider_model") or row.get("key") or "?")
                item = by_model.setdefault(name, {"count": 0, "cost": 0.0, "errors": 0})
                try:
                    item["count"] += int(row.get("count", 0) or 0)
                    row_cost = compute_row_cost_in_main(row, pricing, main_cur, rates)
                except Exception:
                    item["errors"] += 1
                    errors += 1
                    continue
                item["cost"] += row_cost
                cost += row_cost
            cost = round(cost, 6)
            lines = [
                "💰 今日用量（本会话）",
                f"调用 {usage.get('count', 0)} 次，成本 ≈ {sym}{cost:.4f}",
                f"输入(非缓存) {usage.get('token_input_other', 0)} / "
                f"缓存命中 {usage.get('token_input_cached', 0)} / "
                f"输出 {usage.get('token_output', 0)}",
            ]
            if errors:
                lines.append(f"⚠️ {errors} 个计费分组计算失败，金额仅含可计算部分")
            top_models = sorted(by_model.items(), key=lambda pair: pair[1]["cost"], reverse=True)
            for name, item in top_models[:5]:
                suffix = "（部分费用未知）" if item["errors"] else ""
                lines.append(f"  · {name}：{item['count']}次 / {sym}{item['cost']:.4f}{suffix}")
            plugin_query = getattr(self, "query_plugin_leaderboard", None)
            if callable(plugin_query):
                try:
                    plugin_items = await plugin_query(
                        pricing,
                        start=d_start,
                        main_cur=main_cur,
                        rates=rates,
                        limit=5,
                    )
                except Exception:
                    plugin_items = []
                if plugin_items:
                    lines.append("按插件成本与缓存命中（今日全局 Top 5，/cost plugins 查看全部）：")
                    for p_item in plugin_items:
                        lines.append(self._format_plugin_row(p_item, sym))
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            yield event.plain_result(f"查询失败：{e}")

    @_command("budget")
    async def cmd_budget(self, event: AstrMessageEvent):
        """``/budget``：查询预算配置与当前超限状态。"""
        try:
            umo = self._umo(event)
            cfg = getattr(self, "cfg", None)
            main_cur = get_main_currency(cfg)
            sym = currency_to_symbol(main_cur)
            rates = get_rates(cfg)
            limit_currencies = get_budgets_cost_currency(cfg)
            budgets = self.get_budgets()
            budgets_cost = self.get_budgets_cost()
            overrides = get_budget_overrides(getattr(self, "cfg", None))
            result = await self.check_budget(umo, None, event=event)
            lines = ["📋 预算配置"]
            any_cfg = False
            for dim in _DIM_ORDER:
                t = int(budgets.get(dim, 0) or 0)
                c = float(budgets_cost.get(dim, 0) or 0)
                c = convert(c, limit_currencies.get(dim) or main_cur, main_cur, rates)
                if t > 0 or c > 0:
                    parts = []
                    if t > 0:
                        parts.append(f"token {t}")
                    if c > 0:
                        parts.append(f"花费 {sym}{c:.2f}")
                    lines.append(f"  {dim}: " + " / ".join(parts))
                    any_cfg = True
            if not any_cfg:
                lines.append("  （未配置全局预算）")
            if overrides:
                lines.append(f"🎯 局部阈值：{len(overrides)} 条")
                for ov in overrides:
                    parts = []
                    if ov.get("token_limit", 0) > 0:
                        parts.append(f"token {ov['token_limit']}")
                    if ov.get("cost_limit", 0) > 0:
                        cost_limit = convert(
                            ov["cost_limit"], ov.get("cost_currency") or main_cur, main_cur, rates
                        )
                        parts.append(f"花费 {sym}{cost_limit:.2f}")
                    lines.append(
                        f"  · {ov.get('target_type')}:{ov.get('target_value')} "
                        f"({'/'.join(parts) or '不限'}) "
                        f"→ {ov.get('on_exceeded', 'stop')}"
                    )
            if result.get("exceeded"):
                dim = result.get("dim")
                used = result.get("used")
                limit = result.get("limit")
                if result.get("metric") == "cost":
                    used_s = f"{sym}{float(used or 0):.4f}"
                    limit_s = f"{sym}{float(limit or 0):.2f}"
                    lines.append(f"⚠️ 已超出花费预算（{dim}）：{used_s} / {limit_s}")
                else:
                    lines.append(f"⚠️ 已超限（{dim}）：用 {used} / 限 {limit} token")
                lines.append(f"   处理动作：{result.get('on_exceeded', 'stop')}")
            else:
                lines.append("✅ 当前未超限")
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            yield event.plain_result(f"查询失败：{e}")

    @_command("cache")
    async def cmd_cache(self, event: AstrMessageEvent):
        """``/cache``：查看本会话最近缓存命中率与破坏诊断事件。"""
        try:
            umo = self._umo(event)
            sups = await self.query_supplements(umo=umo, limit=10)
            lines = ["🗄 缓存诊断（本会话最近）"]
            rates: list[float] = []
            distorted = 0
            for s in sups or []:
                if is_cache_metering_distorted(s):
                    distorted += 1
                    continue
                rate, _ = self.check_hit_rate(s)
                if rate >= 0:
                    rates.append(rate)
            if rates:
                avg = sum(rates) / len(rates)
                lines.append(f"平均命中率 ≈ {avg:.0f}%（{len(rates)} 条样本）")
                if distorted > 0:
                    lines.append(f"ℹ️ 另已豁免 {distorted} 条{CACHE_DISTORTED_NOTE}")
            elif distorted > 0:
                lines.append(
                    f"暂无真实缓存命中样本（最近 {distorted} 条均为{CACHE_DISTORTED_NOTE}）"
                )
            elif sups:
                lines.append("暂无可用命中率样本（缓存数据缺失）")
            else:
                lines.append("暂无缓存数据（需先有 LLM 请求）")
            events = await self.recent_events(umo)
            if events:
                lines.append(f"最近破坏事件（共 {len(events)} 条，显示最新 5）：")
                # recent_events 最新优先，取前 5 条才是最新 5 条。
                for ev in events[:5]:
                    lines.append(f"  · [{ev.get('type')}] {ev.get('detail')}")
            else:
                lines.append("未检测到缓存破坏事件")
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            yield event.plain_result(f"查询失败：{e}")

    @_command("report")
    async def cmd_report(self, event: AstrMessageEvent, window: str = "daily"):
        """``/report``：生成用量 / 成本 / 缓存 / 归因综合报表。

        可选参数 ``daily``（默认）/ ``weekly`` / ``monthly`` 指定时间窗。
        """
        try:
            # AstrBot 的 CommandFilter 只在内部局部变量里剥离命令名，不改写
            # event.message_str（其仍含 "/report" 前缀），因此不能从 message_str
            # 整串取参；命令参数经 handler 签名注入 kwargs（star_request.py
            # ``call_handler(event, handler, **params)``）。此处仅做白名单校验。
            arg = str(window or "").strip().lower()
            window = arg if arg in ("daily", "weekly", "monthly") else "daily"
            sym = currency_to_symbol(get_main_currency(getattr(self, "cfg", None)))
            report = await self.build_report(window=window)
            usage = report.get("usage", {}) or {}
            cache_samples = int(report.get("cache_samples", 0) or 0)
            cache_distorted = int(report.get("cache_unreported_distorted", 0) or 0)
            if cache_samples == 0 and cache_distorted > 0:
                cache_line = (
                    f"平均缓存命中率：暂无真实样本（{cache_distorted} 条{CACHE_DISTORTED_NOTE}）"
                )
            else:
                cache_line = (
                    f"平均缓存命中率 ≈ {report.get('cache_hit_rate', 0)}%（{cache_samples} 样本）"
                )
            lines = [
                f"📊 成本报表（{window}）",
                f"调用 {usage.get('count', 0)} 次，成本 ≈ {sym}{report.get('cost', 0):.4f}",
                f"输入(非缓存) {usage.get('token_input_other', 0)} / "
                f"缓存命中 {usage.get('token_input_cached', 0)} / "
                f"输出 {usage.get('token_output', 0)}",
                cache_line,
            ]
            if cache_samples > 0 and cache_distorted > 0:
                lines.append(f"  · 另有 {cache_distorted} 条{CACHE_DISTORTED_NOTE}")
            lines.append(
                f"平均上下文注入 ≈ {report.get('avg_injection', 0)} token"
                f"（{report.get('injection_samples', 0)} 样本）"
            )
            by_model = report.get("cost_by_model", []) or []
            if by_model:
                lines.append("按模型成本（Top 5）：")
                for m in by_model[:5]:
                    lines.append(
                        f"  · {m.get('model') or '?'}：{m.get('count', 0)}次 / "
                        f"{sym}{m.get('cost', 0):.4f}"
                    )
            by_plugin = report.get("cost_by_plugin", []) or []
            if by_plugin:
                lines.append("按插件成本与缓存命中（Top 5）：")
                for p in by_plugin[:5]:
                    lines.append(self._format_plugin_row(p, sym))
            top = report.get("top_sessions", []) or []
            if top:
                lines.append("Top 会话（按 token）：")
                for s in top[:3]:
                    lines.append(f"  · {s.get('umo', '?')}：{s.get('tokens', 0)} token")
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            yield event.plain_result(f"查询失败：{e}")

    @_command("attribution")
    async def cmd_attribution(self, event: AstrMessageEvent):
        """``/attribution``：查看最近一次请求的上下文注入归因。"""
        try:
            umo = self._umo(event)
            inj = self.consume_last_injection(umo)
            if not inj:
                yield event.plain_result("暂无归因数据（需先发起一次对话，且归因功能开启）。")
                return
            final = inj.get("final", {}) or {}
            injected = inj.get("injected", {}) or {}
            lines = [
                "🔎 最近一次请求的上下文归因（token 估算）",
                f"system {final.get('system', 0)} / tools {final.get('tools', 0)} / "
                f"history {final.get('history', 0)} / user {final.get('user', 0)} / "
                f"extra {final.get('extra', 0)}",
                f"  → 总计 {final.get('total', 0)}",
                f"本轮插件累计注入 {inj.get('injected_total', 0)}"
                f"（system +{injected.get('system', 0)} / "
                f"tools +{injected.get('tools', 0)} / "
                f"history +{injected.get('history', 0)} / "
                f"extra +{injected.get('extra', 0)}）",
                "",
                ESTIMATION_NOTE,
            ]
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            yield event.plain_result(f"查询失败：{e}")
