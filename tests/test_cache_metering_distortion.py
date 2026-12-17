"""中转流式畸变回执豁免低缓存误告警：单测与端到端回归测试。

覆盖核心契约：
1. ``usage_source == "estimated"`` 或流式且 ``token_output_reported == 0`` 且
   ``token_input_cached == 0`` 等中转流式畸变回执不计入低缓存告警与有效命中率分母；
2. 在诊断、报表、插件排行、Web API、命令与 AI 诊断中诚实单独计数并标明豁免原因；
3. 真实 ``usage_source == "provider"`` 且真 0% 缓存（如非流式无缓存通道或支持回报的
   流式通道）依然准确告警，绝不掩盖真缓存问题。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot.core.db.po import ChatRequestStat
from quart import Quart
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from cost_control.ai_diag import AiDiagMixin
from cost_control.analytics import AnalyticsMixin, _aggregate_supplements
from cost_control.cache_diag import (
    CACHE_DISTORTED_NOTE,
    CacheDiagMixin,
    is_cache_metering_distorted,
    reported_cache,
    summarize_cache_samples,
)
from cost_control.commands import CommandsMixin
from cost_control.supplement import SupplementMixin
from cost_control.usage_query import UsageQueryMixin, build_plugin_leaderboard_rows
from cost_control.web_api import WebApiMixin


class _ReadOnlyMapping(Mapping):
    """模拟 SQLAlchemy RowMapping（非 dict 子类的 Mapping）。"""

    def __init__(self, data: dict) -> None:
        self._data = data

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


async def _make_chat_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda c: SQLModel.metadata.create_all(
                c, tables=[ChatRequestStat.__table__], checkfirst=True
            )
        )
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, maker


# ===== 1. 纯函数判定：畸变样本 vs 真 0% 缓存 =====


def test_distorted_detection_exempts_relay_streaming_and_keeps_true_provider_zero():
    # Case 1: AstrBot R7 标记 usage_source == "estimated"
    estimated_row = ChatRequestStat(
        created_at=datetime.now(UTC),
        provider_id="relay-primary",
        provider_model="example-chat-model",
        status="completed",
        duration=22.9,
        usage_source="estimated",
        token_input_other=26754,
        token_input_cached=0,
        token_output=551,
        token_input_reported=26754,
        token_output_reported=0,
        token_output_estimated=551,
        token_total_reported=26754,
        time_to_first_chunk=19.09,
        time_to_first_token=19.09,
    )
    assert is_cache_metering_distorted(estimated_row) is True
    assert reported_cache(estimated_row) is None

    # Case 2: 流式 + token_output_reported == 0 + token_input_cached == 0（即便 usage_source 缺失）
    stream_zero_row = ChatRequestStat(
        created_at=datetime.now(UTC),
        provider_id="relay-primary",
        provider_model="example-chat-model",
        status="completed",
        duration=15.0,
        usage_source="provider",
        token_input_other=20000,
        token_input_cached=0,
        token_output=0,
        token_output_reported=0,
        time_to_first_chunk=1.2,
    )
    assert is_cache_metering_distorted(stream_zero_row) is True
    assert reported_cache(stream_zero_row) is None

    # Case 3: 历史 CostSupplement（无 billing_context 标记，raw_usage 报 0 输出但实际输出 > 0）
    legacy_distorted_sup = SimpleNamespace(
        token_input_other=26754,
        token_input_cached=0,
        token_output=551,
        cache_read=0,
        raw_usage={
            "prompt_token_count": 26754,
            "cached_content_token_count": 0,
            "candidates_token_count": 0,
            "total_token_count": 26754,
        },
        billing_context={"cache_reported": True},
    )
    assert is_cache_metering_distorted(legacy_distorted_sup) is True
    assert reported_cache(legacy_distorted_sup) is None

    # Case 4: Gemini derived（total_token_count > prompt_token_count）不是畸变占位 0
    derived_sup = SimpleNamespace(
        token_input_other=26754,
        token_input_cached=0,
        token_output=551,
        cache_read=0,
        raw_usage={
            "prompt_token_count": 26754,
            "cached_content_token_count": 0,
            "candidates_token_count": 0,
            "total_token_count": 27305,
        },
        billing_context={"cache_reported": True, "usage_source": "derived"},
    )
    assert is_cache_metering_distorted(derived_sup) is False
    assert reported_cache(derived_sup) == 0

    # Case 5: 真实非流式 0% 缓存（usage_source == "provider" 且 token_output_reported > 0）
    nocache_nonstream_row = ChatRequestStat(
        created_at=datetime.now(UTC),
        provider_id="fallback-nocache",
        provider_model="fallback-nocache-model",
        status="completed",
        duration=11.6,
        usage_source="provider",
        token_input_other=34385,
        token_input_cached=0,
        token_output=1463,
        token_input_reported=34385,
        token_output_reported=1463,
        token_total_reported=35848,
        time_to_first_chunk=None,
        time_to_first_token=None,
    )
    assert is_cache_metering_distorted(nocache_nonstream_row) is False
    assert reported_cache(nocache_nonstream_row) == 0

    # Case 6: 支持真实回执的流式通道真 0% 缓存（usage_source="provider" 且 output_reported > 0）
    honest_stream_zero = ChatRequestStat(
        created_at=datetime.now(UTC),
        provider_id="oai_direct",
        provider_model="example-oai-model",
        status="completed",
        duration=8.0,
        usage_source="provider",
        token_input_other=30000,
        token_input_cached=0,
        token_output=800,
        token_output_reported=800,
        time_to_first_chunk=0.6,
        time_to_first_token=0.7,
    )
    assert is_cache_metering_distorted(honest_stream_zero) is False
    assert reported_cache(honest_stream_zero) == 0

    # Case 7: 非流式空回复（provider 正常报告 output=0 且无流式/估算矛盾）不误判为畸变
    empty_nonstream = ChatRequestStat(
        created_at=datetime.now(UTC),
        provider_id="fallback-nocache",
        provider_model="fallback-nocache-model",
        status="completed",
        duration=1.0,
        usage_source="provider",
        token_input_other=1000,
        token_input_cached=0,
        token_output=0,
        token_output_reported=0,
        time_to_first_chunk=None,
        time_to_first_token=None,
    )
    assert is_cache_metering_distorted(empty_nonstream) is False
    assert reported_cache(empty_nonstream) == 0

    # Case 8: 非 dict 的 Mapping（如 SQLAlchemy RowMapping）同样准确识别
    mapping_rec = _ReadOnlyMapping(
        {
            "usage_source": "estimated",
            "token_input_other": 26754,
            "token_input_cached": 0,
            "token_output_reported": 0,
        }
    )
    assert is_cache_metering_distorted(mapping_rec) is True
    assert reported_cache(mapping_rec) is None


# ===== 2. 实时低缓存告警（check_hit_rate & collect_response） =====


def test_check_hit_rate_exempts_distorted_and_alerts_on_true_provider_zero():
    host = CacheDiagMixin()
    host.cfg = {
        "cache_diag": {
            "cache_hit_rate_alert_enabled": True,
            "cache_hit_rate_alert_threshold": 30,
        }
    }

    # 中转流式畸变样本 → rate=-1.0，不触发告警
    rate, should_alert = host.check_hit_rate(
        {
            "usage_source": "estimated",
            "token_input_other": 26754,
            "token_input_cached": 0,
            "cache_read": 0,
            "token_output": 551,
            "token_output_reported": 0,
            "time_to_first_chunk": 19.09,
        }
    )
    assert rate == -1.0
    assert should_alert is False

    # 真实非流式 0% 缓存 → rate=0.0，必须准确告警
    rate_real, alert_real = host.check_hit_rate(
        {
            "usage_source": "provider",
            "token_input_other": 34385,
            "token_input_cached": 0,
            "cache_read": 0,
            "token_output": 1463,
            "token_output_reported": 1463,
        }
    )
    assert rate_real == 0.0
    assert alert_real is True

    # 支持直接传 ChatRequestStat 对象（无 cache_read，仅 usage_source="provider" + cached=0）
    nocache_stat = ChatRequestStat(
        created_at=datetime.now(UTC),
        provider_id="fallback-nocache",
        provider_model="fallback-nocache-model",
        status="completed",
        duration=5.0,
        usage_source="provider",
        token_input_other=34385,
        token_input_cached=0,
        token_output=1463,
        token_output_reported=1463,
    )
    assert host.check_hit_rate(nocache_stat) == (0.0, True)


async def test_collect_response_marks_distorted_streaming_and_preserves_provider_zero():
    engine, maker = await _make_chat_db()
    try:
        now = datetime.now(UTC)
        async with maker() as session:
            session.add_all(
                [
                    ChatRequestStat(
                        created_at=now,
                        provider_id="relay-primary",
                        provider_model="example-chat-model",
                        umo="sess:1",
                        conversation_id="conv-stream",
                        plugin_id=None,
                        status="completed",
                        usage_source="estimated",
                        token_input_other=26754,
                        token_input_cached=0,
                        token_output=551,
                        token_input_reported=26754,
                        token_output_reported=0,
                        token_output_estimated=551,
                        token_total_reported=26754,
                        duration=22.9,
                        time_to_first_chunk=19.09,
                        time_to_first_token=19.09,
                    ),
                    ChatRequestStat(
                        created_at=now,
                        provider_id="fallback-nocache",
                        provider_model="fallback-nocache-model",
                        umo="sess:1",
                        conversation_id="conv-nocache",
                        plugin_id=None,
                        status="completed",
                        usage_source="provider",
                        token_input_other=34385,
                        token_input_cached=0,
                        token_output=1463,
                        token_input_reported=34385,
                        token_output_reported=1463,
                        token_total_reported=35848,
                        duration=11.6,
                    ),
                ]
            )
            await session.commit()

        class _Host(SupplementMixin, CacheDiagMixin):
            def __init__(self):
                self.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))
                self.cfg = {
                    "cache_diag": {
                        "cache_hit_rate_alert_enabled": True,
                        "cache_hit_rate_alert_threshold": 30,
                    }
                }

            def get_pricing(self):
                return {}

        host = _Host()
        started = now - timedelta(seconds=2)

        # 1) 中转流式畸变样本
        stream_event = SimpleNamespace(
            unified_msg_origin="sess:1",
            conversation_id="conv-stream",
            _cost_control_req_started_at=started,
        )
        stream_resp = SimpleNamespace(
            id="r-stream",
            usage=SimpleNamespace(
                input_other=26754,
                input_cached=0,
                output=551,
                reported_cached=0,
                reported_output=0,
                estimated_output=551,
                source="estimated",
            ),
            raw_completion={
                "usage_metadata": {
                    "prompt_token_count": 26754,
                    "cached_content_token_count": 0,
                    "candidates_token_count": 0,
                    "total_token_count": 26754,
                }
            },
        )
        stream_rec = await host.collect_response(stream_event, stream_resp)
        assert stream_rec["billing_context"]["cache_metering_distorted"] is True
        assert stream_rec["billing_context"]["cache_reported"] is False
        assert stream_rec["billing_context"]["usage_source"] == "estimated"
        assert is_cache_metering_distorted(stream_rec) is True
        assert host.check_hit_rate(stream_rec) == (-1.0, False)

        # 2) 非流式无缓存通道真 0% 缓存
        nocache_event = SimpleNamespace(
            unified_msg_origin="sess:1",
            conversation_id="conv-nocache",
            _cost_control_req_started_at=started,
        )
        nocache_resp = SimpleNamespace(
            id="r-nocache",
            usage=SimpleNamespace(
                input_other=34385,
                input_cached=0,
                output=1463,
                reported_cached=0,
                reported_output=1463,
                estimated_output=None,
                source="provider",
            ),
            raw_completion={
                "usage_metadata": {
                    "prompt_token_count": 34385,
                    "cached_content_token_count": 0,
                    "candidates_token_count": 1463,
                    "total_token_count": 35848,
                }
            },
        )
        nocache_rec = await host.collect_response(nocache_event, nocache_resp)
        assert nocache_rec["billing_context"].get("cache_metering_distorted") is None
        assert nocache_rec["billing_context"]["cache_reported"] is True
        assert nocache_rec["billing_context"]["usage_source"] == "provider"
        assert is_cache_metering_distorted(nocache_rec) is False
        assert host.check_hit_rate(nocache_rec) == (0.0, True)
    finally:
        await engine.dispose()


# ===== 3. 报表聚合（analytics） =====


def test_aggregate_supplements_separates_distorted_from_valid_cache_samples():
    distorted_sup = SimpleNamespace(
        umo="s1",
        token_input_other=26754,
        token_input_cached=0,
        token_output=551,
        cache_read=0,
        cache_creation=None,
        injection_total=None,
        billing_context={
            "cache_reported": False,
            "usage_source": "estimated",
            "cache_metering_distorted": True,
        },
    )
    healthy_sup = SimpleNamespace(
        umo="s1",
        token_input_other=2000,
        token_input_cached=32000,
        token_output=4000,
        cache_read=32000,
        cache_creation=0,
        injection_total=None,
        billing_context={"cache_reported": True, "usage_source": "provider"},
    )
    nocache_zero_sup = SimpleNamespace(
        umo="s2",
        token_input_other=34385,
        token_input_cached=0,
        token_output=1463,
        cache_read=0,
        cache_creation=0,
        injection_total=None,
        billing_context={"cache_reported": True, "usage_source": "provider"},
    )

    # 纯畸变样本：不误算为 0% 有效样本，单独计数并给清晰说明
    only_distorted = _aggregate_supplements([distorted_sup] * 8)
    assert only_distorted["cache_samples"] == 0
    assert only_distorted["cache_zero"] == 0
    assert only_distorted["cache_unreported_distorted"] == 8
    assert only_distorted["cache_unreported_distorted_note"] == CACHE_DISTORTED_NOTE

    # 畸变样本 + 真实高缓存样本：畸变样本不拉低命中率
    mixed_healthy = _aggregate_supplements([distorted_sup] * 5 + [healthy_sup])
    assert mixed_healthy["cache_samples"] == 1
    assert mixed_healthy["cache_zero"] == 0
    assert mixed_healthy["cache_unreported_distorted"] == 5
    assert mixed_healthy["cache_hit_rate"] == pytest.approx(94.1, abs=0.1)

    # 畸变样本 + 真实非流式 0% 缓存：真 0% 照实计入 cache_samples / cache_zero
    mixed_nocache = _aggregate_supplements([distorted_sup] * 5 + [nocache_zero_sup] * 2)
    assert mixed_nocache["cache_samples"] == 2
    assert mixed_nocache["cache_zero"] == 2
    assert mixed_nocache["cache_unreported_distorted"] == 5
    assert mixed_nocache["cache_hit_rate"] == 0.0


async def test_build_report_exposes_distorted_metrics():
    host = AnalyticsMixin()
    host.context = SimpleNamespace(get_config=lambda: {"timezone": "UTC"})
    host.cfg = {}
    host.get_pricing = lambda: {}
    host.query_usage = AsyncMock(return_value={"count": 3})
    host.query_usage_cost_rows = AsyncMock(return_value=[])
    host.query_supplements = AsyncMock(
        return_value=[
            SimpleNamespace(
                umo="u1",
                token_input_other=26754,
                token_input_cached=0,
                token_output=551,
                cache_read=0,
                billing_context={"usage_source": "estimated", "cache_metering_distorted": True},
            )
            for _ in range(3)
        ]
    )
    report = await host.build_report(window="daily")
    assert report["cache_samples"] == 0
    assert report["cache_unreported_distorted"] == 3
    assert report["cache_unreported_distorted_note"] == CACHE_DISTORTED_NOTE


# ===== 4. UsageQueryMixin SQL 聚合 & 插件排行榜（含线性 / 分时 / 非线性 / 旧表兼容） =====


async def test_usage_query_plugin_leaderboard_exempts_distorted_across_linear_schedule_and_tier():
    engine, maker = await _make_chat_db()
    try:
        t = datetime(2026, 12, 16, 19, 0, tzinfo=UTC)
        async with maker() as session:
            session.add_all(
                [
                    # 插件 A：2 条中转流式畸变 + 1 条非流式 90% 真实缓存
                    ChatRequestStat(
                        created_at=t,
                        provider_id="relay-primary",
                        provider_model="example-chat-model",
                        plugin_id="plug_stream_mix",
                        status="completed",
                        usage_source="estimated",
                        token_input_other=26754,
                        token_input_cached=0,
                        token_output=551,
                        token_output_reported=0,
                        token_output_estimated=551,
                        duration=20.0,
                        time_to_first_chunk=15.0,
                        time_to_first_token=15.0,
                    ),
                    ChatRequestStat(
                        created_at=t,
                        provider_id="relay-primary",
                        provider_model="example-chat-model",
                        plugin_id="plug_stream_mix",
                        status="completed",
                        usage_source="provider",
                        token_input_other=25000,
                        token_input_cached=0,
                        token_output=0,
                        token_output_reported=0,
                        duration=18.0,
                        time_to_first_chunk=12.0,
                    ),
                    ChatRequestStat(
                        created_at=t,
                        provider_id="relay-primary",
                        provider_model="example-chat-model",
                        plugin_id="plug_stream_mix",
                        status="completed",
                        usage_source="provider",
                        token_input_other=1000,
                        token_input_cached=9000,
                        token_output=2000,
                        token_output_reported=2000,
                        duration=12.0,
                    ),
                    # 插件 B：2 条真实非流式 0% 缓存
                    ChatRequestStat(
                        created_at=t,
                        provider_id="fallback-nocache",
                        provider_model="fallback-nocache-model",
                        plugin_id="plug_nocache_miss",
                        status="completed",
                        usage_source="provider",
                        token_input_other=34000,
                        token_input_cached=0,
                        token_output=1500,
                        token_output_reported=1500,
                        duration=11.0,
                    ),
                    ChatRequestStat(
                        created_at=t,
                        provider_id="fallback-nocache",
                        provider_model="fallback-nocache-model",
                        plugin_id="plug_nocache_miss",
                        status="completed",
                        usage_source="provider",
                        token_input_other=34000,
                        token_input_cached=0,
                        token_output=1500,
                        token_output_reported=1500,
                        duration=11.0,
                    ),
                ]
            )
            await session.commit()

        q = UsageQueryMixin()
        q.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))

        pricing_variants = [
            # 1) 线性定价
            {"defaults": {}, "user": {"relay-primary": {"mode": "per_token", "input": 1.0}}},
            # 2) 分时定价（走 query_usage_cost_rows 分时 SQL 分支）
            {
                "defaults": {},
                "user": {"relay-primary": {"mode": "per_token", "input": 1.0}},
                "schedules": {
                    "relay-primary": [
                        {
                            "id": "night",
                            "name": "夜间",
                            "start": "00:00",
                            "end": "23:59",
                            "multiplier": 0.5,
                        }
                    ]
                },
            },
            # 3) 非线性 tiered_expr（走 _expand_nonlinear_cost_rows + SQLAlchemy RowMapping 分支）
            {
                "defaults": {},
                "user": {
                    "relay-primary": {"mode": "tiered_expr", "expr": "p * 1.0"},
                    "fallback-nocache": {"mode": "tiered_expr", "expr": "p * 2.0"},
                },
            },
        ]

        for pricing in pricing_variants:
            board = await q.query_plugin_leaderboard(pricing)
            by_id = {item["plugin_id"]: item for item in board}

            mix = by_id["plug_stream_mix"]
            assert mix["count"] == 3
            assert mix["cache_samples"] == 1
            assert mix["cache_zero"] == 0
            assert mix["cache_unreported_distorted"] == 2
            assert mix["cache_unknown"] == 0
            assert mix["cache_hit_rate"] == 90.0
            assert mix["cache_unreported_distorted_note"] == CACHE_DISTORTED_NOTE

            nocache = by_id["plug_nocache_miss"]
            assert nocache["count"] == 2
            assert nocache["cache_samples"] == 2
            assert nocache["cache_zero"] == 2
            assert nocache["cache_unreported_distorted"] == 0
            assert nocache["cache_unknown"] == 0
            assert nocache["cache_hit_rate"] == 0.0
            assert nocache["cache_unreported_distorted_note"] == ""
    finally:
        await engine.dispose()


async def test_usage_query_legacy_chat_request_stats_without_r7_columns():
    """兼容旧库：chat_request_stats 缺少 R7 遥测列时不抛 OperationalError。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE chat_request_stats ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "created_at DATETIME NOT NULL, "
                    "provider_id TEXT NOT NULL, "
                    "provider_model TEXT NOT NULL, "
                    "umo TEXT, "
                    "conversation_id TEXT, "
                    "plugin_id TEXT, "
                    "status TEXT NOT NULL, "
                    "token_input_other INTEGER, "
                    "token_input_cached INTEGER, "
                    "token_output INTEGER, "
                    "duration REAL NOT NULL, "
                    "time_to_first_token REAL)"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO chat_request_stats "
                    "(created_at, provider_id, provider_model, plugin_id, status, "
                    "token_input_other, token_input_cached, token_output, duration) "
                    "VALUES ('2026-12-10 10:00:00', 'p1', 'm1', 'plug_old', 'completed', "
                    "200, 800, 50, 1.0)"
                )
            )
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        q = UsageQueryMixin()
        q.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))
        board = await q.query_plugin_leaderboard({"defaults": {}, "user": {}})
        assert len(board) == 1
        assert board[0]["plugin_id"] == "plug_old"
        assert board[0]["cache_hit_rate"] == 80.0
        assert board[0]["cache_unreported_distorted"] == 0
    finally:
        await engine.dispose()


