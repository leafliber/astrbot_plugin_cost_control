"""用真实宿主模型和隔离的 SQLite 库验证 4.30 升级前后的统计。"""

import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from astrbot.core.db import po
from astrbot.core.star.star_manager import PluginManager
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from cost_control.analytics import AnalyticsMixin
from cost_control.budget import BudgetMixin
from cost_control.commands import CommandsMixin
from cost_control.store import StoreMixin
from cost_control.supplement import SupplementMixin
from cost_control.usage_query import UsageQueryMixin
from cost_control.web_api import WebApiMixin

requires_chat = pytest.mark.skipif(
    not hasattr(po, "ChatRequestStat"), reason="宿主尚未引入请求级用量表"
)


def test_dashboard_metadata():
    root = Path(__file__).resolve().parents[1]
    meta = PluginManager._load_plugin_metadata(str(root))
    assert meta.name == "astrbot_plugin_cost_control"
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert meta.version == project["version"]
    assert f"astrbot{meta.astrbot_version}" in project["dependencies"]
    if hasattr(meta, "views"):
        assert [(v.name, v.target) for v in meta.views] == [("dashboard", "plugin_page")]
    else:
        assert [page["name"] for page in meta.pages] == ["dashboard"]
    for asset in ("index.html", "app.js", "style.css"):
        view = (root / "views/dashboard" / asset).read_bytes()
        assert view and view == (root / "pages/dashboard" / asset).read_bytes()


class _Host(
    UsageQueryMixin,
    StoreMixin,
    SupplementMixin,
    BudgetMixin,
    CommandsMixin,
    AnalyticsMixin,
    WebApiMixin,
):
    def get_pricing(self):
        return {
            "user": {
                key: {"mode": "per_turn", "price": i}
                for i, key in enumerate(("main", "fallback"), start=1)
            }
        }


