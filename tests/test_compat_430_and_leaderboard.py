"""AstrBot >=4.30 ``ChatRequestStat`` 双表兼容与按插件成本/缓存命中排行榜单测。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot.core.db.po import ChatRequestStat, ProviderStat
from quart import Quart
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel, select

from cost_control.ai_diag import AiDiagMixin
from cost_control.analytics import AnalyticsMixin
from cost_control.commands import CommandsMixin
from cost_control.store import StoreMixin
from cost_control.usage_query import (
    CORE_PLUGIN_ID,
    UsageQueryMixin,
    build_plugin_leaderboard_rows,
    normalize_plugin_id,
)
from cost_control.web_api import WebApiMixin


async def _make_db(tables: list):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda c: SQLModel.metadata.create_all(c, tables=tables, checkfirst=True)
        )
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, maker


def _pricing() -> dict:
    return {
        "defaults": {},
        "user": {
            "p_main": {
                "mode": "per_token",
                "input": 2.0,
                "input_cached": 0.2,
                "output": 10.0,
            },
            "p_bg": {
                "mode": "per_token",
                "input": 1.0,
                "input_cached": 0.1,
                "output": 5.0,
            },
        },
    }


def test_normalize_plugin_id_maps_empty_to_core():
    assert normalize_plugin_id(None) == CORE_PLUGIN_ID
    assert normalize_plugin_id("") == CORE_PLUGIN_ID
    assert normalize_plugin_id("   ") == CORE_PLUGIN_ID
    assert normalize_plugin_id("astrbot_plugin_foo") == "astrbot_plugin_foo"


def test_build_plugin_leaderboard_rows_sorts_and_computes_hit_rate_and_shares():
    pricing = _pricing()
    rows = [
        {
            "plugin_id": None,
            "provider_id": "p_main",
            "provider_model": "m1",
            "token_input_other": 200_000,
            "token_input_cached": 800_000,
            "token_output": 10_000,
            "count": 10,
            "error_count": 0,
        },
        {
            "plugin_id": "plugin_heavy_out",
            "provider_id": "p_bg",
            "provider_model": "m2",
            "token_input_other": 500_000,
            "token_input_cached": 0,
            "token_output": 500_000,
            "count": 20,
            "error_count": 3,
        },
    ]
    board = build_plugin_leaderboard_rows(rows, pricing, main_cur="USD")
    assert [b["plugin_id"] for b in board] == ["plugin_heavy_out", "<core>"]

    heavy = board[0]
    assert heavy["count"] == 20
    assert heavy["error_count"] == 3
    assert heavy["cache_hit_rate"] == 0.0
    # 0.5M * $1 + 0.5M * $5 = $3.0
    assert heavy["cost"] == pytest.approx(3.0)

    core = board[1]
    assert core["count"] == 10
    assert core["cache_hit_rate"] == 80.0
    # 0.2M * $2 + 0.8M * $0.2 + 0.01M * $10 = $0.4 + $0.16 + $0.1 = $0.66
    assert core["cost"] == pytest.approx(0.66)
    assert core["pct"] + heavy["pct"] == pytest.approx(100.0, abs=0.2)
    assert core["cost_pct"] + heavy["cost_pct"] == pytest.approx(100.0, abs=0.2)


async def test_dual_table_union_queries_combine_chat_request_stats_and_legacy_provider_stats():
    """升级后数据库同时存在历史 ProviderStat 与新 ChatRequestStat：统一查询零重复不丢历史。"""
    engine, maker = await _make_db([ChatRequestStat.__table__, ProviderStat.__table__])
    try:
        t_old = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
        t_new = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
        async with maker() as session:
            session.add_all(
                [
                    # 历史 ProviderStat（无 plugin_id → 归入 <core>）
                    ProviderStat(
                        created_at=t_old,
                        umo="sess:1",
                        provider_id="p_main",
                        provider_model="m1",
                        token_input_other=100_000,
                        token_input_cached=300_000,
                        token_output=20_000,
                    ),
                    # AstrBot >=4.30 核心请求
                    ChatRequestStat(
                        created_at=t_new,
                        provider_id="p_main",
                        provider_model="m1",
                        umo="sess:1",
                        conversation_id="c1",
                        plugin_id=None,
                        status="completed",
                        token_input_other=100_000,
                        token_input_cached=500_000,
                        token_output=30_000,
                        duration=1.5,
                        time_to_first_token=0.4,
                    ),
                    # AstrBot >=4.30 后台插件请求（umo 为 NULL）
                    ChatRequestStat(
                        created_at=t_new,
                        provider_id="p_bg",
                        provider_model="m2",
                        umo=None,
                        conversation_id=None,
                        plugin_id="astrbot_plugin_memory_companion",
                        status="completed",
                        token_input_other=500_000,
                        token_input_cached=0,
                        token_output=400_000,
                        duration=4.0,
                        time_to_first_token=1.2,
                    ),
                    # AstrBot >=4.30 失败请求（token 列全 NULL，不得引发 SQL 错误）
                    ChatRequestStat(
                        created_at=t_new,
                        provider_id="p_bg",
                        provider_model="m2",
                        umo=None,
                        conversation_id=None,
                        plugin_id="astrbot_plugin_memory_companion",
                        status="error",
                        token_input_other=None,
                        token_input_cached=None,
                        token_output=None,
                        duration=0.3,
                        time_to_first_token=None,
                    ),
                ]
            )
            await session.commit()

        q = UsageQueryMixin()
        q.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))

        # 1. 全局聚合跨双表合并
        total = await q.query_usage(start=datetime(2026, 12, 1, tzinfo=UTC))
        assert total == {
            "token_input_other": 700_000,
            "token_input_cached": 800_000,
            "token_output": 450_000,
            "count": 4,
        }

        # 2. 按 plugin_id 筛选
        mem_usage = await q.query_usage(plugin_id="astrbot_plugin_memory_companion")
        assert mem_usage["count"] == 2
        assert mem_usage["token_output"] == 400_000
        core_usage = await q.query_usage(plugin_id=CORE_PLUGIN_ID)
        assert core_usage["count"] == 2
        assert core_usage["token_input_cached"] == 800_000

        # 3. 时序分桶跨双表覆盖两日
        series = await q.query_usage_timeseries(start=datetime(2026, 12, 1, tzinfo=UTC))
        assert [s["bucket"] for s in series] == ["2026-12-05", "2026-12-10"]
        assert series[0]["count"] == 1
        assert series[1]["count"] == 3

        # 4. 明细记录按 created_at DESC 合并返回
        recs = await q.query_records(limit=10)
        assert len(recs) == 4
        assert recs[-1].created_at.strftime("%Y-%m-%d") == "2026-12-05"

        # 5. 插件排行榜：memory_companion 0% 缓存高输出排第一，<core> 80% 缓存排第二
        board = await q.query_plugin_leaderboard(_pricing(), start=datetime(2026, 12, 1, tzinfo=UTC))
        assert [item["plugin_id"] for item in board] == [
            "astrbot_plugin_memory_companion",
            "<core>",
        ]
        assert board[0]["count"] == 2
        assert board[0]["error_count"] == 1
        assert board[0]["cache_hit_rate"] == 0.0
        assert board[0]["cost"] == pytest.approx(2.5)  # 0.5M*1 + 0.4M*5
        assert board[1]["count"] == 2
        assert board[1]["cache_hit_rate"] == 80.0  # 800k / (200k + 800k)

        # 6. 按 Provider 删除同步清理两张表
        deleted = await q.delete_usage_by_provider("p_main")
        assert deleted == 2
        async with maker() as session:
            rem_chat = list((await session.execute(select(ChatRequestStat))).scalars().all())
            rem_prov = list((await session.execute(select(ProviderStat))).scalars().all())
        assert len(rem_prov) == 0
        assert all(r.provider_id == "p_bg" for r in rem_chat)
    finally:
        await engine.dispose()


async def test_chat_request_stat_only_db_works_without_provider_stats_table():
    """仅存在 chat_request_stats 表时查询与删除均正常工作。"""
    engine, maker = await _make_db([ChatRequestStat.__table__])
    try:
        async with maker() as session:
            session.add(
                ChatRequestStat(
                    created_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
                    provider_id="p_main",
                    provider_model="m1",
                    umo="u1",
                    conversation_id="c1",
                    plugin_id="plugin_a",
                    status="completed",
                    token_input_other=500,
                    token_input_cached=500,
                    token_output=100,
                    duration=1.0,
                )
            )
            await session.commit()

        q = UsageQueryMixin()
        q.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))
        usage = await q.query_usage()
        assert usage == {
            "token_input_other": 500,
            "token_input_cached": 500,
            "token_output": 100,
            "count": 1,
        }
        board = await q.query_plugin_leaderboard(_pricing())
        assert len(board) == 1
        assert board[0]["plugin_id"] == "plugin_a"
        assert board[0]["cache_hit_rate"] == 50.0
    finally:
        await engine.dispose()


async def test_legacy_provider_stat_fallback_when_chat_request_stat_model_absent(monkeypatch):
    """AstrBot <4.30（无 ChatRequestStat 模型）平滑回退到 ProviderStat，插件排行归入 <core>。"""
    import cost_control.usage_query as uq_mod

    engine, maker = await _make_db([ProviderStat.__table__])
    try:
        async with maker() as session:
            session.add(
                ProviderStat(
                    created_at=datetime(2026, 12, 1, 8, 0, tzinfo=UTC),
                    umo="u1",
                    provider_id="p_main",
                    provider_model="m1",
                    token_input_other=1_000_000,
                    token_input_cached=0,
                    token_output=0,
                )
            )
            await session.commit()

        monkeypatch.setattr(uq_mod, "resolve_stat_models", lambda: (None, ProviderStat))
        q = UsageQueryMixin()
        q.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))
        usage = await q.query_usage()
        assert usage["count"] == 1
        assert usage["token_input_other"] == 1_000_000
        board = await q.query_plugin_leaderboard(_pricing())
        assert len(board) == 1
        assert board[0]["plugin_id"] == "<core>"
        assert board[0]["cost"] == pytest.approx(2.0)
    finally:
        await engine.dispose()


async def test_purge_module_usage_stats_clears_both_tables_and_flushes_writer():
    """StoreMixin.purge_module('usage_stats') 清空双表并在删除前刷盘 chat_usage_writer。"""
    engine, maker = await _make_db([ChatRequestStat.__table__, ProviderStat.__table__])
    flushed = False

    async def _flush():
        nonlocal flushed
        flushed = True

    try:
        async with maker() as session:
            session.add_all(
                [
                    ChatRequestStat(
                        created_at=datetime.now(UTC),
                        provider_id="p1",
                        provider_model="m1",
                        status="completed",
                        duration=0.5,
                    ),
                    ProviderStat(umo="u1", provider_id="p1", provider_model="m1"),
                ]
            )
            await session.commit()

        store = StoreMixin()
        store.context = SimpleNamespace(
            get_db=lambda: SimpleNamespace(
                get_db=maker,
                chat_usage_writer=SimpleNamespace(flush=_flush),
            )
        )
        deleted = await store.purge_module("usage_stats")
        assert flushed is True
        assert deleted == 2
        async with maker() as session:
            assert (await session.execute(select(ChatRequestStat))).scalars().all() == []
            assert (await session.execute(select(ProviderStat))).scalars().all() == []
    finally:
        await engine.dispose()


async def test_plugin_leaderboard_supports_nonlinear_tiered_expr_and_schedules():
    """插件排行榜对非线性 tiered_expr 按单次调用展开计费，保留准确 plugin_id 归属。"""
    engine, maker = await _make_db([ChatRequestStat.__table__])
    try:
        t1 = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)
        async with maker() as session:
            session.add_all(
                [
                    ChatRequestStat(
                        created_at=t1,
                        provider_id="expr",
                        provider_model="m",
                        plugin_id="plug_small",
                        status="completed",
                        token_input_other=60,
                        token_input_cached=0,
                        token_output=0,
                        duration=0.5,
                    ),
                    ChatRequestStat(
                        created_at=t1,
                        provider_id="expr",
                        provider_model="m",
                        plugin_id="plug_small",
                        status="completed",
                        token_input_other=60,
                        token_input_cached=0,
                        token_output=0,
                        duration=0.5,
                    ),
                    ChatRequestStat(
                        created_at=t1,
                        provider_id="expr",
                        provider_model="m",
                        plugin_id="plug_big",
                        status="completed",
                        token_input_other=120,
                        token_input_cached=0,
                        token_output=0,
                        duration=0.5,
                    ),
                ]
            )
            await session.commit()

        q = UsageQueryMixin()
        q.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))
        pricing = {"user": {"expr": {"mode": "tiered_expr", "expr": "p < 100 ? p : p * 10"}}}
        board = await q.query_plugin_leaderboard(pricing)
        by_id = {b["plugin_id"]: b for b in board}
        # plug_big: 120 >= 100 -> 120 * 10 / 1M = 0.0012
        # plug_small: 2 次各 60 < 100 -> (60 + 60) / 1M = 0.00012（若错误先 SUM 成 120 会算成 0.0012）
        assert by_id["plug_big"]["cost"] == pytest.approx(0.0012)
        assert by_id["plug_small"]["cost"] == pytest.approx(0.00012)
    finally:
        await engine.dispose()


async def test_commands_web_api_analytics_and_ai_diag_expose_plugin_leaderboard():
    """验证 Analytics / Commands (/cost, /cost plugins, /report) / Web API / AiDiag 全链路贯通。"""
    sample_board = [
        {
            "plugin_id": "astrbot_plugin_memory_companion",
            "count": 20,
            "error_count": 2,
            "token_input_other": 500_000,
            "token_input_cached": 0,
            "token_output": 400_000,
            "tokens": 900_000,
            "cache_hit_rate": 0.0,
            "cost": 2.5,
            "pct": 60.0,
            "cost_pct": 75.0,
        },
        {
            "plugin_id": "<core>",
            "count": 10,
            "error_count": 0,
            "token_input_other": 120_000,
            "token_input_cached": 480_000,
            "token_output": 10_000,
            "tokens": 610_000,
            "cache_hit_rate": 80.0,
            "cost": 0.833333,
            "pct": 40.0,
            "cost_pct": 25.0,
        },
    ]

    # 1. AnalyticsMixin.build_report 包含 cost_by_plugin
    class _AnalyticsHost(AnalyticsMixin):
        cfg = {"currency_symbol": "USD"}
        context = SimpleNamespace(get_config=lambda: {"timezone": "UTC"})
        get_pricing = lambda self: {}
        query_usage = AsyncMock(return_value={"count": 30})
        query_usage_cost_rows = AsyncMock(return_value=[])
        query_supplements = AsyncMock(return_value=[])
        query_plugin_leaderboard = AsyncMock(return_value=sample_board)

    report = await _AnalyticsHost().build_report(window="daily")
    assert report["cost_by_plugin"] == sample_board

    # 2. /cost 默认与 /cost plugins 以及 /report 均展示按插件排行
    cmd_host = CommandsMixin()
    cmd_host.cfg = {"currency_symbol": "USD"}
    cmd_host._day_start = lambda: datetime(2026, 12, 10, tzinfo=UTC)
    cmd_host.get_pricing = lambda: {}
    cmd_host.query_usage = AsyncMock(
        return_value={"count": 10, "token_input_other": 100, "token_input_cached": 400, "token_output": 20}
    )
    cmd_host.query_usage_cost_rows = AsyncMock(return_value=[])
    cmd_host.query_plugin_leaderboard = AsyncMock(return_value=sample_board)
    cmd_host.build_report = AsyncMock(return_value=report)

    ev = SimpleNamespace(unified_msg_origin="s1", plain_result=lambda s: s)
    cost_default = [out async for out in cmd_host.cmd_cost(ev)][0]
    assert "按插件成本与缓存命中" in cost_default
    assert "astrbot_plugin_memory_companion" in cost_default
    assert "<core>" in cost_default
    assert "命中 80.0%" in cost_default

    cost_plugins = [out async for out in cmd_host.cmd_cost(ev, scope="plugins")][0]
    assert "今日按插件成本与缓存命中排行（全局）" in cost_plugins
    assert "异常2" in cost_plugins
    assert "$2.5000" in cost_plugins

    rep_text = [out async for out in cmd_host.cmd_report(ev, window="daily")][0]
    assert "按插件成本与缓存命中（Top 5）：" in rep_text
    assert "astrbot_plugin_memory_companion" in rep_text

    # 3. Web API: GET /plugins/leaderboard & GET /records/aggregate?by=plugin & 路由注册
    registered_routes: list[str] = []
    api = WebApiMixin()
    api.cfg = {"currency_symbol": "USD"}
    api.context = SimpleNamespace(
        get_config=lambda: {"timezone": "UTC"},
        register_web_api=lambda route, handler, methods, desc: registered_routes.append(route),
    )
    api.get_pricing = lambda: {}
    api.query_plugin_leaderboard = AsyncMock(return_value=sample_board)
    api.register_routes()
    assert "/astrbot_plugin_cost_control/plugins/leaderboard" in registered_routes

    app = Quart(__name__)
    async with app.test_request_context("/?window=weekly&limit=10"):
        res_lb = await api.api_plugins_leaderboard()
    assert res_lb["success"] is True
    assert res_lb["data"]["total_calls"] == 30
    assert res_lb["data"]["total_tokens"] == 1_510_000
    assert res_lb["data"]["items"] == sample_board

    async with app.test_request_context("/?by=plugin"):
        res_agg = await api.api_records_aggregate()
    assert res_agg["success"] is True
    assert res_agg["data"]["by"] == "plugin"
    assert res_agg["data"]["groups"][0]["key"] == "astrbot_plugin_memory_companion"
    assert res_agg["data"]["groups"][0]["cache_hit_rate"] == 0.0
    assert res_agg["data"]["groups"][1]["key"] == "<core>"

    # 4. AiDiagMixin 透传 cost_by_plugin
    diag = AiDiagMixin()
    _, prompt = diag._build_diag_prompt(
        {
            "overview": {
                "window": "近7天",
                "cost": 3.33,
                "call_count": 30,
                "cost_by_plugin": [
                    {"plugin_id": "astrbot_plugin_memory_companion", "cost": 2.5, "cache_hit_rate": 0.0}
                ],
            }
        }
    )
    assert "按插件成本与缓存命中" in prompt
    assert "astrbot_plugin_memory_companion" in prompt
