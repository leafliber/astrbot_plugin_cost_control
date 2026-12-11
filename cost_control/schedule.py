"""调度 Mixin。

复用 AstrBot 内置 ``CronJob``（``self.context.cron_manager``）注册定时任务：
每日成本报告推送、历史补充记录清理。

注册策略（已核对 ``astrbot/core/cron/manager.py``）：``add_basic_job`` 的 python
回调存在内存字典 ``_basic_handlers``，重启后丢失会被跳过。故本 Mixin 在
``initialize`` 阶段每次重新注册，并先按 job ``name`` 清理旧记录，保证幂等，
配合 ``persistent=False``（不持久化 handler 引用，由插件生命周期自管理）。

cron 触发时按 ``handler()`` 无参调用（``payload`` 为空）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from astrbot import logger

from .budget import day_window_start, month_window_start, resolve_tz
from .config import get_config, get_price_sync_config, get_pricing, get_rates
from .cost import compute_row_cost_in_main
from .exchange_rates import currency_to_symbol, get_main_currency

REPORT_JOB_NAME = "cost_control_daily_report"
CLEANUP_JOB_NAME = "cost_control_cleanup"
PRICE_SYNC_JOB_NAME = "cost_control_price_sync"
_CLEANUP_CRON = "0 4 * * *"


def hhmm_to_cron(hhmm: str) -> str:
    """把 ``"HH:MM"`` 转成 5 字段 cron ``"M H * * *"``（纯函数）。

    解析失败回退 ``"0 9 * * *"``（每天 09:00）。
    """
    try:
        parts = str(hhmm).strip().split(":")
        hh = int(parts[0])
        mm = int(parts[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"越界时刻 {hh:02d}:{mm:02d}")
        return f"{mm} {hh} * * *"
    except (ValueError, IndexError):
        # 取模会把 25:00 静默折叠成 01:00，掩盖配置错误；直接回退并留痕。
        logger.warning("[cost_control] 日报时刻 %r 非法（需 HH:MM 24小时制），回退 09:00", hhmm)
        return "0 9 * * *"


class ScheduleMixin:
    """注册 CronJob 日报与清理任务的 Mixin。"""

    # 由 ``Main`` 宿主提供（Mixin 不定义 ``__init__``）。
    context: Any
    # 兄弟 Mixin 提供。
    query_usage: Any
    query_usage_grouped: Any
    cleanup_old_supplements: Any
    push_to_session: Any
    get_pricing: Any

    async def _add_cron_job(self, manager: Any, **kwargs: Any) -> None:
        """保存本实例创建的 job ID，卸载时只删除自己持有的任务。"""
        if getattr(self, "_cron_closed", False):
            return
        job = await manager.add_basic_job(**kwargs)
        job_id = getattr(job, "job_id", None)
        if job_id:
            owned = getattr(self, "_cron_job_ids", None)
            if owned is None:
                owned = self._cron_job_ids = set()
            owned.add(str(job_id))
            if getattr(self, "_cron_closed", False):
                await self.unregister_cron()

    async def unregister_cron(self) -> None:
        """卸载时撤销本实例的调度及宿主持有的回调引用，可重复调用。"""
        self._cron_closed = True
        owned = getattr(self, "_cron_job_ids", None)
        if not owned:
            return
        for job_id in tuple(owned):
            try:
                await self.context.cron_manager.delete_job(job_id)
                owned.discard(job_id)
            except Exception as e:
                logger.warning("[cost_control] 卸载 CronJob 失败 id=%s: %s", job_id, e)

    def _report_cron(self) -> str:
        """从 ``alerts.daily_report_time`` 解析出日报 cron 表达式。"""
        alerts = get_config(getattr(self, "cfg", None), "alerts", {}) or {}
        if isinstance(alerts, dict):
            return hhmm_to_cron(str(alerts.get("daily_report_time", "09:00")))
        return hhmm_to_cron("09:00")

    async def register_cron(self) -> None:
        """幂等注册日报与清理 CronJob。

        先按 name 清理同名旧 job（热重载 / 重启残留），再 ``persistent=False``
        重新注册。任何异常仅记日志，不阻断插件加载。
        """
        try:
            cm = self.context.cron_manager
            existing = await cm.list_jobs(job_type="basic")
            for j in existing or []:
                if j.name in (REPORT_JOB_NAME, CLEANUP_JOB_NAME, PRICE_SYNC_JOB_NAME):
                    try:
                        await cm.delete_job(j.job_id)
                    except Exception as e:
                        logger.warning("[cost_control] 删除旧 CronJob 失败: %s", e)

            tz_key = resolve_tz(self.context).key
            sched = get_config(getattr(self, "cfg", None), "schedule", {}) or {}
            enable_report = bool(
                sched.get("enable_daily_report", False) if isinstance(sched, dict) else False
            )
            # 仅当显式启用时才注册日报 CronJob（默认关闭，避免主动推送打扰）。
            # 历史清理 job 不发消息，始终注册。
            if enable_report:
                await self._add_cron_job(
                    cm,
                    name=REPORT_JOB_NAME,
                    cron_expression=self._report_cron(),
                    handler=self.daily_report,
                    description="cost_control 每日成本日报",
                    timezone=tz_key,
                    enabled=True,
                    persistent=False,
                )
            await self._add_cron_job(
                cm,
                name=CLEANUP_JOB_NAME,
                cron_expression=_CLEANUP_CRON,
                handler=self.cleanup_old,
                description="cost_control 历史数据清理",
                timezone=tz_key,
                enabled=True,
                persistent=False,
            )
            price_sync = get_price_sync_config(getattr(self, "cfg", None))
            enable_price_sync = bool(price_sync.get("auto_enabled", False))
            if enable_price_sync:
                try:
                    await self._add_cron_job(
                        cm,
                        name=PRICE_SYNC_JOB_NAME,
                        cron_expression=str(price_sync.get("cron") or "0 4 * * *"),
                        handler=self.sync_prices,
                        description="cost_control 价格目录同步",
                        timezone=tz_key,
                        enabled=True,
                        persistent=False,
                    )
                except Exception as e:
                    logger.warning("[cost_control] 价格同步 CronJob 注册失败: %s", e)
            logger.info(
                "[cost_control] CronJob 注册完成 (daily_report=%s, price_sync=%s)",
                enable_report,
                enable_price_sync,
            )
        except Exception as e:
            logger.warning("[cost_control] CronJob 注册失败: %s", e)

    async def daily_report(self) -> None:
        """CronJob 回调：构建日报并推送给 ``alerts.daily_report_to`` 的每个会话。"""
        if getattr(self, "_cron_closed", False) or not get_config(
            getattr(self, "cfg", None), "enabled", True
        ):
            return
        try:
            now = datetime.now(UTC)
            tz = resolve_tz(self.context)
            refresh = str(get_config(getattr(self, "cfg", None), "refresh_time", "00:00"))
            d_start = day_window_start(refresh, now, tz)
            m_start = month_window_start(now, tz)

            day_usage = await self.query_usage(start=d_start)
            month_usage = await self.query_usage(start=m_start)

            day_cost = await self._grouped_cost(start=d_start)
            month_cost = await self._grouped_cost(start=m_start)

            sym = currency_to_symbol(get_main_currency(getattr(self, "cfg", None)))
            text = (
                "📊 成本日报\n"
                f"今日：{day_usage.get('count', 0)} 次调用，成本 ≈ {sym}{day_cost:.4f}\n"
                f"  输入(非缓存) {day_usage.get('token_input_other', 0)} / "
                f"缓存命中 {day_usage.get('token_input_cached', 0)} / "
                f"输出 {day_usage.get('token_output', 0)}\n"
                f"本月：{month_usage.get('count', 0)} 次调用，成本 ≈ {sym}{month_cost:.4f}"
            )

            alerts = get_config(getattr(self, "cfg", None), "alerts", {}) or {}
            targets = alerts.get("daily_report_to", []) if isinstance(alerts, dict) else []
            for umo in targets or []:
                await self.push_to_session(str(umo), text)
        except Exception as e:
            logger.warning("[cost_control] 日报生成失败: %s", e)

    async def sync_prices(self) -> None:
        """CronJob 回调：同步启用的价格源；失败仅记录日志，保留旧目录。"""
        if getattr(self, "_cron_closed", False) or not get_config(
            getattr(self, "cfg", None), "enabled", True
        ):
            return
        try:
            from .price_sources import merged_provider_config, sync_all

            def provider_cfg(provider_id: str) -> dict[str, Any] | None:
                # 与 web 同步同口径：>=4.25.5 从 provider_sources 合并 api_base/key
                try:
                    return merged_provider_config(self.context.get_config(), provider_id)
                except Exception:
                    pass
                return None

            data_dir = str(getattr(self, "_data_dir", None) or self.get_data_dir())
            report = await sync_all(
                getattr(self, "cfg", None) or {},
                data_dir,
                provider_cfg=provider_cfg,
            )
            invalidate = getattr(self, "invalidate_pricing_cache", None)
            if callable(invalidate):
                invalidate("scheduled_price_sync")
            logger.info(
                "[cost_control] 定时价格同步完成: %d 成功, %d 失败",
                sum(1 for result in report.get("results", []) if result.get("status") == "ok"),
                sum(1 for result in report.get("results", []) if result.get("status") == "error"),
            )
        except Exception as e:
            logger.warning("[cost_control] 定时价格同步失败: %s", e)

    async def cleanup_old(self) -> None:
        """CronJob 回调：清理过期补充记录，并执行有界缓存事件压缩维护。"""
        if getattr(self, "_cron_closed", False):
            return
        try:
            sched = get_config(getattr(self, "cfg", None), "schedule", {}) or {}
            days = int(sched.get("retain_days", 0) or 0) if isinstance(sched, dict) else 0
            if days > 0:
                before = datetime.now(UTC) - timedelta(days=days)
                n = await self.cleanup_old_supplements(before)
                if n:
                    logger.info("[cost_control] 清理 %d 条过期补充记录", n)
            compactor = getattr(self, "compact_legacy_cache_events", None)
            if callable(compactor):
                cache_days = (
                    int(sched.get("cache_events_retain_days", 0) or 0)
                    if isinstance(sched, dict)
                    else 0
                )
                effective_days = cache_days if cache_days > 0 else (days if days > 0 else None)
                stats = await compactor(
                    max_age_days=effective_days,
                    max_blob_chars=2048,
                    batch_size=200,
                    max_rows=2000,
                    run_analyze=True,
                    run_vacuum=False,
                )
                if stats.get("compacted") or stats.get("deleted"):
                    logger.info(
                        "[cost_control] 缓存事件维护完成: deleted=%d compacted=%d saved=%dB",
                        int(stats.get("deleted", 0)),
                        int(stats.get("compacted", 0)),
                        int(stats.get("bytes_saved", 0)),
                    )
        except Exception as e:
            logger.warning("[cost_control] 历史清理失败: %s", e)

    async def _grouped_cost(self, *, start: datetime) -> float:
        """按 (provider,model) 分组聚合用量并逐行求和成本，换算到主货币。

        单行计算失败（如 tiered_expr 运行时除零）按 0 跳过（debug 日志可查）：
        日报推送绝不能因一条坏记录整体归零。无定价的行计 0。
        """
        try:
            cfg = getattr(self, "cfg", None)
            pricing_getter = getattr(self, "get_pricing", None)
            pricing = pricing_getter() if callable(pricing_getter) else get_pricing(cfg)
            cost_query = getattr(self, "query_usage_cost_rows", None)
            rows = (
                await cost_query(pricing, start=start)
                if callable(cost_query)
                else await self.query_usage_grouped(by="provider_model", start=start)
            )
            main_cur = get_main_currency(cfg)
            rates = get_rates(cfg)
            total = 0.0
            for r in rows:
                try:
                    total += compute_row_cost_in_main(r, pricing, main_cur, rates)
                except Exception as e:
                    logger.debug(
                        "[cost_control] 日报成本单行失败 model=%s class=%s",
                        str(r.get("provider_model") or "-") if isinstance(r, dict) else "-",
                        type(e).__name__,
                    )
            return round(total, 6)
        except Exception as e:
            logger.warning("[cost_control] 日报成本聚合失败，按 0 计: %s", e, exc_info=True)
            return 0.0
