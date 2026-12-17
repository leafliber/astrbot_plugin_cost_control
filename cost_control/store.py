"""存储 Mixin。

负责自有补充表的持久化（独立 sqlite 文件，放在 ``StarTools.get_data_dir`` 返回的
数据目录），并复用 AstrBot 内置 ``Preference`` 表存配置 / 状态（告警冷却、计数等）。

设计决策：补充数据（每请求的 cache_creation、归因注入量、user_id 等原生 ``ProviderStat``
没有的字段）存独立 sqlite，与 AstrBot 主库解耦——零 schema 干扰、astrbot 升级免疫。
与 ``ProviderStat`` 的关联在应用层按 ``umo + provider_id + created_at`` 完成。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from astrbot import logger
from astrbot.api.star import StarTools
from sqlalchemy import DateTime, Index, delete, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import JSON, Field, SQLModel, select

from .cache_diag import MAX_CACHE_EVENT_BLOB_CHARS, compact_cache_event_blobs

PLUGIN_NAME = "astrbot_plugin_cost_control"

_COMPOSITE_INDEX_DDL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS ix_cost_supplements_umo_created_at "
    "ON cost_supplements (umo, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_cost_supplements_provider_created_at "
    "ON cost_supplements (provider_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_cache_events_umo_created_at "
    "ON cache_events (umo, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_cache_events_type_created_at "
    "ON cache_events (type, created_at DESC)",
)


def _register_sqlite_pragmas(engine: Any) -> None:
    """为连接池每个新建 SQLite 连接统一应用性能与并发 PRAGMA。

    此前仅在初始化单连接上执行一次 PRAGMA，连接池后续创建的新连接全部退回
    SQLite 默认值（``synchronous=FULL``、``cache_size=-2000``、``temp_store=DEFAULT``）。
    挂到 ``engine.sync_engine`` 的 ``connect`` 事件后，每个物理连接建立时都会
    自动生效，且 ``busy_timeout=30000`` 最先执行避免并发建连锁冲突。
    """

    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite_connection(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.execute("PRAGMA cache_size=-8000")
            cursor.execute("PRAGMA journal_size_limit=16777216")
        finally:
            cursor.close()


class CostSupplement(SQLModel, table=True):  # type: ignore[call-arg]
    """每请求补充采集记录。

    与 ``ProviderStat`` 一一对应（按 ``umo + provider_id + created_at`` 近似关联），
    记录原生表没有的 cache 细分、原始 usage、归因注入量、发送者 user_id 等。
    """

    __tablename__ = "cost_supplements"
    # 热重载安全：插件重载时本模块被重新 import，CostSupplement 类会再次定义，
    # DeclarativeMeta 会尝试把同名 Table 二次注册进全局 SQLModel.metadata，抛
    # InvalidRequestError「Table ... is already defined」。extend_existing=True
    # 让重定义复用已注册的 Table（覆盖 columns/options），schema 不变时无副作用。
    __table_args__ = (
        Index("ix_cost_supplements_umo_created_at", "umo", text("created_at DESC")),
        Index("ix_cost_supplements_provider_created_at", "provider_id", text("created_at DESC")),
        {"extend_existing": True},
    )

    id: int | None = Field(default=None, primary_key=True)
    umo: str = Field(index=True)
    provider_id: str = Field(default="", index=True)
    provider_model: str | None = Field(default=None, index=True)
    conversation_id: str | None = Field(default=None, index=True)
    response_id: str | None = Field(default=None, index=True)
    # 用户请求 ID（一次用户消息触发的完整 pipeline；function-calling 多步 LLM 调用
    # 共享同一值）。由 on_llm_request_head 生成并挂到 event，on_llm_response 读回。
    # 用于 per_request 计费模式按 distinct request_id 计数。主表 ProviderStat 无此字段。
    request_id: str | None = Field(default=None, index=True)

    # token 三类（冗余存储，便于独立库查询，不必 JOIN 主库）
    token_input_other: int = Field(default=0)
    token_input_cached: int = Field(default=0)
    token_output: int = Field(default=0)

    # 原生 ProviderStat 没有的 cache 细分
    cache_creation: int | None = Field(default=None)
    cache_read: int | None = Field(default=None)

    # 原始 usage（provider 原生结构的序列化，供缓存诊断排查）
    raw_usage: dict[str, Any] | None = Field(default=None, sa_type=JSON)

    # 归因结果
    injection_total: int | None = Field(default=None)
    attribution: dict[str, Any] | None = Field(default=None, sa_type=JSON)

    # 发送者 user_id（从 AstrMessageEvent.get_sender_id 读取，用于按用户的
    # 局部阈值 override；ProviderStat 无此字段，存本表）。
    user_id: str | None = Field(default=None, index=True)

    # 固化的原始货币成本金额（按当时计费货币算出，展示时按当前汇率换算到主货币）。
    cost_amount: float | None = Field(default=None)
    # 固化的原始计费货币代码（如 "USD"/"CNY"；NULL=历史数据，回退主货币）。
    currency_symbol: str | None = Field(default=None)

    # 计费上下文（tiered_expr / per_tier 求值所需：service_tier、cc1h、白名单 header 等）。
    # 白名单提取，绝不采集 Authorization 等敏感头；旧记录为 NULL，求值时降级。
    billing_context: dict[str, Any] | None = Field(default=None, sa_type=JSON)
    # 表达式/阶梯求值命中的阶梯名（tier() 回填），供审计与调试；旧记录为 NULL。
    matched_tier: str | None = Field(default=None)
    # 分时定价命中的稳定 ID / 展示名；未命中或旧记录为 NULL。
    pricing_period_id: str | None = Field(default=None, index=True)
    pricing_period_name: str | None = Field(default=None)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=DateTime(timezone=False),
        index=True,
    )


class CacheEvent(SQLModel, table=True):  # type: ignore[call-arg]
    """缓存破坏诊断事件（落库，重载不丢）。

    由 ``CacheDiagMixin.run_cache_diag`` 在检测到上下文重置 / system prompt 变更 /
    工具变更 / 顺序漂移 时写入。
    """

    __tablename__ = "cache_events"
    # 热重载安全（同 CostSupplement）。
    __table_args__ = (
        Index("ix_cache_events_umo_created_at", "umo", text("created_at DESC")),
        Index("ix_cache_events_type_created_at", "type", text("created_at DESC")),
        {"extend_existing": True},
    )

    id: int | None = Field(default=None, primary_key=True)
    umo: str = Field(index=True)
    type: str = Field(index=True)
    severity: str = Field(default="medium")
    detail: str = Field(default="")
    # 上一轮 / 本轮裁剪后的上下文签名（history_len / system_hash / tools_hash /
    # contexts_count；order_drift 的 after 额外含 first_diverge_at）。供前端做
    # 结构化前后对比展示（替代仅一句 detail 文案）。
    before: dict[str, Any] | None = Field(default=None, sa_type=JSON)
    after: dict[str, Any] | None = Field(default=None, sa_type=JSON)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=DateTime(timezone=False),
        index=True,
    )


class StoreMixin:
    """补充表持久化与复用 ``Preference`` 的 Mixin。"""

    # 由 ``Main`` 宿主提供（Mixin 不定义 ``__init__``）。
    context: Any

    # 独立 sqlite engine / session maker；延迟初始化（首次 init_store 时创建）。
    # 作为类属性提供默认值，实例首次赋值后变为实例属性，多实例互不干扰。
    _engine: Any = None
    _session_maker: Any = None

    def get_data_dir(self) -> Path:
        """返回本插件的数据目录（``data/plugin_data/astrbot_plugin_cost_control``）。"""
        return StarTools.get_data_dir(PLUGIN_NAME)

    async def init_store(self) -> None:
        """初始化独立 sqlite：创建 engine + 建补充表（仅建本表，不污染全局 metadata）。

        对已存在的旧库调用一次幂等 ``ALTER TABLE`` 迁移，补充缺失列与索引
        （SQLAlchemy ``create_all(checkfirst=True)`` 只建不存在的表，不加列；
        新增字段需要手工 ALTER 才能补齐）。失败向调用方报告，后续调用可重试。
        """
        lock = getattr(self, "_store_init_lock", None)
        if lock is None:
            lock = self._store_init_lock = asyncio.Lock()
        async with lock:
            if getattr(self, "_store_closed", False):
                raise RuntimeError("cost_control store has been closed")
            if self._session_maker is not None:
                return
            await self._initialize_store()

    async def close_store(self) -> None:
        """卸载时关闭连接池，并阻止滞后的异步回调重新打开存储。"""
        lock = getattr(self, "_store_init_lock", None)
        if lock is None:
            lock = self._store_init_lock = asyncio.Lock()
        async with lock:
            self._store_closed = True
            engine = self._engine
            self._engine = None
            self._session_maker = None
            if engine is not None:
                await engine.dispose()

    async def _initialize_store(self) -> None:
        """在初始化锁内建表；完成前不向并发查询暴露 session maker。"""
        data_dir = self.get_data_dir()
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = data_dir / "supplement.db"
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_path}",
            echo=False,
            future=True,
            pool_size=5,
            max_overflow=10,
            connect_args={"timeout": 30, "check_same_thread": False},
            json_serializer=lambda obj: json.dumps(
                obj, ensure_ascii=False, separators=(",", ":"), default=str
            ),
        )
        _register_sqlite_pragmas(engine)
        try:
            # 仅创建本插件自有表，避免把 astrbot 全局 SQLModel.metadata 的其它表
            # 一并建进独立库。
            async with engine.begin() as conn:
                await conn.run_sync(
                    lambda sync_conn: SQLModel.metadata.create_all(
                        sync_conn,
                        tables=[
                            CostSupplement.__table__,  # type: ignore[attr-defined]
                            CacheEvent.__table__,  # type: ignore[attr-defined]
                        ],
                        checkfirst=True,
                    )
                )
                # 幂等迁移：补齐新加的列与索引（旧库只有旧 schema 时必要）。
                await self._migrate_supplement_columns(conn)
                cache_columns = {
                    row[1]
                    for row in (await conn.execute(text("PRAGMA table_info(cache_events)"))).all()
                }
                # 缓存诊断前后快照是后增字段，旧表也需要迁移才能继续读写。
                for column in ("before", "after"):
                    if column not in cache_columns:
                        await conn.execute(
                            text(f'ALTER TABLE cache_events ADD COLUMN "{column}" TEXT')
                        )
                await self._ensure_composite_indexes(conn)
        except BaseException:
            await engine.dispose()
            raise
        self._engine = engine
        self._session_maker = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )

    async def _migrate_supplement_columns(self, conn: Any) -> None:
        """幂等迁移：检查 ``cost_supplements`` 实际列，缺则 ``ALTER TABLE ADD COLUMN``。

        当前迁移项：
        - ``user_id TEXT``（按用户 override 需要；索引由后续 ``CREATE INDEX IF NOT EXISTS`` 兜底）
        - ``request_id TEXT``（per_request 计费按 distinct request_id 计数；索引兜底）

        迁移失败向初始化调用方报告，避免发布缺列的数据库会话。
        """
        try:
            res = await conn.execute(text("PRAGMA table_info(cost_supplements)"))
            cols = {row[1] for row in res.fetchall()}
            if "user_id" not in cols:
                await conn.execute(text("ALTER TABLE cost_supplements ADD COLUMN user_id TEXT"))
            if "request_id" not in cols:
                await conn.execute(text("ALTER TABLE cost_supplements ADD COLUMN request_id TEXT"))
            if "cost_amount" not in cols:
                await conn.execute(text("ALTER TABLE cost_supplements ADD COLUMN cost_amount REAL"))
            if "currency_symbol" not in cols:
                await conn.execute(
                    text("ALTER TABLE cost_supplements ADD COLUMN currency_symbol TEXT")
                )
            if "billing_context" not in cols:
                await conn.execute(
                    text("ALTER TABLE cost_supplements ADD COLUMN billing_context TEXT")
                )
            if "matched_tier" not in cols:
                await conn.execute(
                    text("ALTER TABLE cost_supplements ADD COLUMN matched_tier TEXT")
                )
            if "pricing_period_id" not in cols:
                await conn.execute(
                    text("ALTER TABLE cost_supplements ADD COLUMN pricing_period_id TEXT")
                )
            if "pricing_period_name" not in cols:
                await conn.execute(
                    text("ALTER TABLE cost_supplements ADD COLUMN pricing_period_name TEXT")
                )
            # 索引（IF NOT EXISTS 在 SQLite 3.8+ 可用）
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_cost_supplements_user_id "
                    "ON cost_supplements (user_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_cost_supplements_request_id "
                    "ON cost_supplements (request_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_cost_supplements_pricing_period_id "
                    "ON cost_supplements (pricing_period_id)"
                )
            )
        except Exception as e:
            # 缺列会使 ORM 的所有读写失败，不能把不完整 schema 当作初始化成功。
            logger.warning("[cost_control] 数据库迁移失败: %s", e)
            raise

    async def _ensure_composite_indexes(self, conn: Any) -> None:
        """幂等创建复合索引，消除 ``ORDER BY created_at DESC`` 的 TEMP B-TREE 排序。"""
        for ddl in _COMPOSITE_INDEX_DDL:
            await conn.execute(text(ddl))

    async def _ensure_session_maker(self) -> Any:
        if self._session_maker is None:
            await self.init_store()
        return self._session_maker

    async def save_supplement(self, record: dict[str, Any]) -> None:
        """保存一条补充采集记录。

        Args:
            record: ``SupplementMixin.collect_response`` 返回的记录 dict。
        """
        row = CostSupplement(
            umo=record.get("umo", "") or "",
            provider_id=record.get("provider_id", "") or "",
            provider_model=record.get("provider_model"),
            conversation_id=record.get("conversation_id"),
            response_id=record.get("response_id"),
            request_id=record.get("request_id"),
            token_input_other=int(record.get("token_input_other", 0) or 0),
            token_input_cached=int(record.get("token_input_cached", 0) or 0),
            token_output=int(record.get("token_output", 0) or 0),
            cache_creation=record.get("cache_creation"),
            cache_read=record.get("cache_read"),
            raw_usage=record.get("raw_usage"),
            injection_total=record.get("injection_total"),
            attribution=record.get("attribution"),
            user_id=record.get("user_id"),
            cost_amount=record.get("cost_amount"),
            currency_symbol=record.get("currency_symbol"),
            billing_context=record.get("billing_context"),
            matched_tier=record.get("matched_tier"),
            pricing_period_id=record.get("pricing_period_id"),
            pricing_period_name=record.get("pricing_period_name"),
            created_at=record.get("created_at") or datetime.now(UTC),
        )
        maker = await self._ensure_session_maker()
        async with maker() as session:
            session.add(row)
            await session.commit()

    async def query_supplements(
        self,
        *,
        umo: str | None = None,
        provider_id: str | None = None,
        provider_model: str | None = None,
        user_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = 100,
        order_by: str = "created_at",
        order_dir: str = "desc",
    ) -> list[CostSupplement]:
        """按条件查询补充记录（失败返回空列表，不抛异常）。

        Args:
            order_by: 排序列，白名单 ``created_at`` / ``token_input_other`` /
                ``token_output`` / ``umo``，其余回退 ``created_at``。
            order_dir: ``"desc"``（默认，最新优先）或 ``"asc"``。
        """
        _ORDER_WHITELIST = (
            "created_at",
            "token_input_other",
            "token_output",
            "umo",
        )
        col_name = order_by if order_by in _ORDER_WHITELIST else "created_at"
        col = getattr(CostSupplement, col_name)
        order_col = col.desc() if (order_dir or "desc").lower() != "asc" else col.asc()
        stmt = select(CostSupplement)
        if umo:
            stmt = stmt.where(CostSupplement.umo == umo)
        if provider_id:
            stmt = stmt.where(CostSupplement.provider_id == provider_id)
        if provider_model:
            stmt = stmt.where(CostSupplement.provider_model == provider_model)
        if user_id:
            stmt = stmt.where(CostSupplement.user_id == user_id)
        if start:
            stmt = stmt.where(CostSupplement.created_at >= start)
        if end:
            stmt = stmt.where(CostSupplement.created_at <= end)
        stmt = stmt.order_by(order_col).limit(limit)  # type: ignore[call-overload]
        try:
            maker = await self._ensure_session_maker()
            async with maker() as session:
                result = await session.execute(stmt)
                return list(result.scalars().all())
        except Exception as e:
            logger.warning("[cost_control] query_supplements 失败: %s", e)
            return []

    async def sum_supplement_tokens(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> tuple[int, int, int]:
        """按窗口 SQL 聚合补充表三类 token 总量，返回 (input_other, input_cached, output)。

        供缓存诊断等需要**窗口全量**语义的统计使用——避免「取最近 N 条再求和」
        把窗口总量截断成样本总量。失败返回 (0, 0, 0)。
        """
        try:
            from sqlalchemy import func

            maker = await self._ensure_session_maker()
            async with maker() as session:
                stmt = select(
                    func.coalesce(func.sum(CostSupplement.token_input_other), 0),
                    func.coalesce(func.sum(CostSupplement.token_input_cached), 0),
                    func.coalesce(func.sum(CostSupplement.token_output), 0),
                )
                if start:
                    stmt = stmt.where(CostSupplement.created_at >= start)
                if end:
                    stmt = stmt.where(CostSupplement.created_at <= end)
                row = (await session.execute(stmt)).first()
                if not row:
                    return (0, 0, 0)
                return (int(row[0] or 0), int(row[1] or 0), int(row[2] or 0))
        except Exception as e:
            logger.warning("[cost_control] sum_supplement_tokens 失败: %s", e)
            return (0, 0, 0)

    async def query_user_token_total(
        self,
        user_id: str,
        start: datetime,
    ) -> int:
        """按 user_id 聚合自 ``start`` 以来的 token 三类总和（纯 SQL，失败返回 0）。

        用于按用户 override 的实时 used 计算（ProviderStat 无 user_id，必须查补充表）。
        """
        try:
            from sqlalchemy import func

            maker = await self._ensure_session_maker()
            async with maker() as session:
                stmt = select(
                    func.coalesce(func.sum(CostSupplement.token_input_other), 0),
                    func.coalesce(func.sum(CostSupplement.token_input_cached), 0),
                    func.coalesce(func.sum(CostSupplement.token_output), 0),
                ).where(CostSupplement.user_id == user_id)
                if start:
                    stmt = stmt.where(CostSupplement.created_at >= start)
                row = (await session.execute(stmt)).first()
                if not row:
                    return 0
                return int(row[0] or 0) + int(row[1] or 0) + int(row[2] or 0)
        except Exception as e:
            logger.warning("[cost_control] query_user_token_total 失败: %s", e)
            return 0

    async def query_user_token_totals(
        self,
        start: datetime,
        *,
        limit: int = 500,
    ) -> list[tuple[str, int]]:
        """按 user_id 聚合自 ``start`` 以来的 token 三类总和（降序，供诊断报告）。

        忽略 user_id 为空的行（无法归属到具体用户）。失败返回空列表。
        """
        try:
            from sqlalchemy import func

            maker = await self._ensure_session_maker()
            async with maker() as session:
                total = func.coalesce(
                    func.sum(
                        CostSupplement.token_input_other
                        + CostSupplement.token_input_cached
                        + CostSupplement.token_output
                    ),
                    0,
                )
                stmt = (
                    select(CostSupplement.user_id, total)
                    .where(CostSupplement.user_id.is_not(None))
                    .where(CostSupplement.user_id != "")
                    .group_by(CostSupplement.user_id)
                    .order_by(total.desc(), CostSupplement.user_id.asc())
                    .limit(limit)
                )
                if start:
                    stmt = stmt.where(CostSupplement.created_at >= start)
                rows = (await session.execute(stmt)).all()
                return [(str(r[0]), int(r[1] or 0)) for r in rows]
        except Exception as e:
            logger.warning("[cost_control] query_user_token_totals 失败: %s", e)
            return []

    async def query_user_cost_total(
        self,
        user_id: str,
        start: datetime,
        pricing: dict[str, Any],
        main_cur: str = "USD",
        rates: dict[str, float] | None = None,
    ) -> float:
        """按 user_id 聚合自 ``start`` 以来的花费，换算到 ``main_cur``（主货币口径）。

        逐行按 (provider_id, model) 解析定价规则，取**原始计费货币**金额后经汇率
        换算到 ``main_cur`` 累加：

        - per_token / per_turn / per_tier / tiered_expr：逐行算后换算求和。
        - per_request：按 provider 聚合 distinct ``request_id`` 数 × price（**精确**，
          supplement 表有 request_id；主表路径无此字段只能近似），再换算到主货币。
          request_id 为 NULL 的行无法归属，跳过。
        """
        try:
            from .cost import (
                TieredExprEvaluationError,
                compute_cost_with_currency,
                resolve_effective_pricing,
            )
            from .exchange_rates import convert as _convert

            _rates = rates if rates else {}
            maker = await self._ensure_session_maker()
            async with maker() as session:
                stmt = select(CostSupplement).where(CostSupplement.user_id == user_id)
                if start:
                    stmt = stmt.where(CostSupplement.created_at >= start)
                result = await session.execute(stmt)
                rows = list(result.scalars().all())

            total = 0.0
            # per_request：同一 (provider, request_id) 只计一次，以最早 LLM 调用时刻定价。
            req_charges: dict[tuple[str, str], tuple[float, str]] = {}
            rows.sort(key=lambda item: str(getattr(item, "created_at", None) or ""))
            for r in rows:
                try:
                    provider_id = getattr(r, "provider_id", "") or None
                    model = getattr(r, "provider_model", None)
                    created_at = getattr(r, "created_at", None)
                    rule = resolve_effective_pricing(provider_id, model, pricing, created_at)
                    frozen_cost = getattr(r, "cost_amount", None)
                    if frozen_cost is not None and (rule or {}).get("mode") != "per_request":
                        total += _convert(
                            float(frozen_cost),
                            str(getattr(r, "currency_symbol", None) or "USD"),
                            main_cur,
                            _rates,
                        )
                        continue
                    if rule is None:
                        continue
                    cur = str(rule.get("currency", "USD") or "USD").strip().upper() or "USD"
                    mode = rule.get("mode", "per_token")
                    if mode in ("per_token", "per_tier", "tiered_expr"):
                        # per_tier / tiered_expr 同由 compute_cost_with_currency 支持；
                        # usage 带 billing_context（service_tier 等）与 created_at（时间函数）。
                        raw, _cur = compute_cost_with_currency(
                            {
                                "token_input_other": int(getattr(r, "token_input_other", 0) or 0),
                                "token_input_cached": int(getattr(r, "token_input_cached", 0) or 0),
                                "token_output": int(getattr(r, "token_output", 0) or 0),
                                "cache_creation": getattr(r, "cache_creation", None),
                                "billing_context": getattr(r, "billing_context", None),
                                "created_at": getattr(r, "created_at", None),
                            },
                            provider_id,
                            model,
                            pricing,
                        )
                        total += _convert(raw, _cur, main_cur, _rates)
                    elif mode == "per_turn":
                        raw = float(rule.get("price", 0.0) or 0.0)
                        total += _convert(raw, cur, main_cur, _rates)
                    elif mode == "per_request":
                        pid = provider_id or ""
                        rid = getattr(r, "request_id", None)
                        if rid:
                            req_charges.setdefault(
                                (pid, str(rid)),
                                (float(rule.get("price", 0.0) or 0.0), cur),
                            )
                except TieredExprEvaluationError:
                    raise
                except Exception:
                    continue

            for price, cur in req_charges.values():
                total += _convert(price, cur, main_cur, _rates)
            return round(total, 6)
        except TieredExprEvaluationError:
            raise
        except Exception as e:
            logger.warning("[cost_control] query_user_cost_total 失败: %s", e)
            return 0.0

    async def cleanup_old_supplements(self, before: datetime) -> int:
        """删除 ``created_at`` 早于 before 的补充记录与缓存事件，返回删除条数（失败返回 0）。"""
        try:
            maker = await self._ensure_session_maker()
            async with maker() as session:
                n = 0
                r1 = await session.execute(
                    delete(CostSupplement).where(CostSupplement.created_at < before)  # type: ignore[arg-type]
                )
                n += int(r1.rowcount or 0)
                r2 = await session.execute(
                    delete(CacheEvent).where(CacheEvent.created_at < before)  # type: ignore[arg-type]
                )
                n += int(r2.rowcount or 0)
                await session.commit()
                return n
        except Exception as e:
            logger.warning("[cost_control] cleanup_old_supplements 失败: %s", e)
            return 0

    async def delete_supplements_by_provider(self, provider_id: str) -> int:
        """按精确 Provider ID 删除插件补充采集记录。

        与 :meth:`UsageQueryMixin.delete_usage_by_provider` 配套，用于删除已下线
        Provider 的完整历史用量。异常向上抛出，让调用方能够向用户报告失败。
        """
        pid = str(provider_id or "").strip()
        if not pid:
            return 0
        maker = await self._ensure_session_maker()
        async with maker() as session:
            result = await session.execute(
                delete(CostSupplement).where(CostSupplement.provider_id == pid)
            )
            await session.commit()
            return int(result.rowcount or 0)

    async def purge_module(self, module: str) -> int:
        """清空指定模块的全部数据（不可恢复），返回删除条数。

        Args:
            module: 模块标识，支持：

                - ``supplements`` — 补充采集记录（CostSupplement 表）
                - ``cache_events`` — 缓存破坏事件（CacheEvent 表）
                - ``usage_stats`` — 原生用量记录（ProviderStat 表）
                - ``ai_diag`` — AI 诊断缓存文件

        未知模块返回 0。
        """
        try:
            if module == "supplements":
                maker = await self._ensure_session_maker()
                async with maker() as session:
                    r = await session.execute(
                        delete(CostSupplement)  # type: ignore[arg-type]
                    )
                    await session.commit()
                    return int(r.rowcount or 0)
            elif module == "cache_events":
                maker = await self._ensure_session_maker()
                async with maker() as session:
                    r = await session.execute(
                        delete(CacheEvent)  # type: ignore[arg-type]
                    )
                    await session.commit()
                    return int(r.rowcount or 0)
            elif module == "usage_stats":
                # 清空 AstrBot 原生用量表（>=4.30 ChatRequestStat + 历史 ProviderStat）
                from sqlalchemy import delete as sa_delete

                from .usage_query import (
                    detect_available_stat_tables,
                    flush_chat_usage_writer,
                    resolve_stat_models,
                )

                chat_model, provider_model = resolve_stat_models()
                db = None
                get_db = getattr(self.context, "get_db", None)
                if callable(get_db):
                    db = get_db()
                    await flush_chat_usage_writer(db)
                    session_ctx = db.get_db()
                else:
                    session_maker = self.context.session_maker  # type: ignore[attr-defined]
                    session_ctx = session_maker()
                deleted = 0
                async with session_ctx as session:
                    has_chat, has_provider = await detect_available_stat_tables(
                        session,
                        chat_model=chat_model,
                        provider_model=provider_model,
                    )
                    if has_chat and chat_model is not None:
                        r = await session.execute(sa_delete(chat_model))
                        deleted += int(r.rowcount or 0)
                    if has_provider and provider_model is not None:
                        r = await session.execute(sa_delete(provider_model))
                        deleted += int(r.rowcount or 0)
                    await session.commit()
                    return deleted
            elif module == "ai_diag":
                import os

                # _diag_cache_path 由 AiDiagMixin 提供（MRO 组合后可用）
                path = getattr(self, "_diag_cache_path", lambda: None)()
                if path and os.path.exists(path):
                    os.remove(path)
                    return 1
                return 0
        except Exception as e:
            logger.warning("[cost_control] purge_module(%s) 失败: %s", module, e)
            return 0
        return 0

    async def backfill_cost_amounts(self, pricing: dict[str, Any]) -> int:
        """一次性回填 ``cost_amount IS NULL`` 的存量记录（幂等）。

        逐行按 ``(provider_id, provider_model)`` 解析定价规则，把**原始计费货币**
        金额固化为 ``cost_amount``、``currency_symbol``（定价条目 ``currency`` 字段，
        缺省 ``"USD"``）。失败行跳过（保持 NULL，展示时按主货币回退重算）。
        已有值的行不动。

        Args:
            pricing: :func:`get_pricing` 返回的 ``{"defaults", "user"}`` 结构。

        Returns:
            成功回填的行数（失败返回 0）。
        """
        try:
            from .cost import compute_cost_with_currency

            maker = await self._ensure_session_maker()
            async with maker() as session:
                # 仅取 cost_amount 为 NULL 的行
                stmt = select(CostSupplement).where(CostSupplement.cost_amount.is_(None))  # type: ignore[union-attr]
                result = await session.execute(stmt)
                rows = list(result.scalars().all())
                n = 0
                for r in rows:
                    try:
                        usage = {
                            "token_input_other": int(getattr(r, "token_input_other", 0) or 0),
                            "token_input_cached": int(getattr(r, "token_input_cached", 0) or 0),
                            "token_output": int(getattr(r, "token_output", 0) or 0),
                            "cache_creation": getattr(r, "cache_creation", None),
                            "billing_context": getattr(r, "billing_context", None),
                            "created_at": getattr(r, "created_at", None),
                        }
                        raw, cur = compute_cost_with_currency(
                            usage,
                            getattr(r, "provider_id", "") or None,
                            getattr(r, "provider_model", None),
                            pricing,
                        )
                        r.cost_amount = round(raw, 6)  # type: ignore[assignment]
                        r.currency_symbol = cur or "USD"  # type: ignore[assignment]
                        r.pricing_period_id = usage.pop("_pricing_period_id", None)  # type: ignore[assignment]
                        r.pricing_period_name = usage.pop("_pricing_period_name", None)  # type: ignore[assignment]
                        n += 1
                    except Exception:
                        continue
                await session.commit()
                return n
        except Exception as e:
            logger.warning("[cost_control] backfill_cost_amounts 失败: %s", e)
            return 0

    async def fix_mislabeled_cost_currency(self, pricing: dict[str, Any]) -> int:
        """一次性迁移：修正旧版 backfill 误标 USD 的历史行（幂等）。

        旧版 ``backfill_cost_amounts`` 用 :func:`compute_cost_value` 固化的金额是
        **原始计费货币**，却一律标 ``currency_symbol="USD"``。本迁移只修正
        ``currency_symbol`` 为定价条目的实际货币，**不动** ``cost_amount``（保持
        历史快照）。仅处理 ``cost_amount IS NOT NULL AND currency_symbol == "USD"``
        的行，避免覆盖已正确固化的数据。

        由 ``initialize`` 经 ``migrations`` 标记门控**只执行一次**：历史行的金额是
        当时定价的快照，若每次启动按当前定价重标符号，用户事后给 provider 加
        非 USD 定价会把真正的 USD 历史行改错（金额不动、符号变，口径错乱）。

        Args:
            pricing: :func:`get_pricing` 返回的 ``{"defaults", "user"}`` 结构。

        Returns:
            修正货币标记的行数（失败返回 0）。
        """
        try:
            from .cost import resolve_pricing

            maker = await self._ensure_session_maker()
            async with maker() as session:
                stmt = select(CostSupplement).where(
                    CostSupplement.cost_amount.is_not(None),  # type: ignore[union-attr]
                    CostSupplement.currency_symbol == "USD",  # type: ignore[union-attr]
                )
                result = await session.execute(stmt)
                rows = list(result.scalars().all())
                n = 0
                for r in rows:
                    try:
                        rule = resolve_pricing(
                            getattr(r, "provider_id", "") or None,
                            getattr(r, "provider_model", None),
                            pricing,
                        )
                        if rule is None:
                            continue
                        cur = str(rule.get("currency", "USD") or "USD").strip().upper() or "USD"
                        if cur != "USD":
                            r.currency_symbol = cur  # type: ignore[assignment]
                            n += 1
                    except Exception:
                        continue
                await session.commit()
                return n
        except Exception as e:
            logger.warning("[cost_control] fix_mislabeled_cost_currency 失败: %s", e)
            return 0

    async def save_cache_event(self, record: dict[str, Any]) -> None:
        """保存一条缓存诊断事件（``run_cache_diag`` 检测到破坏时调用）。"""
        event_type = str(record.get("type", "") or "")
        before_val, after_val, _ = compact_cache_event_blobs(
            event_type,
            record.get("before"),
            record.get("after"),
            max_blob_chars=MAX_CACHE_EVENT_BLOB_CHARS,
        )
        row = CacheEvent(
            umo=record.get("umo", "") or "",
            type=event_type,
            severity=str(record.get("severity", "medium") or "medium"),
            detail=str(record.get("detail", "") or ""),
            before=before_val,
            after=after_val,
            created_at=record.get("created_at") or datetime.now(UTC),
        )
        maker = await self._ensure_session_maker()
        async with maker() as session:
            session.add(row)
            await session.commit()

    async def query_cache_events(
        self,
        *,
        umo: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
    ) -> list[CacheEvent]:
        """查询缓存诊断事件（最新优先，失败返回空列表）。"""
        stmt = select(CacheEvent)
        if umo:
            stmt = stmt.where(CacheEvent.umo == umo)
        if event_type:
            stmt = stmt.where(CacheEvent.type == event_type)
        order_col = getattr(CacheEvent, "created_at").desc()
        stmt = stmt.order_by(order_col).limit(limit)  # type: ignore[call-overload]
        try:
            maker = await self._ensure_session_maker()
            async with maker() as session:
                result = await session.execute(stmt)
                return list(result.scalars().all())
        except Exception as e:
            logger.warning("[cost_control] query_cache_events 失败: %s", e)
            return []

    async def compact_legacy_cache_events(
        self,
        max_age_days: int | None = None,
        max_blob_chars: int = MAX_CACHE_EVENT_BLOB_CHARS,
        *,
        batch_size: int = 200,
        max_rows: int | None = None,
        run_analyze: bool = True,
        run_vacuum: bool = False,
    ) -> dict[str, Any]:
        """安全、幂等、分批压缩历史 ``cache_events`` 超大 ``before``/``after`` 载荷并裁剪过期行。

        专为维护窗口或定时任务设计，绝不在启动期自动阻塞数分钟：
        1. 若 ``max_age_days > 0``，删除早于保留期的旧事件；
        2. 按 ``batch_size`` 分批扫描 ``LENGTH(CAST(before/after AS BLOB)) > max_blob_chars``
           的历史行（已压缩行直接跳过，重跑完全幂等），将超大工具表 / 未裁剪
           ``system_diff`` 转为 ``<= max_blob_chars`` 的紧凑结构化差异摘要；
        3. 可选执行 ``ANALYZE``（更新 ``sqlite_stat1`` 供复合索引查询规划）及显式
           ``run_vacuum=True`` 时的非事务 ``VACUUM`` + ``wal_checkpoint(TRUNCATE)``。

        Returns:
            包含 ``deleted`` / ``compacted`` / ``scanned`` / ``bytes_before`` /
            ``bytes_after`` / ``bytes_saved`` / ``analyzed`` / ``vacuumed`` / ``has_more``
            的统计 dict。
        """
        limit = max(128, int(max_blob_chars or MAX_CACHE_EVENT_BLOB_CHARS))
        batch = max(1, int(batch_size or 200))
        row_cap = int(max_rows) if max_rows is not None and int(max_rows) > 0 else None

        deleted = 0
        compacted = 0
        scanned = 0
        bytes_before = 0
        bytes_after = 0
        analyzed = False
        vacuumed = False
        has_more = False

        maker = await self._ensure_session_maker()

        # 1. 可选保留期裁剪
        if max_age_days is not None and int(max_age_days) > 0:
            cutoff = datetime.now(UTC) - timedelta(days=int(max_age_days))
            async with maker() as session:
                res = await session.execute(
                    delete(CacheEvent).where(CacheEvent.created_at < cutoff)  # type: ignore[arg-type]
                )
                deleted = int(res.rowcount or 0)
                await session.commit()

        # 2. 分批压缩超大 before/after 载荷（严格按 id 递增游标，绝不死循环）
        select_oversized_sql = text(
            "SELECT id, type, before, after FROM cache_events "
            "WHERE id > :last_id AND ("
            "  (before IS NOT NULL AND LENGTH(CAST(before AS BLOB)) > :limit) "
            "  OR (after IS NOT NULL AND LENGTH(CAST(after AS BLOB)) > :limit)"
            ") ORDER BY id ASC LIMIT :take"
        )
        update_sql = text(
            "UPDATE cache_events SET before = :before, after = :after WHERE id = :id"
        )
        last_id = 0
        while row_cap is None or scanned < row_cap:
            take = batch if row_cap is None else min(batch, row_cap - scanned)
            if take <= 0:
                break
            async with maker() as session:
                rows = (
                    await session.execute(
                        select_oversized_sql,
                        {"last_id": last_id, "limit": limit, "take": take},
                    )
                ).all()
                if not rows:
                    break
                updates: list[dict[str, Any]] = []
                for row_id, row_type, raw_before, raw_after in rows:
                    last_id = int(row_id)
                    scanned += 1
                    b_len = (
                        len(raw_before.encode("utf-8", errors="ignore"))
                        if isinstance(raw_before, str)
                        else len(raw_before or b"")
                    )
                    a_len = (
                        len(raw_after.encode("utf-8", errors="ignore"))
                        if isinstance(raw_after, str)
                        else len(raw_after or b"")
                    )
                    new_b, new_a, changed = compact_cache_event_blobs(
                        str(row_type or ""),
                        raw_before,
                        raw_after,
                        max_blob_chars=limit,
                    )
                    ser_b = (
                        json.dumps(new_b, ensure_ascii=False, separators=(",", ":"), default=str)
                        if new_b is not None
                        else None
                    )
                    ser_a = (
                        json.dumps(new_a, ensure_ascii=False, separators=(",", ":"), default=str)
                        if new_a is not None
                        else None
                    )
                    after_len = (
                        len(ser_b.encode("utf-8", errors="ignore")) if ser_b is not None else 0
                    ) + (
                        len(ser_a.encode("utf-8", errors="ignore")) if ser_a is not None else 0
                    )
                    if changed or after_len < (b_len + a_len):
                        updates.append({"id": last_id, "before": ser_b, "after": ser_a})
                        compacted += 1
                        bytes_before += b_len + a_len
                        bytes_after += after_len
                if updates:
                    await session.execute(update_sql, updates)
                await session.commit()
            await asyncio.sleep(0)

        if row_cap is not None and scanned >= row_cap:
            async with maker() as session:
                probe = (
                    await session.execute(
                        select_oversized_sql,
                        {"last_id": last_id, "limit": limit, "take": 1},
                    )
                ).first()
                has_more = probe is not None

        # 3. 更新 SQLite 统计信息（populate sqlite_stat1）
        if run_analyze:
            try:
                async with maker() as session:
                    await session.execute(text("ANALYZE"))
                    await session.commit()
                analyzed = True
            except Exception as e:
                logger.warning("[cost_control] ANALYZE 执行失败: %s", e)

        # 4. 可选维护期 VACUUM（必须在非事务 AUTOCOMMIT 连接上执行）
        if run_vacuum and self._engine is not None:
            try:
                async with self._engine.connect() as raw_conn:
                    auto_conn = await raw_conn.execution_options(isolation_level="AUTOCOMMIT")
                    await auto_conn.execute(text("VACUUM"))
                    try:
                        await auto_conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
                    except Exception:
                        pass
                vacuumed = True
            except Exception as e:
                logger.warning("[cost_control] VACUUM 执行失败: %s", e)

        return {
            "deleted": deleted,
            "compacted": compacted,
            "scanned": scanned,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "bytes_saved": max(0, bytes_before - bytes_after),
            "analyzed": analyzed,
            "vacuumed": vacuumed,
            "has_more": has_more,
        }

    # ===== Preference 封装（复用 AstrBot 主库，存告警冷却 / 计数等跨会话状态） =====

    async def get_pref(
        self,
        scope: str,
        scope_id: str,
        key: str,
        default: Any = None,
    ) -> Any:
        """读取一条 Preference（value 是 dict）。找不到或出错返回 default。"""
        try:
            db = self.context.get_db()
            prefs = await db.get_preferences(scope, scope_id, key)
            if prefs:
                value = prefs[0].value
                return value if value is not None else default
        except Exception:
            pass
        return default

    async def set_pref(
        self,
        scope: str,
        scope_id: str,
        key: str,
        value: dict[str, Any],
    ) -> None:
        """写入 / 更新一条 Preference。失败静默（不崩插件）。"""
        try:
            db = self.context.get_db()
            await db.insert_preference_or_update(scope, scope_id, key, value)
        except Exception:
            pass