def test_build_plugin_leaderboard_rows_direct_dicts_exempt_distorted():
    rows = [
        {
            "plugin_id": "core_stream",
            "provider_id": "relay-primary",
            "provider_model": "example-chat-model",
            "usage_source": "estimated",
            "token_input_other": 26754,
            "token_input_cached": 0,
            "token_output": 551,
            "token_output_reported": 0,
            "count": 10,
        }
    ]
    item = build_plugin_leaderboard_rows(rows, {})[0]
    assert item["cache_samples"] == 0
    assert item["cache_zero"] == 0
    assert item["cache_unreported_distorted"] == 10
    assert item["cache_unknown"] == 0
    assert item["cache_unreported_distorted_note"] == CACHE_DISTORTED_NOTE


# ===== 5. Web API 告警与诊断端点（api_alerts / api_cache / _supplement_to_dict） =====


async def test_api_alerts_exempts_distorted_and_still_alerts_true_provider_zero():
    def _make_sup(distorted: bool):
        if distorted:
            return SimpleNamespace(
                token_input_other=26754,
                token_input_cached=0,
                token_output=551,
                cache_read=0,
                cache_creation=None,
                billing_context={
                    "cache_reported": False,
                    "usage_source": "estimated",
                    "cache_metering_distorted": True,
                },
            )
        return SimpleNamespace(
            token_input_other=34385,
            token_input_cached=0,
            token_output=1463,
            cache_read=0,
            cache_creation=None,
            billing_context={"cache_reported": True, "usage_source": "provider"},
        )

    def _make_api(sups):
        api = WebApiMixin()
        api.context = SimpleNamespace(get_config=lambda: {"timezone": "UTC"})
        api.cfg = {}
        api.get_pricing = lambda: {}
        api.get_budgets = lambda: {}
        api.get_budgets_cost = lambda: {}
        api.query_supplements = AsyncMock(return_value=sups)
        api.query_usage_grouped = AsyncMock(return_value=[])
        api.query_usage = AsyncMock(return_value={})
        api.sum_supplement_tokens = AsyncMock(return_value=(1000, 0, 100))
        api.query_cache_events = AsyncMock(return_value=[])
        return api

    app = Quart(__name__)

    # 1) 12 条全是中转流式畸变样本 → 零 low_cache_rate 误告警
    api_distorted = _make_api([_make_sup(True) for _ in range(12)])
    async with app.test_request_context("/?window=daily"):
        res_alerts = await api_distorted.api_alerts()
        res_cache = await api_distorted.api_cache()
    assert res_alerts["success"] is True
    assert not any(a["code"] == "low_cache_rate" for a in res_alerts["data"])
    assert res_cache["success"] is True
    assert res_cache["data"]["samples"] == 0
    assert res_cache["data"]["cache_unreported_distorted"] == 12
    assert CACHE_DISTORTED_NOTE in res_cache["data"]["cache_note"]

    # 2) 6 条真实 provider 0% + 10 条畸变流式 → 触发 low_cache_rate（仅计 6 样本并附豁免说明）
    mixed_sups = [_make_sup(False) for _ in range(6)] + [_make_sup(True) for _ in range(10)]
    api_mixed = _make_api(mixed_sups)
    async with app.test_request_context("/?window=daily"):
        res_mixed = await api_mixed.api_alerts()
    low_alerts = [a for a in res_mixed["data"] if a["code"] == "low_cache_rate"]
    assert len(low_alerts) == 1
    assert "6 样本" in low_alerts[0]["detail"]
    assert "豁免 10 条" in low_alerts[0]["detail"]
    assert CACHE_DISTORTED_NOTE in low_alerts[0]["detail"]

    # 3) _supplement_to_dict 准确暴露 cache_metering_distorted 与 usage_source
    d_dist = WebApiMixin._supplement_to_dict(_make_sup(True))
    d_real = WebApiMixin._supplement_to_dict(_make_sup(False))
    assert d_dist["cache_metering_distorted"] is True
    assert d_dist["usage_source"] == "estimated"
    assert d_real["cache_metering_distorted"] is False
    assert d_real["usage_source"] == "provider"