@pytest.fixture
async def host(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    db = SimpleNamespace(get_db=maker)
    h = _Host()
    h.context = SimpleNamespace(get_db=lambda: db, get_config=lambda: {"timezone": "UTC"})
    h.get_data_dir = lambda: tmp_path
    h.cfg = {}
    try:
        yield h
    finally:
        await h.close_store()
        await engine.dispose()


async def create_tables(h, *models):
    async with h.context.get_db().get_db() as session:
        conn = await session.connection()
        tables = [m.__table__ for m in models]
        await conn.run_sync(lambda c: SQLModel.metadata.create_all(c, tables=tables))
        await session.commit()


@requires_chat
@pytest.mark.parametrize("include_legacy", [True, False])
async def test_dual_and_new_ledger(host, include_legacy):
    tables = [po.ChatRequestStat]
    if include_legacy:
        tables.append(po.ProviderStat)
    await create_tables(host, *tables)
    now = datetime.now(UTC)
    base = dict(umo="s", provider_id="main", provider_model="m", created_at=now)
    async with host.context.get_db().get_db() as session:
        if include_legacy:
            session.add(po.ProviderStat(**base, token_input_other=100))
        session.add(po.ChatRequestStat(**base, duration=1, status="completed", token_output=80))
        session.add(po.ChatRequestStat(**base, duration=1, status="error"))
        session.add(po.ChatRequestStat(**base, duration=1, status="aborted", token_output=5))
        session.add(
            po.ChatRequestStat(
                **{**base, "provider_id": "main2", "umo": "other"},
                duration=1,
                status="completed",
                token_output=20,
            )
        )
        await session.commit()
    start = now - timedelta(minutes=5)
    count = 2 + int(include_legacy)
    expected = dict(
        token_input_other=100 if include_legacy else 0,
        token_input_cached=0,
        token_output=85,
        count=count,
    )
    assert await host.query_usage(umo="s", start=start) == expected
    assert (await host.query_usage_timeseries(start=start, provider="main"))[0]["count"] == count
    costs = await host.query_usage_cost_rows(host.get_pricing(), umo="s")
    assert costs[0]["count"] == count
    assert len(await host.query_records(provider="main")) == count
    host.cfg = {"budgets_cost": {"per_session_daily": count + 0.5}}
    assert not (await host.check_budget("s", "m"))["exceeded"]
    assert await host.delete_usage_by_provider("main") == count + 1
    assert (await host.query_usage())["token_output"] == 20
    assert await host.purge_module("usage_stats") == 1
    assert (await host.query_usage())["count"] == 0


@requires_chat
async def test_native_steps_and_user_budget(host, monkeypatch):
    from astrbot.core.db.chat_usage_writer import ChatUsageWriter
    from astrbot.core.provider.entities import TokenUsage
    from astrbot.core.provider.sources import chat_request as native

    await create_tables(host, po.ChatRequestStat)
    db = host.context.get_db()
    db.chat_usage_writer = ChatUsageWriter(db)
    monkeypatch.setattr(native, "db_helper", db)
    event = SimpleNamespace(
        unified_msg_origin="s",
        get_sender_id=lambda: "alice",
        agent_session=SimpleNamespace(session_id="c"),
        plain_result=str,
    )
    host.ensure_request_id(event)
    host.record_request_provider(event, SimpleNamespace(conversation=SimpleNamespace(cid="c")))
    first = TokenUsage(input_other=1000, input_cached=300, output=250)
    last = TokenUsage(input_other=200, input_cached=100, output=50)

    async def call(provider, tokens):
        async def fake_sdk():
            return object()

        async with native.chat_request(
            SimpleNamespace(provider_config={"id": provider}),
            "test",
            "m",
            fake_sdk,
            conversation_id=None,
            max_attempts=1,
        ) as (_, attempt):
            attempt.usage = tokens

    event_token = native.current_message_event.set(event)
    scope_token = native.current_plugin_id.set(None)
    try:
        await call("main", first)
        bg = native.current_plugin_id.set("example")
        try:
            await call("main", first)
        finally:
            native.current_plugin_id.reset(bg)
        await call("fallback", last)
        records = await host.collect_steps(event, SimpleNamespace(usage=last))
    finally:
        native.current_plugin_id.reset(scope_token)
        native.current_message_event.reset(event_token)
        await db.chat_usage_writer.close()
    assert [r["provider_id"] for r in records] == ["main", "fallback"]
    assert len({r["request_id"] for r in records}) == 1
    await host.save_supplement(*records)
    start = datetime.now(UTC) - timedelta(days=1)
    assert await host.query_user_token_total("alice", start) == 1900
    assert await host.query_user_cost_total("alice", start, host.get_pricing()) == 3
    host.cfg = {"budgets": {"per_user_daily": 1000}}
    assert (await host.check_budget("s", "m", event))["exceeded"]
    other = SimpleNamespace(unified_msg_origin="other", plain_result=str)
    report = [text async for text in host.cmd_cost(other)]
    assert "调用 0 次" in report[0] and "example" not in report[0]


async def test_legacy_plugin_group_is_unattributed(host):
    await create_tables(host, po.ProviderStat)
    async with host.context.get_db().get_db() as session:
        session.add(
            po.ProviderStat(umo="s", provider_id="main", provider_model="m", token_output=2)
        )
        await session.commit()
    host._param = {"by": "plugin"}.get
    result = (await host.api_records_aggregate())["data"]
    assert result["groups"][0]["key"] == "<legacy>"
    assert result["groups"][0]["cache_hit_rate"] is None
    assert result["total_tokens"] == 2


@requires_chat
async def test_plugin_dashboard_matches_billing_and_respects_filters(host):
    await create_tables(host, po.ChatRequestStat, po.ProviderStat)
    now = datetime.now(UTC) - timedelta(minutes=1)
    base = dict(umo="s", provider_id="main", provider_model="m", created_at=now)

    def chat(plugin, **fields):
        return po.ChatRequestStat(
            **{**base, "duration": 1, "status": "completed", "plugin_id": plugin, **fields}
        )

    async with host.context.get_db().get_db() as session:
        session.add_all(
            [
                po.ProviderStat(**base, token_output=20),
                chat(None, token_input_other=10),
                chat(" ", token_input_other=20),
                chat(" plug ", token_input_cached=90, token_input_other=10),
                chat("plug", token_input_other=200, provider_id="fallback"),
                chat("plug", status="error"),
                chat("plug", status="aborted", token_output=7),
                chat("other", umo="other", token_output=1),
                chat("old", created_at=now - timedelta(days=60), token_output=99),
            ]
        )
        await session.commit()

    host.cfg = {"currency_symbol": "CNY", "exchange_rates": {"USD": 1, "CNY": 7}}
    host._param = {"window": "weekly"}.get
    dashboard = (await host.api_overview())["data"]
    groups = dashboard["cost_by_plugin"]
    assert [g["key"] for g in groups] == ["plug", "<core>", "<legacy>", "other"]
    assert groups[0]["count"] == 3
    assert groups[0]["tokens"] == 307
    assert groups[0]["cache_hit_rate"] == 30
    assert groups[0]["cost"] == 28
    assert groups[0]["cost_pct"] == 50
    assert sum(g["cost"] for g in groups) == dashboard["cost"] == 56
    assert sum(g["count"] for g in groups) == dashboard["usage"]["count"] == 7
    report = await host.build_report(window="weekly")
    assert "cost_by_plugin" not in report
    assert report["cost_by_model"] == dashboard["cost_by_model"]

    host._param = {
        "by": "plugin",
        "umo": "s",
        "provider": "main",
        "model": "m",
        "start": (now - timedelta(hours=1)).isoformat(),
        "end": now.isoformat(),
    }.get
    filtered = (await host.api_records_aggregate())["data"]
    assert filtered["total_tokens"] == 157
    assert [g["key"] for g in filtered["groups"]] == ["plug", "<core>", "<legacy>"]
    assert filtered["groups"][0]["count"] == 2
    assert filtered["groups"][0]["cache_hit_rate"] == 90
    assert filtered["groups"][0]["cost"] == 14


@requires_chat
async def test_plugin_cost_preserves_nonlinear_and_scheduled_rates(host):
    await create_tables(host, po.ChatRequestStat)
    t = datetime(2026, 8, 31, 9, tzinfo=UTC)
    async with host.context.get_db().get_db() as session:
        for plugin, provider, hour, tokens in [
            ("small", "expr", 0, 60),
            ("small", "expr", 0, 60),
            ("big", "expr", 0, 120),
            ("daily", "peak", 0, 1),
            ("daily", "peak", 12, 1),
        ]:
            session.add(
                po.ChatRequestStat(
                    created_at=t + timedelta(hours=hour),
                    umo="s",
                    status="completed",
                    provider_id=provider,
                    provider_model="m",
                    plugin_id=plugin,
                    token_input_other=tokens,
                    duration=0.5,
                )
            )
        await session.commit()
    host.get_pricing = lambda: {
        "user": {
            "expr": {"mode": "tiered_expr", "expr": "p < 100 ? p : p * 10"},
            "peak": {"mode": "per_turn", "price": 1},
        },
        "schedules": {
            "peak": {
                "enabled": True,
                "timezone": "UTC",
                "periods": [
                    {
                        "id": "day",
                        "name": "day",
                        "start": "09:00",
                        "end": "18:00",
                        "weekdays": [1],
                        "adjustment": {"type": "multiplier", "value": 2},
                    }
                ],
            }
        },
    }
    host._param = {"by": "plugin"}.get
    data = (await host.api_records_aggregate())["data"]
    assert {r["key"]: r["cost"] for r in data["groups"]} == {
        "daily": 3,
        "small": 0.00012,
        "big": 0.0012,
    }


@requires_chat
async def test_chat_steps_matches_same_timestamp_boundary_without_double_counting(
    host, monkeypatch
):
    from cost_control import supplement as sup_mod

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    await create_tables(host, po.ChatRequestStat)
    fixed_now = _FrozenDateTime(2026, 9, 1, 12, 0, 0, tzinfo=UTC)
    async with host.context.get_db().get_db() as session:
        session.add(
            po.ChatRequestStat(
                created_at=datetime(2026, 9, 1, 12, 0, 0),
                umo="s",
                conversation_id="c",
                plugin_id=None,
                status="completed",
                provider_id="main",
                provider_model="m",
                token_input_other=120,
                token_input_cached=30,
                token_output=40,
                duration=0.1,
            )
        )
        await session.commit()

    monkeypatch.setattr(sup_mod, "datetime", _FrozenDateTime)

    event = SimpleNamespace(
        unified_msg_origin="s",
        agent_session=SimpleNamespace(session_id="c"),
        _cost_control_conversation_id="c",
        _cost_control_req_started_at=fixed_now,
    )
    resp = SimpleNamespace(usage=SimpleNamespace(input_other=120, input_cached=30, output=40))
    records = await host.collect_steps(event, resp)
    assert len(records) == 1
    assert records[0]["provider_id"] == "main"
    assert event._cost_control_req_started_at == fixed_now + timedelta(microseconds=1)

    # 下一次同时间戳响应不会重复匹配已完成的上一步
    from cost_control.native_usage import chat_steps

    next_steps = await chat_steps(
        host.context.get_db(), "s", "c", event._cost_control_req_started_at, fixed_now
    )
    assert next_steps == []


@requires_chat
async def test_flush_error_does_not_abort_chat_steps(host):
    from cost_control.native_usage import chat_steps

    await create_tables(host, po.ChatRequestStat)
    now = datetime.now(UTC)
    async with host.context.get_db().get_db() as session:
        session.add(
            po.ChatRequestStat(
                created_at=now.replace(tzinfo=None),
                umo="s",
                conversation_id="c",
                plugin_id=None,
                status="completed",
                provider_id="main",
                provider_model="m",
                token_output=10,
                duration=0.1,
            )
        )
        await session.commit()

    async def broken_flush():
        raise TimeoutError("writer busy")

    db = host.context.get_db()
    db.chat_usage_writer = SimpleNamespace(flush=broken_flush)
    steps = await chat_steps(db, "s", "c", now - timedelta(seconds=1), now)
    assert len(steps) == 1
    assert steps[0].provider_id == "main"
