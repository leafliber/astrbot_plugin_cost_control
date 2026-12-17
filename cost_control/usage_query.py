"""用量查询 Mixin。

封装对 AstrBot 原生用量表（>=4.30 的 ``ChatRequestStat`` / 历史与旧版
``ProviderStat``）的多维（会话 / 用户 / 模型 / 插件 / 全局）聚合查询，
供预算检查、报表、排行榜、命令复用。

双表兼容策略：
- AstrBot >=4.30 引入请求级 ``chat_request_stats`` 表（含 ``plugin_id``、
  ``status``、``duration``、``time_to_first_token`` 等字段）并停止写入
  ``provider_stats``，历史记录仍留在 ``provider_stats``。
- 当两张表均存在时通过 ``UNION ALL`` 统一查询（零重复计数、不丢历史）；
  仅存在其一时自动退化为单表查询（兼容 AstrBot <4.30 与精简测试库）。

可测性设计：聚合与排行榜计算逻辑抽成模块级纯函数（不依赖 astrbot /
sqlmodel，可单测）；DB 查询在 ``UsageQueryMixin`` 方法内延迟 import astrbot，
使本模块顶层零第三方依赖，本地可直接 import 测试。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from .cache_diag import CACHE_DISTORTED_NOTE, is_cache_metering_distorted

# 时序分桶支持的列白名单（由 ``query_usage_timeseries`` 校验后传入 ``bucketize_rows``）。
TIMESERIES_BUCKETS = ("day", "hour")

# 核心对话（ChatRequestStat.plugin_id 为空或历史 ProviderStat 行）的统一展示标识。
CORE_PLUGIN_ID = "<core>"


def normalize_plugin_id(plugin_id: Any) -> str:
    """将原生 ``plugin_id`` 归一化为展示键（空值归入 ``<core>``，纯函数）。"""
    if plugin_id is None:
        return CORE_PLUGIN_ID
    text = str(plugin_id).strip()
    return text or CORE_PLUGIN_ID


def _to_utc_naive(dt: datetime | None) -> datetime | None:
    """将 aware datetime 归一化为 naive UTC，与 SQLite ``DateTime(timezone=False)`` 对齐。"""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def resolve_stat_models() -> tuple[Any | None, Any | None]:
    """安全探测当前 AstrBot 版本暴露的 ``(ChatRequestStat, ProviderStat)`` 模型类。"""
    try:
        import astrbot.core.db.po as po

        return getattr(po, "ChatRequestStat", None), getattr(po, "ProviderStat", None)
    except Exception:
        return None, None


async def flush_chat_usage_writer(db: Any, *, timeout: float = 0.5) -> None:
    """若宿主数据库带异步 ``chat_usage_writer``，有界等待其刷盘（绝不抛异常）。"""
    writer = getattr(db, "chat_usage_writer", None)
    flush = getattr(writer, "flush", None)
    if not callable(flush):
        return
    try:
        await asyncio.wait_for(flush(), timeout=timeout)
    except Exception:
        pass


async def detect_available_stat_tables(
    session: Any,
    *,
    chat_model: Any | None = None,
    provider_model: Any | None = None,
) -> tuple[bool, bool]:
    """检测当前数据库连接上 ``chat_request_stats`` 与 ``provider_stats`` 实际是否存在。"""
    if chat_model is None and provider_model is None:
        chat_model, provider_model = resolve_stat_models()
    want_chat = chat_model is not None
    want_provider = provider_model is not None
    if not want_chat and not want_provider:
        return False, False
    conn_getter = getattr(session, "connection", None)
    if not callable(conn_getter):
        return want_chat, want_provider
    try:
        from sqlalchemy import inspect as sa_inspect

        conn = await conn_getter()

        def _check(sync_conn: Any) -> tuple[bool, bool]:
            insp = sa_inspect(sync_conn)
            has_chat = want_chat and insp.has_table(
                getattr(chat_model, "__tablename__", "chat_request_stats")
            )
            has_provider = want_provider and insp.has_table(
                getattr(provider_model, "__tablename__", "provider_stats")
            )
            return has_chat, has_provider

        return await conn.run_sync(_check)
    except Exception:
        return want_chat, want_provider


async def detect_chat_stat_columns(
    session: Any,
    chat_model: Any | None,
) -> set[str]:
    """检测 ``chat_request_stats`` 表实际存在的列名（兼容未迁移 R7 列的旧库）。"""
    if chat_model is None:
        return set()
    table = getattr(chat_model, "__table__", None)
    model_cols = {c.name for c in table.columns} if table is not None else set()
    conn_getter = getattr(session, "connection", None)
    if not callable(conn_getter):
        return model_cols
    try:
        from sqlalchemy import inspect as sa_inspect

        conn = await conn_getter()
        table_name = getattr(chat_model, "__tablename__", "chat_request_stats")

        def _cols(sync_conn: Any) -> set[str]:
            insp = sa_inspect(sync_conn)
            if not insp.has_table(table_name):
                return set()
            return {str(c.get("name") or "") for c in insp.get_columns(table_name)}

        return await conn.run_sync(_cols)
    except Exception:
        return model_cols


def _build_usage_source(
    *,
    chat_model: Any | None,
    provider_model: Any | None,
    has_chat: bool,
    has_provider: bool,
    chat_columns: set[str] | None = None,
) -> Any | None:
    """构造统一语义的用量查询源（``UNION ALL`` 双表或单表 subquery）。"""
    from sqlalchemy import Float, Integer, String, literal, union_all
    from sqlmodel import func, select

    selects: list[Any] = []
    if has_chat and chat_model is not None:
        avail = (
            chat_columns
            if chat_columns is not None
            else (
                {c.name for c in chat_model.__table__.columns}
                if getattr(chat_model, "__table__", None) is not None
                else set()
            )
        )

        def _opt_col(name: str, sa_type: Any) -> Any:
            if name in avail and hasattr(chat_model, name):
                return getattr(chat_model, name).label(name)
            return literal(None, type_=sa_type).label(name)

        selects.append(
            select(
                chat_model.created_at.label("created_at"),
                chat_model.provider_id.label("provider_id"),
                chat_model.provider_model.label("provider_model"),
                chat_model.umo.label("umo"),
                chat_model.conversation_id.label("conversation_id"),
                chat_model.plugin_id.label("plugin_id"),
                chat_model.status.label("status"),
                func.coalesce(chat_model.token_input_other, 0).label("token_input_other"),
                chat_model.token_input_cached.label("token_input_cached"),
                func.coalesce(chat_model.token_output, 0).label("token_output"),
                chat_model.duration.label("duration"),
                chat_model.time_to_first_token.label("time_to_first_token"),
                _opt_col("time_to_first_chunk", Float),
                _opt_col("usage_source", String),
                _opt_col("token_output_reported", Integer),
                _opt_col("token_output_estimated", Integer),
            )
        )
    if has_provider and provider_model is not None:
        selects.append(
            select(
                provider_model.created_at.label("created_at"),
                provider_model.provider_id.label("provider_id"),
                provider_model.provider_model.label("provider_model"),
                provider_model.umo.label("umo"),
                provider_model.conversation_id.label("conversation_id"),
                literal(None, type_=String).label("plugin_id"),
                provider_model.status.label("status"),
                func.coalesce(provider_model.token_input_other, 0).label("token_input_other"),
                provider_model.token_input_cached.label("token_input_cached"),
                func.coalesce(provider_model.token_output, 0).label("token_output"),
                (provider_model.end_time - provider_model.start_time).label("duration"),
                func.nullif(provider_model.time_to_first_token, 0).label("time_to_first_token"),
                literal(None, type_=Float).label("time_to_first_chunk"),
                literal(None, type_=String).label("usage_source"),
                literal(None, type_=Integer).label("token_output_reported"),
                literal(None, type_=Integer).label("token_output_estimated"),
            )
        )
    if not selects:
        return None
    if len(selects) == 1:
        return selects[0].subquery("cc_usage_stats")
    return union_all(*selects).subquery("cc_usage_stats")


def _plugin_group_expr(cols: Any) -> Any:
    """将 SQL 层的 ``plugin_id`` 归一化为非空键（NULL/空白 → ``<core>``）。"""
    from sqlmodel import func

    return func.coalesce(func.nullif(func.trim(cols.plugin_id), ""), CORE_PLUGIN_ID)


def _distorted_cache_expr(cols: Any) -> Any:
    """SQL 层判定行是否属于中转流式未上报真实计量的畸变样本（严格非 NULL 布尔表达式）。"""
    from sqlalchemy import and_, or_
    from sqlmodel import func

    is_estimated = func.lower(func.trim(func.coalesce(cols.usage_source, ""))) == "estimated"
    zero_reported_output = func.coalesce(cols.token_output_reported, -1) == 0
    zero_or_null_cache = func.coalesce(cols.token_input_cached, 0) == 0
    is_streaming = or_(
        cols.time_to_first_chunk.is_not(None),
        func.coalesce(cols.time_to_first_token, 0) > 0,
    )
    has_output_contradiction = or_(
        func.coalesce(cols.token_output_estimated, 0) > 0,
        func.coalesce(cols.token_output, 0) > 0,
    )
    return or_(
        and_(is_estimated, zero_or_null_cache),
        and_(
            zero_reported_output,
            zero_or_null_cache,
            or_(is_streaming, has_output_contradiction),
        ),
    )


def _cache_columns(cols: Any) -> tuple[Any, Any, Any, Any, Any]:
    """按有效上报缓存的请求累计分母，剔除未知值与中转流式畸变样本，保留真实上报的零。"""
    from sqlalchemy import and_, case, func, not_

    distorted = _distorted_cache_expr(cols)
    valid_known = and_(cols.token_input_cached.is_not(None), not_(distorted))
    return (
        func.coalesce(func.sum(case((valid_known, 1), else_=0)), 0),
        func.coalesce(func.sum(case((valid_known, cols.token_input_other), else_=0)), 0),
        func.coalesce(
            func.sum(case((and_(valid_known, cols.token_input_cached == 0), 1), else_=0)),
            0,
        ),
        func.coalesce(func.sum(case((distorted, 1), else_=0)), 0),
        func.coalesce(func.sum(case((valid_known, cols.token_input_cached), else_=0)), 0),
    )


def _error_count_expr(cols: Any) -> Any:
    """SQL 层统计非 ``completed`` 状态（error / aborted 等）的调用次数。"""
    from sqlalchemy import and_, case
    from sqlmodel import func

    return func.coalesce(
        func.sum(
            case(
                (
                    and_(
                        cols.status.is_not(None),
                        cols.status != "",
                        cols.status != "completed",
                    ),
                    1,
                ),
                else_=0,
            )
        ),
        0,
    )


def _apply_usage_filters(
    stmt: Any,
    cols: Any,
    *,
    umo: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    plugin_id: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Any:
    """向统一用量查询附加条件筛选。"""
    from sqlalchemy import or_
    from sqlmodel import func

    if umo:
        stmt = stmt.where(cols.umo == umo)
    if provider:
        stmt = stmt.where(cols.provider_id == provider)
    if model:
        stmt = stmt.where(cols.provider_model == model)
    if plugin_id is not None:
        pid = str(plugin_id).strip()
        if not pid or pid == CORE_PLUGIN_ID:
            stmt = stmt.where(or_(cols.plugin_id.is_(None), func.trim(cols.plugin_id) == ""))
        else:
            stmt = stmt.where(cols.plugin_id == pid)
    start_naive = _to_utc_naive(start)
    end_naive = _to_utc_naive(end)
    if start_naive is not None:
        stmt = stmt.where(cols.created_at >= start_naive)
    if end_naive is not None:
        stmt = stmt.where(cols.created_at <= end_naive)
    return stmt


def aggregate_rows(rows: list[Any]) -> dict[str, Any]:
    """聚合 ``ChatRequestStat`` / ``ProviderStat`` 行（或类似对象）的 token 三类与条数。

    纯函数，仅依赖每个行的 ``token_input_other`` / ``token_input_cached`` /
    ``token_output`` 属性，可脱离 DB 单测。

    Args:
        rows: 统计行对象列表（或任何含上述属性的 duck-typed 对象）。

    Returns:
        含 ``token_input_other`` / ``token_input_cached`` / ``token_output`` /
        ``count`` 的聚合 dict。
    """
    s_other = 0
    s_cached = 0
    s_output = 0
    for row in rows:
        s_other += int(getattr(row, "token_input_other", 0) or 0)
        s_cached += int(getattr(row, "token_input_cached", 0) or 0)
        s_output += int(getattr(row, "token_output", 0) or 0)
    return {
        "token_input_other": s_other,
        "token_input_cached": s_cached,
        "token_output": s_output,
        "count": len(rows),
    }


def _bucket_key(created: Any, bucket: str) -> str | None:
    """从行的 ``created_at`` 派生桶 key（纯函数）。

    - ``day``：``"YYYY-MM-DD"``。
    - ``hour``：``"YYYY-MM-DD HH:00"``。

    输入为 None 或解析失败返回 None（该行被丢弃）。
    """
    if created is None:
        return None
    try:
        dt = created if isinstance(created, datetime) else datetime.fromisoformat(str(created))
        # 与 SQL strftime 一致：带偏移时间转 UTC，SQLite 无时区值按 UTC 解释。
        dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        day = dt.strftime("%Y-%m-%d")
        if bucket == "hour":
            return f"{day} {dt:%H}:00"
        return day
    except Exception:
        return None


def bucketize_rows(
    rows: list[Any],
    bucket: str = "day",
) -> list[dict[str, Any]]:
    """应用层分桶聚合（纯函数，便于脱离 DB 单测）。

    Args:
        rows: 统计行对象列表（duck-typed，含 ``created_at`` 与 token 三类）。
        bucket: ``"day"`` 或 ``"hour"``。

    Returns:
        ``[{bucket, token_input_other, token_input_cached, token_output, count}, ...]``，
        按 bucket 升序。``created_at`` 缺失的行被跳过。
    """
    buckets: dict[str, dict[str, int]] = {}
    for row in rows:
        key = _bucket_key(getattr(row, "created_at", None), bucket)
        if key is None:
            continue
        b = buckets.setdefault(
            key,
            {"token_input_other": 0, "token_input_cached": 0, "token_output": 0, "count": 0},
        )
        b["token_input_other"] += int(getattr(row, "token_input_other", 0) or 0)
        b["token_input_cached"] += int(getattr(row, "token_input_cached", 0) or 0)
        b["token_output"] += int(getattr(row, "token_output", 0) or 0)
        b["count"] += 1
    return [{"bucket": k, **v} for k, v in sorted(buckets.items())]


def build_plugin_leaderboard_rows(
    rows: list[dict[str, Any]],
    pricing: dict[str, Any],
    main_cur: str = "USD",
    rates: dict[str, float] | None = None,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """按 ``plugin_id`` 聚合成本、Token 与缓存命中率排行榜（纯函数）。

    Args:
        rows: 含 ``plugin_id`` / ``provider_id`` / ``provider_model`` / token 三类 /
            ``count``（及可选 ``error_count`` / ``created_at``）的成本计算行。
        pricing: 生效定价结构。
        main_cur: 主货币代码。
        rates: 汇率表。
        limit: 最多返回条数（<=0 表示不限）。

    Returns:
        按 ``(cost DESC, tokens DESC, count DESC, plugin_id ASC)`` 排序的列表，每项含：
        ``plugin_id`` / ``count`` / ``error_count`` / ``token_input_other`` /
        ``token_input_cached`` / ``token_output`` / ``tokens`` /
        ``cache_hit_rate`` / ``cost`` / ``pct`` / ``cost_pct``。
    """
    from .cost import compute_row_cost_in_main

    _rates = rates or {}
    agg: dict[str, dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        pid = normalize_plugin_id(row.get("plugin_id"))
        entry = agg.setdefault(
            pid,
            {
                "plugin_id": pid,
                "count": 0,
                "error_count": 0,
                "token_input_other": 0,
                "token_input_cached": 0,
                "token_output": 0,
                "tokens": 0,
                "cache_hit_rate": 0.0,
                "cache_samples": 0,
                "cache_other": 0,
                "cache_cached": 0,
                "cache_zero": 0,
                "cache_unreported_distorted": 0,
                "cost": 0.0,
                "pct": 0.0,
                "cost_pct": 0.0,
            },
        )
        tio = int(row.get("token_input_other", 0) or 0)
        tic = int(row.get("token_input_cached", 0) or 0)
        tout = int(row.get("token_output", 0) or 0)
        entry["count"] += int(row.get("count", 0) or 0)
        entry["error_count"] += int(row.get("error_count", 0) or 0)
        entry["token_input_other"] += tio
        entry["token_input_cached"] += tic
        entry["token_output"] += tout
        entry["tokens"] += tio + tic + tout
        distorted_row = is_cache_metering_distorted(row)
        known = row.get("token_input_cached") is not None and not distorted_row
        count = int(row.get("count") or 0)
        entry["cache_samples"] += int(row.get("cache_samples", count if known else 0) or 0)
        entry["cache_other"] += int(row.get("cache_other", tio if known else 0) or 0)
        entry["cache_cached"] += int(row.get("cache_cached", tic if known else 0) or 0)
        entry["cache_zero"] += int(
            row.get("cache_zero", count if known and not tic else 0) or 0
        )
        entry["cache_unreported_distorted"] += int(
            row.get("cache_unreported_distorted", count if distorted_row else 0) or 0
        )
        try:
            entry["cost"] += compute_row_cost_in_main(row, pricing, main_cur, _rates)
        except Exception:
            pass

    total_tokens = sum(int(item["tokens"]) for item in agg.values())
    total_cost = sum(float(item["cost"]) for item in agg.values())
    out: list[dict[str, Any]] = []
    for item in agg.values():
        cache_cached = item.pop("cache_cached")
        denom = item.pop("cache_other") + cache_cached
        item["cache_unknown"] = max(
            0, item["count"] - item["cache_samples"] - item["cache_unreported_distorted"]
        )
        item["cache_hit_rate"] = (
            round(cache_cached * 100.0 / denom, 1) if denom > 0 else 0.0
        )
        item["cache_unreported_distorted_note"] = (
            CACHE_DISTORTED_NOTE if item["cache_unreported_distorted"] > 0 else ""
        )
        item["cost"] = round(float(item["cost"]), 6)
        item["pct"] = round(item["tokens"] * 100.0 / total_tokens, 1) if total_tokens > 0 else 0.0
        item["cost_pct"] = (
            round(item["cost"] * 100.0 / total_cost, 1) if total_cost > 0 else 0.0
        )
        out.append(item)

    out.sort(key=lambda x: (-x["cost"], -x["tokens"], -x["count"], x["plugin_id"]))
    if limit and limit > 0:
        return out[:limit]
    return out


class UsageQueryMixin:
    """查询原生 ``ChatRequestStat`` / 历史 ``ProviderStat`` 聚合用量的 Mixin。"""

    # 由 ``Main`` 宿主提供（Mixin 不定义 ``__init__``）。
    context: Any

    async def _resolve_usage_source(self, session: Any) -> Any | None:
        """基于当前 session 可用的表构造统一查询源。"""
        chat_model, provider_model = resolve_stat_models()
        has_chat, has_provider = await detect_available_stat_tables(
            session,
            chat_model=chat_model,
            provider_model=provider_model,
        )
        chat_columns = (
            await detect_chat_stat_columns(session, chat_model)
            if has_chat and chat_model is not None
            else None
        )
        return _build_usage_source(
            chat_model=chat_model,
            provider_model=provider_model,
            has_chat=has_chat,
            has_provider=has_provider,
            chat_columns=chat_columns,
        )

    async def query_usage(
        self,
        *,
        umo: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        plugin_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict[str, Any]:
        """按条件聚合查询 token 用量（SQL SUM/COUNT，兼容双表，失败返回零值）。

        Args:
            umo: 会话标识（unified message origin），None 表示不限。
            provider: Provider ID，None 表示不限。
            model: 模型名，None 表示不限。
            plugin_id: 插件 ID（``"<core>"`` 表示核心对话），None 表示不限。
            start: 窗口起始时间（含）。
            end: 窗口结束时间（含）。

        Returns:
            包含 ``token_input_other`` / ``token_input_cached`` / ``token_output``
            / ``count`` 的聚合 dict。
        """
        from sqlmodel import func, select

        zero: dict[str, Any] = {
            "token_input_other": 0,
            "token_input_cached": 0,
            "token_output": 0,
            "count": 0,
        }
        try:
            db = self.context.get_db()
            async with db.get_db() as session:
                src = await self._resolve_usage_source(session)
                if src is None:
                    return zero
                cols = src.c
                stmt = select(
                    func.coalesce(func.sum(cols.token_input_other), 0),
                    func.coalesce(func.sum(cols.token_input_cached), 0),
                    func.coalesce(func.sum(cols.token_output), 0),
                    func.count(),
                )
                stmt = _apply_usage_filters(
                    stmt,
                    cols,
                    umo=umo,
                    provider=provider,
                    model=model,
                    plugin_id=plugin_id,
                    start=start,
                    end=end,
                )
                result = await session.execute(stmt)
                row = result.one()
            return {
                "token_input_other": int(row[0] or 0),
                "token_input_cached": int(row[1] or 0),
                "token_output": int(row[2] or 0),
                "count": int(row[3] or 0),
            }
        except Exception:
            return zero

    async def delete_usage_by_provider(self, provider_id: str) -> int:
        """按精确 Provider ID 删除 AstrBot 原生用量记录（双表同步清理）。

        该操作仅供已从 AstrBot 配置中删除的 Provider 残留清理使用。调用方必须先
        校验 Provider 已不在当前配置中；这里坚持精确匹配，避免名称前缀相近时误删。
        数据库异常直接向上抛出，由 Web API 返回明确失败，不能把失败伪装成删除 0 条。
        """
        pid = str(provider_id or "").strip()
        if not pid:
            return 0

        from sqlalchemy import delete

        chat_model, provider_model = resolve_stat_models()
        db = self.context.get_db()
        await flush_chat_usage_writer(db)
        deleted = 0
        async with db.get_db() as session:
            has_chat, has_provider = await detect_available_stat_tables(
                session,
                chat_model=chat_model,
                provider_model=provider_model,
            )
            if has_chat and chat_model is not None:
                res = await session.execute(
                    delete(chat_model).where(chat_model.provider_id == pid)
                )
                deleted += int(res.rowcount or 0)
            if has_provider and provider_model is not None:
                res = await session.execute(
                    delete(provider_model).where(provider_model.provider_id == pid)
                )
                deleted += int(res.rowcount or 0)
            await session.commit()
            return deleted

    async def query_records(
        self,
        *,
        umo: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        plugin_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 100,
    ) -> list[Any]:
        """按条件查询原生用量明细行（最新优先，兼容双表，失败返回空列表）。"""
        from sqlmodel import select

        try:
            db = self.context.get_db()
            async with db.get_db() as session:
                src = await self._resolve_usage_source(session)
                if src is None:
                    return []
                cols = src.c
                stmt = select(src)
                stmt = _apply_usage_filters(
                    stmt,
                    cols,
                    umo=umo,
                    provider=provider,
                    model=model,
                    plugin_id=plugin_id,
                    start=start,
                    end=end,
                )
                stmt = stmt.order_by(cols.created_at.desc()).limit(limit)
                result = await session.execute(stmt)
                return [SimpleNamespace(**dict(r)) for r in result.mappings().all()]
        except Exception:
            return []

    async def query_usage_grouped(
        self,
        *,
        by: str = "model",
        umo: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        plugin_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """按 ``by`` 分组聚合 token 用量（支持模型 / provider / 会话 / 插件维度）。

        Args:
            by: ``"model"``、``"provider"``、``"umo"``、``"plugin"``、
                ``"provider_model"`` 或 ``"plugin_provider_model"``。
            umo: 会话标识，None 表示不限。
            provider: Provider ID，None 表示不限。
            model: 模型名（``provider_model``），None 表示不限。
            plugin_id: 插件 ID，None 表示不限。
            start: 窗口起始（含）。
            end: 窗口结束（含）。

        Returns:
            分组聚合行列表；失败返回空列表。
        """
        from sqlmodel import func, select

        try:
            db = self.context.get_db()
            async with db.get_db() as session:
                src = await self._resolve_usage_source(session)
                if src is None:
                    return []
                cols = src.c
                plugin_col = _plugin_group_expr(cols)
                err_col = _error_count_expr(cols)

                if by == "plugin_provider_model":
                    stmt = select(  # type: ignore[call-overload]
                        plugin_col,
                        cols.provider_id,
                        cols.provider_model,
                        func.coalesce(func.sum(cols.token_input_other), 0),
                        func.coalesce(func.sum(cols.token_input_cached), 0),
                        func.coalesce(func.sum(cols.token_output), 0),
                        func.count(),
                        err_col,
                        *_cache_columns(cols),
                    ).group_by(plugin_col, cols.provider_id, cols.provider_model)
                elif by == "provider_model":
                    stmt = select(  # type: ignore[call-overload]
                        cols.provider_id,
                        cols.provider_model,
                        func.coalesce(func.sum(cols.token_input_other), 0),
                        func.coalesce(func.sum(cols.token_input_cached), 0),
                        func.coalesce(func.sum(cols.token_output), 0),
                        func.count(),
                    ).group_by(cols.provider_id, cols.provider_model)
                elif by == "plugin":
                    stmt = select(  # type: ignore[call-overload]
                        plugin_col,
                        func.coalesce(func.sum(cols.token_input_other), 0),
                        func.coalesce(func.sum(cols.token_input_cached), 0),
                        func.coalesce(func.sum(cols.token_output), 0),
                        func.count(),
                        err_col,
                    ).group_by(plugin_col)
                else:
                    if by == "provider":
                        group_col = cols.provider_id
                    elif by == "umo":
                        group_col = cols.umo
                    else:
                        group_col = cols.provider_model
                    stmt = select(  # type: ignore[call-overload]
                        group_col,
                        func.coalesce(func.sum(cols.token_input_other), 0),
                        func.coalesce(func.sum(cols.token_input_cached), 0),
                        func.coalesce(func.sum(cols.token_output), 0),
                        func.count(),
                    ).group_by(group_col)

                stmt = _apply_usage_filters(
                    stmt,
                    cols,
                    umo=umo,
                    provider=provider,
                    model=model,
                    plugin_id=plugin_id,
                    start=start,
                    end=end,
                )
                result = await session.execute(stmt)
                rows = result.all()

            out: list[dict[str, Any]] = []
            for r in rows:
                if by == "plugin_provider_model":
                    pid_norm = normalize_plugin_id(r[0])
                    out.append(
                        {
                            "plugin_id": pid_norm,
                            "provider_id": str(r[1] or ""),
                            "provider_model": str(r[2] or ""),
                            "key": str(r[2] or ""),
                            "token_input_other": int(r[3] or 0),
                            "token_input_cached": int(r[4] or 0),
                            "token_output": int(r[5] or 0),
                            "count": int(r[6] or 0),
                            "error_count": int(r[7] or 0),
                            "cache_samples": int(r[8] or 0),
                            "cache_other": int(r[9] or 0),
                            "cache_zero": int(r[10] or 0),
                            "cache_unreported_distorted": int(r[11] or 0),
                            "cache_cached": int(r[12] or 0),
                        }
                    )
                elif by == "provider_model":
                    out.append(
                        {
                            "provider_id": str(r[0] or ""),
                            "provider_model": str(r[1] or ""),
                            "key": str(r[1] or ""),
                            "token_input_other": int(r[2] or 0),
                            "token_input_cached": int(r[3] or 0),
                            "token_output": int(r[4] or 0),
                            "count": int(r[5] or 0),
                        }
                    )
                elif by == "plugin":
                    pid_norm = normalize_plugin_id(r[0])
                    out.append(
                        {
                            "key": pid_norm,
                            "plugin_id": pid_norm,
                            "token_input_other": int(r[1] or 0),
                            "token_input_cached": int(r[2] or 0),
                            "token_output": int(r[3] or 0),
                            "count": int(r[4] or 0),
                            "error_count": int(r[5] or 0),
                        }
                    )
                else:
                    out.append(
                        {
                            "key": str(r[0] or ""),
                            "token_input_other": int(r[1] or 0),
                            "token_input_cached": int(r[2] or 0),
                            "token_output": int(r[3] or 0),
                            "count": int(r[4] or 0),
                        }
                    )
            return out
        except Exception:
            return []

    async def query_usage_cost_rows(
        self,
        pricing: dict[str, Any],
        *,
        umo: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        plugin_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        group_by_plugin: bool = False,
    ) -> list[dict[str, Any]]:
        """返回适合成本计算的 Provider/模型聚合行（可选保留 ``plugin_id`` 维度）。

        无分时策略时复用快速分组查询。存在分时策略时，仅为相关 Provider 增加 UTC
        分钟分组并附 ``created_at``；未配置策略的 Provider 仍只产生一条聚合行。
        """
        from .pricing_schedule import scheduled_provider_ids

        schedules = pricing.get("schedules") if isinstance(pricing, dict) else None
        scheduled = scheduled_provider_ids(schedules)
        if not scheduled:
            rows = await self.query_usage_grouped(
                by="plugin_provider_model" if group_by_plugin else "provider_model",
                umo=umo,
                provider=provider,
                model=model,
                plugin_id=plugin_id,
                start=start,
                end=end,
            )
            return await self._expand_nonlinear_cost_rows(
                pricing,
                rows,
                umo=umo,
                provider=provider,
                model=model,
                plugin_id=plugin_id,
                start=start,
                end=end,
                group_by_plugin=group_by_plugin,
            )

        from sqlalchemy import case
        from sqlmodel import func, select

        try:
            db = self.context.get_db()
            async with db.get_db() as session:
                src = await self._resolve_usage_source(session)
                if src is None:
                    return []
                cols = src.c
                pricing_bucket = case(
                    (
                        cols.provider_id.in_(sorted(scheduled)),
                        func.strftime("%Y-%m-%d %H:%M", cols.created_at),
                    ),
                    else_="",
                )
                if group_by_plugin:
                    plugin_col = _plugin_group_expr(cols)
                    err_col = _error_count_expr(cols)
                    stmt = select(  # type: ignore[call-overload]
                        pricing_bucket,
                        cols.provider_id,
                        cols.provider_model,
                        func.coalesce(func.sum(cols.token_input_other), 0),
                        func.coalesce(func.sum(cols.token_input_cached), 0),
                        func.coalesce(func.sum(cols.token_output), 0),
                        func.count(),
                        plugin_col,
                        err_col,
                        *_cache_columns(cols),
                    ).group_by(pricing_bucket, plugin_col, cols.provider_id, cols.provider_model)
                else:
                    stmt = select(  # type: ignore[call-overload]
                        pricing_bucket,
                        cols.provider_id,
                        cols.provider_model,
                        func.coalesce(func.sum(cols.token_input_other), 0),
                        func.coalesce(func.sum(cols.token_input_cached), 0),
                        func.coalesce(func.sum(cols.token_output), 0),
                        func.count(),
                    ).group_by(pricing_bucket, cols.provider_id, cols.provider_model)
                stmt = _apply_usage_filters(
                    stmt,
                    cols,
                    umo=umo,
                    provider=provider,
                    model=model,
                    plugin_id=plugin_id,
                    start=start,
                    end=end,
                )
                rows = (await session.execute(stmt)).all()
            out: list[dict[str, Any]] = []
            for row in rows:
                bucket = str(row[0] or "")
                created_at = None
                if bucket:
                    try:
                        created_at = datetime.strptime(bucket, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
                    except ValueError:
                        created_at = None
                item: dict[str, Any] = {
                    "provider_id": str(row[1] or ""),
                    "provider_model": str(row[2] or ""),
                    "key": str(row[2] or ""),
                    "token_input_other": int(row[3] or 0),
                    "token_input_cached": int(row[4] or 0),
                    "token_output": int(row[5] or 0),
                    "count": int(row[6] or 0),
                    "created_at": created_at,
                }
                if group_by_plugin:
                    item["plugin_id"] = normalize_plugin_id(row[7])
                    item["error_count"] = int(row[8] or 0)
                    item["cache_samples"] = int(row[9] or 0)
                    item["cache_other"] = int(row[10] or 0)
                    item["cache_zero"] = int(row[11] or 0)
                    item["cache_unreported_distorted"] = int(row[12] or 0)
                    item["cache_cached"] = int(row[13] or 0)
                out.append(item)
            return await self._expand_nonlinear_cost_rows(
                pricing,
                out,
                umo=umo,
                provider=provider,
                model=model,
                plugin_id=plugin_id,
                start=start,
                end=end,
                group_by_plugin=group_by_plugin,
            )
        except Exception:
            return []

    async def query_plugin_leaderboard(
        self,
        pricing: dict[str, Any],
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        umo: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        main_cur: str = "USD",
        rates: dict[str, float] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """查询按 ``plugin_id`` 维度的成本与缓存命中率排行榜（含 ``<core>``）。"""
        try:
            rows = await self.query_usage_cost_rows(
                pricing,
                umo=umo,
                provider=provider,
                model=model,
                start=start,
                end=end,
                group_by_plugin=True,
            )
            return build_plugin_leaderboard_rows(
                rows,
                pricing,
                main_cur=main_cur,
                rates=rates,
                limit=limit,
            )
        except Exception:
            return []

    async def query_usage_timeseries(
        self,
        *,
        start: datetime,
        end: datetime | None = None,
        bucket: str = "day",
        umo: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        plugin_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """按天 / 小时分桶聚合 token 用量与条数（兼容 ``ChatRequestStat`` + 历史 ``ProviderStat``）。"""
        from sqlmodel import func, select

        try:
            db = self.context.get_db()
            async with db.get_db() as session:
                src = await self._resolve_usage_source(session)
                if src is None:
                    return []
                cols = src.c
                bucket_col = (
                    func.strftime("%Y-%m-%d %H:00", cols.created_at)
                    if bucket == "hour"
                    else func.strftime("%Y-%m-%d", cols.created_at)
                )
                stmt = select(  # type: ignore[call-overload]
                    bucket_col,
                    func.coalesce(func.sum(cols.token_input_other), 0),
                    func.coalesce(func.sum(cols.token_input_cached), 0),
                    func.coalesce(func.sum(cols.token_output), 0),
                    func.count(),
                ).group_by(bucket_col)
                stmt = _apply_usage_filters(
                    stmt,
                    cols,
                    umo=umo,
                    provider=provider,
                    model=model,
                    plugin_id=plugin_id,
                    start=start,
                    end=end,
                )
                result = await session.execute(stmt)
                rows = result.all()
            out: list[dict[str, Any]] = []
            for r in rows:
                bkey = r[0]
                if not bkey:
                    continue
                out.append(
                    {
                        "bucket": str(bkey),
                        "token_input_other": int(r[1] or 0),
                        "token_input_cached": int(r[2] or 0),
                        "token_output": int(r[3] or 0),
                        "count": int(r[4] or 0),
                    }
                )
            out.sort(key=lambda x: x["bucket"])
            return out
        except Exception:
            return []

    async def query_usage_timeseries_by_model(
        self,
        *,
        start: datetime,
        end: datetime | None = None,
        bucket: str = "day",
        umo: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        plugin_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """按 (bucket, provider_id, provider_model) 三元组聚合用量（用于按桶计成本）。"""
        from sqlmodel import func, select

        try:
            db = self.context.get_db()
            async with db.get_db() as session:
                src = await self._resolve_usage_source(session)
                if src is None:
                    return []
                cols = src.c
                bucket_col = (
                    func.strftime("%Y-%m-%d %H:00", cols.created_at)
                    if bucket == "hour"
                    else func.strftime("%Y-%m-%d", cols.created_at)
                )
                stmt = select(  # type: ignore[call-overload]
                    bucket_col,
                    cols.provider_id,
                    cols.provider_model,
                    func.coalesce(func.sum(cols.token_input_other), 0),
                    func.coalesce(func.sum(cols.token_input_cached), 0),
                    func.coalesce(func.sum(cols.token_output), 0),
                    func.count(),
                ).group_by(
                    bucket_col,
                    cols.provider_id,
                    cols.provider_model,
                )
                stmt = _apply_usage_filters(
                    stmt,
                    cols,
                    umo=umo,
                    provider=provider,
                    model=model,
                    plugin_id=plugin_id,
                    start=start,
                    end=end,
                )
                result = await session.execute(stmt)
                rows = result.all()
            out: list[dict[str, Any]] = []
            for r in rows:
                bkey = r[0]
                if not bkey:
                    continue
                out.append(
                    {
                        "bucket": str(bkey),
                        "provider_id": str(r[1] or ""),
                        "provider_model": str(r[2] or ""),
                        "token_input_other": int(r[3] or 0),
                        "token_input_cached": int(r[4] or 0),
                        "token_output": int(r[5] or 0),
                        "count": int(r[6] or 0),
                    }
                )
            out.sort(key=lambda x: (x["bucket"], x["provider_model"]))
            return out
        except Exception:
            return []

    async def query_usage_cost_timeseries(
        self,
        pricing: dict[str, Any],
        *,
        start: datetime,
        end: datetime | None = None,
        bucket: str = "day",
        umo: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        plugin_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """按展示桶返回时间感知的成本计算行。"""
        from .pricing_schedule import scheduled_provider_ids

        schedules = pricing.get("schedules") if isinstance(pricing, dict) else None
        scheduled = scheduled_provider_ids(schedules)
        if not scheduled:
            rows = await self.query_usage_timeseries_by_model(
                start=start,
                end=end,
                bucket=bucket,
                umo=umo,
                provider=provider,
                model=model,
                plugin_id=plugin_id,
            )
            return await self._expand_nonlinear_cost_rows(
                pricing,
                rows,
                umo=umo,
                provider=provider,
                model=model,
                plugin_id=plugin_id,
                start=start,
                end=end,
                bucket=bucket,
            )

        from sqlalchemy import case
        from sqlmodel import func, select

        try:
            db = self.context.get_db()
            async with db.get_db() as session:
                src = await self._resolve_usage_source(session)
                if src is None:
                    return []
                cols = src.c
                display_bucket = (
                    func.strftime("%Y-%m-%d %H:00", cols.created_at)
                    if bucket == "hour"
                    else func.strftime("%Y-%m-%d", cols.created_at)
                )
                pricing_bucket = case(
                    (
                        cols.provider_id.in_(sorted(scheduled)),
                        func.strftime("%Y-%m-%d %H:%M", cols.created_at),
                    ),
                    else_=display_bucket,
                )
                stmt = select(  # type: ignore[call-overload]
                    display_bucket,
                    pricing_bucket,
                    cols.provider_id,
                    cols.provider_model,
                    func.coalesce(func.sum(cols.token_input_other), 0),
                    func.coalesce(func.sum(cols.token_input_cached), 0),
                    func.coalesce(func.sum(cols.token_output), 0),
                    func.count(),
                ).group_by(
                    display_bucket,
                    pricing_bucket,
                    cols.provider_id,
                    cols.provider_model,
                )
                stmt = _apply_usage_filters(
                    stmt,
                    cols,
                    umo=umo,
                    provider=provider,
                    model=model,
                    plugin_id=plugin_id,
                    start=start,
                    end=end,
                )
                rows = (await session.execute(stmt)).all()
            out: list[dict[str, Any]] = []
            for row in rows:
                pricing_key = str(row[1] or "")
                created_at = None
                try:
                    fmt = "%Y-%m-%d %H:%M" if len(pricing_key) > 10 else "%Y-%m-%d"
                    created_at = datetime.strptime(pricing_key, fmt).replace(tzinfo=UTC)
                except ValueError:
                    pass
                out.append(
                    {
                        "bucket": str(row[0] or ""),
                        "provider_id": str(row[2] or ""),
                        "provider_model": str(row[3] or ""),
                        "token_input_other": int(row[4] or 0),
                        "token_input_cached": int(row[5] or 0),
                        "token_output": int(row[6] or 0),
                        "count": int(row[7] or 0),
                        "created_at": created_at,
                    }
                )
            out.sort(key=lambda item: (item["bucket"], item["provider_model"]))
            return await self._expand_nonlinear_cost_rows(
                pricing,
                out,
                umo=umo,
                provider=provider,
                model=model,
                plugin_id=plugin_id,
                start=start,
                end=end,
                bucket=bucket,
            )
        except Exception:
            return []

    async def _expand_nonlinear_cost_rows(
        self,
        pricing: dict[str, Any],
        rows: list[dict[str, Any]],
        *,
        umo: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        plugin_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        bucket: str | None = None,
        group_by_plugin: bool = False,
    ) -> list[dict[str, Any]]:
        """阶梯与表达式必须逐条计费，先 SUM 会错误改变每次调用命中的档位。"""
        from .cost import resolve_effective_pricing

        nonlinear = {
            (str(row.get("provider_id") or ""), str(row.get("provider_model") or ""))
            for row in rows
            if (
                resolve_effective_pricing(
                    row.get("provider_id"),
                    row.get("provider_model"),
                    pricing,
                    row.get("created_at"),
                )
                or {}
            ).get("mode")
            in ("per_tier", "tiered_expr")
        }
        if not nonlinear:
            return rows

        from sqlalchemy import tuple_
        from sqlmodel import func, select

        async with self.context.get_db().get_db() as session:
            src = await self._resolve_usage_source(session)
            if src is None:
                return rows
            cols = src.c
            stmt = select(src).where(
                tuple_(
                    func.coalesce(cols.provider_id, ""),
                    func.coalesce(cols.provider_model, ""),
                ).in_(sorted(nonlinear))
            )
            stmt = _apply_usage_filters(
                stmt,
                cols,
                umo=umo,
                provider=provider,
                model=model,
                plugin_id=plugin_id,
                start=start,
                end=end,
            )
            details = (await session.execute(stmt)).mappings().all()

        out = [
            row
            for row in rows
            if (str(row.get("provider_id") or ""), str(row.get("provider_model") or ""))
            not in nonlinear
        ]
        for detail in details:
            created = detail["created_at"]
            if isinstance(created, str):
                try:
                    created = datetime.fromisoformat(created)
                except ValueError:
                    created = None
            if isinstance(created, datetime) and created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            row: dict[str, Any] = {
                "provider_id": str(detail["provider_id"] or ""),
                "provider_model": str(detail["provider_model"] or ""),
                "key": str(detail["provider_model"] or ""),
                "count": 1,
                "token_input_other": int(detail["token_input_other"] or 0),
                "token_input_cached": int(detail["token_input_cached"] or 0),
                "token_output": int(detail["token_output"] or 0),
                "created_at": created,
            }
            if group_by_plugin:
                row["plugin_id"] = normalize_plugin_id(detail["plugin_id"])
                distorted = is_cache_metering_distorted(detail)
                valid_known = detail["token_input_cached"] is not None and not distorted
                row["cache_samples"] = int(valid_known)
                row["cache_other"] = row["token_input_other"] if valid_known else 0
                row["cache_cached"] = row["token_input_cached"] if valid_known else 0
                row["cache_zero"] = int(valid_known and detail["token_input_cached"] == 0)
                row["cache_unreported_distorted"] = int(distorted)
                status = str(detail["status"] or "")
                row["error_count"] = 1 if (status and status != "completed") else 0
            if bucket is not None:
                row["bucket"] = _bucket_key(created, bucket)
            out.append(row)
        if bucket is not None:
            out.sort(key=lambda item: (item["bucket"] or "", item["provider_model"]))
        return out