# ===== 6. 命令输出（/cache / /report / /cost plugins）与 AI 诊断提示 =====


async def test_commands_and_ai_diag_honestly_report_distorted_exemption():
    class _CmdHost(CommandsMixin, CacheDiagMixin):
        def __init__(self, sups):
            self.cfg = {}
            self._sups = sups

        async def query_supplements(self, **kwargs):
            return self._sups

        async def recent_events(self, umo, limit=10):
            return []

        async def build_report(self, window="daily"):
            return {
                "usage": {
                    "count": 5,
                    "token_input_other": 100000,
                    "token_input_cached": 0,
                    "token_output": 2000,
                },
                "cost": 0.2,
                "cache_hit_rate": 0.0,
                "cache_samples": 0,
                "cache_unreported_distorted": 5,
                "cache_unreported_distorted_note": CACHE_DISTORTED_NOTE,
                "avg_injection": 0,
                "injection_samples": 0,
                "cost_by_model": [],
                "cost_by_plugin": [
                    {
                        "plugin_id": "<core>",
                        "count": 5,
                        "error_count": 0,
                        "token_input_other": 100000,
                        "token_input_cached": 0,
                        "token_output": 2000,
                        "cache_hit_rate": 0.0,
                        "cache_samples": 0,
                        "cache_unreported_distorted": 5,
                        "cost": 0.2,
                    }
                ],
                "top_sessions": [],
            }

    distorted_sup = SimpleNamespace(
        token_input_other=26754,
        token_input_cached=0,
        token_output=551,
        cache_read=0,
        cache_creation=None,
        billing_context={"usage_source": "estimated", "cache_metering_distorted": True},
    )
    host = _CmdHost([distorted_sup] * 5)
    event = SimpleNamespace(unified_msg_origin="u1", plain_result=lambda s: s)

    cache_out = [m async for m in host.cmd_cache(event)][0]
    assert CACHE_DISTORTED_NOTE in cache_out
    assert "平均命中率 ≈ 0%" not in cache_out

    report_out = [m async for m in host.cmd_report(event, window="daily")][0]
    assert CACHE_DISTORTED_NOTE in report_out
    assert "命中 未知（5条流式未上报已豁免）" in report_out

    # AI 诊断 prompt 明确携带豁免说明
    ai = AiDiagMixin()
    ai.cfg = {}
    _, user_prompt = ai._build_diag_prompt(
        {
            "overview": {
                "window": "近7天",
                "cost": 0.2,
                "call_count": 5,
                "token_input_other": 100000,
                "token_input_cached": 0,
                "token_output": 2000,
                "cache_hit_rate": 0.0,
                "cache_samples": 0,
                "cache_unreported_distorted": 5,
                "avg_injection": 0,
                "injection_samples": 0,
            }
        }
    )
    assert CACHE_DISTORTED_NOTE in user_prompt
    assert summarize_cache_samples([distorted_sup])["cache_unreported_distorted"] == 1


