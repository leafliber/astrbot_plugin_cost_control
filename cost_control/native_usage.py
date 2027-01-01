"""兼容 AstrBot 4.30 的请求用量表与旧版的轮次表，仅访问宿主已有的表。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any


async def _stat_models(session: Any) -> list[Any]:
    from astrbot.core.db import po
    from sqlalchemy import inspect

    legacy = getattr(po, "ProviderStat", None)
    chat = getattr(po, "ChatRequestStat", None)
    if chat is None and legacy is not None:
        return [legacy]

    def existing(conn: Any) -> list[Any]:
        inspector = inspect(conn)
        return [
            model
            for model in (chat, legacy)
            if model is not None and inspector.has_table(model.__tablename__)
        ]

    connection = await session.connection()
    tables = await connection.run_sync(existing)
    if not tables:
        raise RuntimeError("AstrBot 原生用量表不可用")
    return tables


def _utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo is not None else dt


def _has_usage(model: Any) -> Any:
    """失败且没有实际用量的重试不应产生按次费用，保留中断时已产生的用量。"""
    from sqlalchemy import or_

    return or_(
        model.status == "completed",
        model.token_input_other > 0,
        model.token_input_cached > 0,
        model.token_output > 0,
    )


async def usage_rows(
    session: Any,
    *,
    umo: str | None,
    provider: str | None,
    model: str | None,
    start: datetime | None,
    end: datetime | None,
    include_plugin: bool = False,
) -> Any:
    """原生统计从 4.30 起只写新表。筛选在各表内完成，以复用现有索引。"""
    from sqlalchemy import func, literal, select, union_all

    queries = []
    for stat in await _stat_models(session):
        query = select(
            stat.id,
            stat.created_at,
            stat.umo,
            stat.provider_id,
            stat.provider_model,
            stat.conversation_id,
            stat.status,
            func.coalesce(stat.token_input_other, 0).label("token_input_other"),
            func.coalesce(stat.token_input_cached, 0).label("token_input_cached"),
            func.coalesce(stat.token_output, 0).label("token_output"),
        )
        is_chat = stat.__tablename__ == "chat_request_stats"
        if include_plugin:
            # 旧表没有记录调用来源，不能把升级前的历史用量归给核心对话。
            plugin = (
                func.coalesce(func.nullif(func.trim(stat.plugin_id), ""), "<core>")
                if is_chat
                else literal("<legacy>")
            )
            query = query.add_columns(plugin.label("plugin_id"))
        if is_chat:
            query = query.where(_has_usage(stat))
        if umo:
            query = query.where(stat.umo == umo)
        if provider:
            query = query.where(stat.provider_id == provider)
        if model:
            query = query.where(stat.provider_model == model)
        if start is not None:
            query = query.where(stat.created_at >= _utc(start))
        if end is not None:
            query = query.where(stat.created_at <= _utc(end))
        queries.append(query)
    source = queries[0] if len(queries) == 1 else union_all(*queries)
    return source.subquery("cc_usage")


async def _flush(db: Any) -> None:
    flush = getattr(getattr(db, "chat_usage_writer", None), "flush", None)
    if callable(flush):
        try:
            await asyncio.wait_for(flush(), timeout=0.5)
        except Exception:
            pass


async def delete_native_usage(context: Any, *, provider_id: str | None) -> int:
    """先等宿主完成排队的写入，再在同一事务中清理。仅显式传入 None 时清空。"""
    from sqlalchemy import delete

    db = context.get_db() if callable(getattr(context, "get_db", None)) else None
    await _flush(db)
    maker = db.get_db if db is not None else context.session_maker
    deleted = 0
    async with maker() as session:
        for stat in await _stat_models(session):
            stmt = delete(stat)
            if provider_id is not None:
                stmt = stmt.where(stat.provider_id == provider_id)
            result = await session.execute(stmt)
            deleted += int(result.rowcount or 0)
        await session.commit()
    return deleted


async def chat_steps(
    db: Any, umo: str, conversation_id: str, start: datetime, end: datetime
) -> list[Any]:
    """取当前事件时间范围内的核心对话步骤，排除同会话的插件后台调用。"""
    from astrbot.core.db import po
    from sqlalchemy import select

    stat = getattr(po, "ChatRequestStat", None)
    if stat is None:
        return []
    await _flush(db)
    async with db.get_db() as session:
        if stat not in await _stat_models(session):
            return []
        query = (
            select(stat)
            .where(
                stat.umo == umo,
                stat.conversation_id == conversation_id,
                stat.plugin_id.is_(None),
                stat.created_at >= _utc(start),
                stat.created_at <= _utc(end),
                _has_usage(stat),
            )
            .order_by(stat.created_at, stat.id)
        )
        return list((await session.execute(query)).scalars().all())
