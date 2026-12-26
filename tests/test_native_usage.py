"""用真实宿主模型和隔离的 SQLite 库验证 4.30 升级前后的统计。"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from astrbot.core.db import po
from astrbot.core.star.star_manager import PluginManager
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from cost_control.budget import BudgetMixin
from cost_control.commands import CommandsMixin
from cost_control.store import StoreMixin
from cost_control.supplement import SupplementMixin
from cost_control.usage_query import UsageQueryMixin

requires_chat = pytest.mark.skipif(
    not hasattr(po, "ChatRequestStat"), reason="宿主尚未引入请求级用量表"
)


def test_dashboard_metadata():
    root = Path(__file__).resolve().parents[1]
    meta = PluginManager._load_plugin_metadata(str(root))
    assert meta.name == "astrbot_plugin_cost_control"
    assert (root / "pages/dashboard/index.html").is_file()
    if hasattr(meta, "views"):
        assert any(view.name == "dashboard" for view in meta.views)


class _Host(UsageQueryMixin, StoreMixin, SupplementMixin, BudgetMixin, CommandsMixin):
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