async def test_main_on_llm_response_exempts_distorted_and_alerts_true_provider_zero():
    """端到端验证 Main.on_llm_response 钩子：畸变流式零告警，真实 provider 0% 正常告警。"""
    import importlib
    import importlib.util
    import sys
    from pathlib import Path
    from types import ModuleType

    root = Path(__file__).resolve().parents[1]
    pkg_name = "_cc_distortion_e2e"
    pkg = ModuleType(pkg_name)
    pkg.__path__ = [str(root)]
    sys.modules[pkg_name] = pkg
    sys.modules[f"{pkg_name}.cost_control"] = importlib.import_module("cost_control")
    for p in (root / "cost_control").glob("*.py"):
        if p.stem != "__init__":
            sys.modules[f"{pkg_name}.cost_control.{p.stem}"] = importlib.import_module(
                f"cost_control.{p.stem}"
            )
    try:
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", root / "main.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        host = mod.Main.__new__(mod.Main)
        host.context = SimpleNamespace(get_db=lambda: None, get_using_provider=lambda u: None)
        host.cfg = {
            "enabled": True,
            "cache_diag": {
                "cache_hit_rate_alert_enabled": True,
                "cache_hit_rate_alert_threshold": 30,
            },
        }
        host.get_pricing = lambda: {}
        host.save_supplement = AsyncMock()
        host.notify = AsyncMock()
        event = SimpleNamespace(
            unified_msg_origin="group:1",
            get_platform_name=lambda: "aiocqhttp",
        )

        # 1) 中转流式畸变样本 → 不触发 notify
        distorted_resp = SimpleNamespace(
            id="r-dist",
            usage=SimpleNamespace(
                input_other=26754,
                input_cached=0,
                output=551,
                reported_cached=0,
                reported_output=0,
                estimated_output=551,
                source="estimated",
            ),
            raw_completion={
                "usage_metadata": {
                    "prompt_token_count": 26754,
                    "cached_content_token_count": 0,
                    "candidates_token_count": 0,
                    "total_token_count": 26754,
                }
            },
        )
        await host.on_llm_response(event, distorted_resp)
        host.notify.assert_not_awaited()

        # 2) 真实 provider 0% 缓存 → 必须触发 notify
        nocache_resp = SimpleNamespace(
            id="r-nocache",
            usage=SimpleNamespace(
                input_other=34385,
                input_cached=0,
                output=1463,
                reported_cached=0,
                reported_output=1463,
                estimated_output=None,
                source="provider",
            ),
            raw_completion={
                "usage_metadata": {
                    "prompt_token_count": 34385,
                    "cached_content_token_count": 0,
                    "candidates_token_count": 1463,
                    "total_token_count": 35848,
                }
            },
        )
        await host.on_llm_response(event, nocache_resp)
        host.notify.assert_awaited_once()
        assert "0%" in host.notify.await_args.args[1]
    finally:
        for key in list(sys.modules):
            if key == pkg_name or key.startswith(pkg_name + "."):
                del sys.modules[key]


# ===== 7. 旧版缺列统计表关联兼容 & estimated 输出下正缓存命中保留 =====


async def test_correlate_chat_request_stats_legacy_table_without_r7_columns():
    """旧版统计表缺少 R7 遥测列时，_correlate_chat_request_stats 平滑兼容并完成多步归因。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    try:
        now = datetime.now(UTC)
        started = now - timedelta(seconds=5)
        t1 = (started + timedelta(seconds=1)).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
        t2 = (started + timedelta(seconds=3)).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE chat_request_stats ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "created_at DATETIME NOT NULL, "
                    "provider_id TEXT NOT NULL, "
                    "provider_model TEXT NOT NULL, "
                    "umo TEXT, "
                    "conversation_id TEXT, "
                    "plugin_id TEXT, "
                    "status TEXT NOT NULL, "
                    "token_input_other INTEGER, "
                    "token_input_cached INTEGER, "
                    "token_output INTEGER, "
                    "duration REAL NOT NULL, "
                    "time_to_first_token REAL)"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO chat_request_stats "
                    "(created_at, provider_id, provider_model, umo, conversation_id, "
                    "plugin_id, status, token_input_other, token_input_cached, "
                    "token_output, duration, time_to_first_token) VALUES "
                    "(:t1, 'relay-primary', 'example-chat-model', 'u-legacy', 'conv-legacy', "
                    "NULL, 'completed', 1000, 3000, 120, 1.5, 0.4), "
                    "(:t2, 'relay-primary', 'example-chat-model', 'u-legacy', 'conv-legacy', "
                    "NULL, 'completed', 200, 800, 80, 1.0, 0.3)"
                ),
                {"t1": t1, "t2": t2},
            )
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        host = SupplementMixin()
        host.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))
        host.get_pricing = lambda: {
            "user": {"relay-primary": {"mode": "per_token", "input": 1.0}}
        }

        event = SimpleNamespace(
            unified_msg_origin="u-legacy",
            conversation_id="conv-legacy",
            _cost_control_provider=("relay-primary", "example-chat-model"),
            _cost_control_req_started_at=started,
        )
        resp = SimpleNamespace(
            id="r-legacy",
            usage=SimpleNamespace(input_other=200, input_cached=800, output=80),
            raw_completion={"usage": {"cache_read_input_tokens": 800}},
        )
        rec = await host.collect_response(event, resp)
        assert (
            rec["token_input_other"],
            rec["token_input_cached"],
            rec["token_output"],
        ) == (1200, 3800, 200)
        assert rec["cache_read"] == 3800
        assert rec["provider_id"] == "relay-primary"
        assert rec["provider_model"] == "example-chat-model"
        assert rec["billing_context"]["collection"]["usage_scope"] == "chat_request_stats"
        assert rec["billing_context"]["collection"]["step_count"] == 2
        assert rec["billing_context"].get("cache_metering_distorted") is None
    finally:
        await engine.dispose()


async def test_estimated_output_with_positive_cache_hit_is_not_distorted():
    """流式已上报真实正缓存命中但输出走估算时，保留真实命中不误踢入畸变豁免。"""
    # 1) 纯函数 & 实时告警
    now = datetime.now(UTC)
    positive_estimated_row = ChatRequestStat(
        created_at=now,
        provider_id="relay-primary",
        provider_model="example-chat-model",
        umo="u-pos",
        conversation_id="conv-pos",
        plugin_id="plug_stream_pos",
        status="completed",
        usage_source="estimated",
        token_input_other=2000,
        token_input_cached=18000,
        token_output=500,
        token_input_reported=20000,
        token_output_reported=0,
        token_output_estimated=500,
        duration=12.0,
        time_to_first_chunk=1.5,
        time_to_first_token=1.5,
    )
    assert is_cache_metering_distorted(positive_estimated_row) is False
    assert reported_cache(positive_estimated_row) == 18000

    # dict / Mapping 形态（仅含 cache_read 或 token_input_cached 任一正值）
    pos_dict = {
        "usage_source": "estimated",
        "token_input_other": 2000,
        "token_input_cached": 0,
        "cache_read": 18000,
        "token_output": 500,
        "token_output_reported": 0,
        "streaming": True,
    }
    assert is_cache_metering_distorted(pos_dict) is False
    assert reported_cache(pos_dict) == 18000

    # 2) SQL 层 + 非线性行扩展 + collect_response 全链路校验
    engine, maker = await _make_chat_db()
    try:
        t = now - timedelta(seconds=1)
        async with maker() as session:
            session.add_all(
                [
                    # 正缓存 + estimated：应计入有效命中样本（90%），绝非畸变
                    ChatRequestStat(
                        created_at=t,
                        provider_id="relay-primary",
                        provider_model="example-chat-model",
                        umo="u-pos",
                        conversation_id="conv-pos-only",
                        plugin_id=None,
                        status="completed",
                        usage_source="estimated",
                        token_input_other=2000,
                        token_input_cached=18000,
                        token_output=500,
                        token_output_reported=0,
                        token_output_estimated=500,
                        duration=12.0,
                        time_to_first_chunk=1.5,
                        time_to_first_token=1.5,
                    ),
                    # 0 缓存 + estimated：仍应归入畸变豁免
                    ChatRequestStat(
                        created_at=t,
                        provider_id="relay-primary",
                        provider_model="example-chat-model",
                        umo="u-pos",
                        conversation_id="conv-zero-only",
                        plugin_id=None,
                        status="completed",
                        usage_source="estimated",
                        token_input_other=20000,
                        token_input_cached=0,
                        token_output=500,
                        token_output_reported=0,
                        token_output_estimated=500,
                        duration=12.0,
                        time_to_first_chunk=1.5,
                        time_to_first_token=1.5,
                    ),
                ]
            )
            await session.commit()

        q = UsageQueryMixin()
        q.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))
        for pricing in (
            {"defaults": {}, "user": {"relay-primary": {"mode": "per_token", "input": 1.0}}},
            {
                "defaults": {},
                "user": {"relay-primary": {"mode": "tiered_expr", "expr": "p * 1.0"}},
            },
        ):
            board = await q.query_plugin_leaderboard(pricing)
            assert len(board) == 1
            item = board[0]
            assert item["count"] == 2
            assert item["cache_samples"] == 1
            assert item["cache_zero"] == 0
            assert item["cache_unreported_distorted"] == 1
            assert item["cache_hit_rate"] == 90.0

        # collect_response 端到端：不标记畸变且保留正缓存命中
        class _Host(SupplementMixin, CacheDiagMixin):
            def __init__(self):
                self.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))
                self.cfg = {
                    "cache_diag": {
                        "cache_hit_rate_alert_enabled": True,
                        "cache_hit_rate_alert_threshold": 30,
                    }
                }

            def get_pricing(self):
                return {}

        host = _Host()
        event = SimpleNamespace(
            unified_msg_origin="u-pos",
            conversation_id="conv-pos-only",
            _cost_control_req_started_at=now - timedelta(seconds=3),
        )
        resp = SimpleNamespace(
            id="r-pos-est",
            usage=SimpleNamespace(
                input_other=2000,
                input_cached=18000,
                output=500,
                reported_cached=18000,
                reported_output=0,
                estimated_output=500,
                source="estimated",
            ),
            raw_completion={
                "usage_metadata": {
                    "prompt_token_count": 20000,
                    "cached_content_token_count": 18000,
                    "candidates_token_count": 0,
                    "total_token_count": 20000,
                }
            },
        )
        rec = await host.collect_response(event, resp)
        assert rec["billing_context"].get("cache_metering_distorted") is None
        assert rec["billing_context"]["cache_reported"] is True
        assert is_cache_metering_distorted(rec) is False
        rate, should_alert = host.check_hit_rate(rec)
        assert rate == pytest.approx(90.0)
        assert should_alert is False
    finally:
        await engine.dispose()
