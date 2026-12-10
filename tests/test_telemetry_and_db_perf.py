"""回归测试：遥测精度修复与 supplement.db SQLite 性能/瘦身。

覆盖 4 项核心改动：
1. ``on_llm_request_tail`` 钩子优先级为 ``-2000000``（晚于其他低优先级改写钩子）；
2. 按线协议（Gemini ``google_schema()`` / Anthropic ``anthropic_schema()`` / OpenAI）
   哈希工具 schema，以及 AstrBot 自动 fallback 后的最终 ``provider_id`` / ``provider_model`` 归因；
3. SQLAlchemy ``sync_engine`` ``connect`` 监听器应用全部 6 项 SQLite PRAGMA，
   及 4 个复合索引消除 ``EXPLAIN QUERY PLAN`` 中的 ``USE TEMP B-TREE FOR ORDER BY``；
4. ``cache_events`` 紧凑结构化 diff（``<= 2KB``，保留尾部注入变更）与幂等分批
   ``compact_legacy_cache_events``（含 ``>90%`` 磁盘体积缩减、保留期裁剪、``ANALYZE`` /
   可选 ``VACUUM`` 与 ``max_rows`` 分片）。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from cost_control.cache_diag import (
    MAX_CACHE_EVENT_BLOB_CHARS,
    CacheDiagMixin,
    _format_tools,
    _json_size,
    compact_cache_event_blobs,
    detect_wire_protocol,
    diagnose_changes,
    extract_tools_wire_schema,
)
from cost_control.schedule import ScheduleMixin
from cost_control.store import StoreMixin
from cost_control.supplement import SupplementMixin

# ===== 辅助宿主 =====


class _StoreHost(StoreMixin):
    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir

    def get_data_dir(self) -> Path:
        return self._data_dir


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    host = _StoreHost(tmp_path)
    yield host
    if host._engine is not None:
        await host._engine.dispose()


class _FakeTool:
    def __init__(self, name: str, description: str, parameters: dict | None = None) -> None:
        self.name = name
        self.description = description
        self.parameters = parameters or {
            "type": "object",
            "properties": {"q": {"type": "string", "description": f"{name} query param"}},
            "required": ["q"],
        }


class _WireAwareToolSet:
    """模拟 AstrBot ToolSet，暴露 google_schema / anthropic_schema / openai_schema。"""

    def __init__(self, tools: list[_FakeTool], *, unsorted_google: bool = False) -> None:
        self.tools = list(tools)
        self.unsorted_google = unsorted_google
        self.calls: list[str] = []

    def __iter__(self):
        return iter(self.tools)

    def openai_schema(self) -> list[dict]:
        self.calls.append("openai")
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in sorted(self.tools, key=lambda x: x.name)
        ]

    def anthropic_schema(self) -> list[dict]:
        self.calls.append("anthropic")
        return [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters,
            }
            for t in sorted(self.tools, key=lambda x: x.name)
        ]

    def google_schema(self) -> dict:
        self.calls.append("google")
        ordered = self.tools if self.unsorted_google else sorted(self.tools, key=lambda x: x.name)
        decls = []
        for t in ordered:
            props = {}
            for k, v in (t.parameters.get("properties") or {}).items():
                props[k] = {
                    pk: pv
                    for pk, pv in v.items()
                    if pk not in ("default", "additionalProperties")
                }
            decls.append(
                {
                    "name": t.name,
                    "description": t.description,
                    "parameters": {"type": "object", "properties": props},
                }
            )
        return {"function_declarations": decls} if decls else {}


# ===== 1. 钩子优先级 -2000000 =====


def test_on_llm_request_tail_priority_is_minus_2000000():
    """验证真实注册到 AstrBot star_handlers_registry 的 tail 优先级为 -2000000。"""
    from astrbot.core.star.star_handler import EventType, star_handlers_registry

    root = Path(__file__).resolve().parents[1]
    pkg_name = "_cc_priority_verify"
    pkg = ModuleType(pkg_name)
    pkg.__path__ = [str(root)]
    sys.modules[pkg_name] = pkg
    sys.modules[f"{pkg_name}.cost_control"] = importlib.import_module("cost_control")
    for p in (root / "cost_control").glob("*.py"):
        if p.stem != "__init__":
            sys.modules[f"{pkg_name}.cost_control.{p.stem}"] = importlib.import_module(
                f"cost_control.{p.stem}"
            )
    before_ids = {id(h) for h in star_handlers_registry}
    try:
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", root / "main.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        registered = [
            h
            for h in star_handlers_registry.get_handlers_by_event_type(
                EventType.OnLLMRequestEvent, only_activated=False
            )
            if id(h) not in before_ids
        ]
        by_name = {h.handler_name: h.extras_configs.get("priority") for h in registered}
        assert by_name.get("on_llm_request_head") == 100000
        assert by_name.get("on_llm_request_tail") == -2000000
        assert by_name["on_llm_request_tail"] < -1000001
    finally:
        for h in list(star_handlers_registry):
            if id(h) not in before_ids:
                star_handlers_registry.remove(h)
        for key in list(sys.modules):
            if key == pkg_name or key.startswith(pkg_name + "."):
                del sys.modules[key]


# ===== 2A. 线协议工具 schema 哈希（Gemini / Anthropic / OpenAI） =====


def test_detect_wire_protocol_covers_gemini_anthropic_and_openai_families():
    assert detect_wire_protocol(provider_type="googlegenai_chat_completion") == "google"
    assert detect_wire_protocol(provider_type="gemini_custom") == "google"
    assert detect_wire_protocol(provider_type="anthropic_chat_completion") == "anthropic"
    assert detect_wire_protocol(provider_type="kimi_code") == "anthropic"
    assert detect_wire_protocol(provider_type="minimax_token_plan") == "anthropic"
    assert detect_wire_protocol(provider_type="xiaomi_token_plan") == "anthropic"
    assert detect_wire_protocol(provider_type="openai_chat_completion") == "openai"
    assert detect_wire_protocol(provider_type="openai_responses") == "openai"
    assert detect_wire_protocol(None) == "openai"

    class ProviderAnthropic:
        pass

    class CustomClaudeDerived(ProviderAnthropic):
        def meta(self):
            return SimpleNamespace(id="x", model="m", type="custom_relay")

    class ProviderGoogleGenAI:
        pass

    class CustomGeminiDerived(ProviderGoogleGenAI):
        def meta(self):
            return SimpleNamespace(id="g", model="gm", type="custom_relay")

    assert detect_wire_protocol(CustomClaudeDerived()) == "anthropic"
    assert detect_wire_protocol(CustomGeminiDerived()) == "google"


async def test_wire_schema_hashing_uses_provider_protocol_and_catches_gemini_order_drift():
    t_a = _FakeTool(
        "alpha",
        "desc a",
        {"type": "object", "properties": {"p": {"type": "string", "default": "v1"}}},
    )
    t_b = _FakeTool("beta", "desc b")

    gemini_prov = SimpleNamespace(
        meta=lambda: SimpleNamespace(
            id="gemini_primary", model="gemini-2.5-pro", type="googlegenai_chat_completion"
        )
    )
    saved_events: list[dict] = []

    class _DiagHost(CacheDiagMixin):
        def __init__(self, prov):
            self.context = SimpleNamespace(get_using_provider=lambda umo: prov)
            self.cfg = {}

        async def save_cache_event(self, record):
            saved_events.append(record)

    host = _DiagHost(gemini_prov)
    ts1 = _WireAwareToolSet([t_a, t_b], unsorted_google=True)
    ts2 = _WireAwareToolSet([t_b, t_a], unsorted_google=True)
    req1 = SimpleNamespace(
        system_prompt="sys", func_tool=ts1, contexts=[{"role": "user", "content": "hi"}]
    )
    req2 = SimpleNamespace(
        system_prompt="sys", func_tool=ts2, contexts=[{"role": "user", "content": "hi"}]
    )

    await host.run_cache_diag(req1, "group:1")
    events = await host.run_cache_diag(req2, "group:1")
    assert ts1.calls == ["google"]
    assert ts2.calls == ["google"]
    assert any(e["type"] == "tools_change" for e in events)
    tools_ev = next(e for e in events if e["type"] == "tools_change")
    assert tools_ev["after"]["tools_diff_summary"]["reordered"] is True

    # Gemini 忽略会被 google_schema 剥离的 OpenAI 专有字段（无误报）
    t_a_alt = _FakeTool(
        "alpha",
        "desc a",
        {"type": "object", "properties": {"p": {"type": "string", "default": "v2"}}},
    )
    ts3 = _WireAwareToolSet([t_b, t_a_alt], unsorted_google=True)
    events_noop = await host.run_cache_diag(
        SimpleNamespace(
            system_prompt="sys", func_tool=ts3, contexts=[{"role": "user", "content": "hi"}]
        ),
        "group:1",
    )
    assert not any(e["type"] == "tools_change" for e in events_noop)

    anth_prov = SimpleNamespace(
        meta=lambda: SimpleNamespace(
            id="claude-1", model="claude", type="anthropic_chat_completion"
        )
    )
    ts_anth = _WireAwareToolSet([t_a, t_b])
    sig_anth = host._context_signature(
        SimpleNamespace(system_prompt="s", func_tool=ts_anth, contexts=[]),
        provider=anth_prov,
    )
    assert ts_anth.calls == ["anthropic"]
    assert sig_anth["wire_protocol"] == "anthropic"
    assert sig_anth["tools_hash"]

    oai_prov = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="oai-1", model="gpt-5", type="openai_chat_completion")
    )
    ts_oai = _WireAwareToolSet([t_a, t_b])
    sig_oai = host._context_signature(
        SimpleNamespace(system_prompt="s", func_tool=ts_oai, contexts=[]),
        provider=oai_prov,
    )
    assert ts_oai.calls == ["openai"]
    assert sig_oai["wire_protocol"] == "openai"
    assert sig_oai["tools_hash"] != sig_anth["tools_hash"]

    only_openai = SimpleNamespace(
        openai_schema=lambda: [{"type": "function", "function": {"name": "x"}}]
    )
    assert extract_tools_wire_schema(only_openai, "google") == [
        {"type": "function", "function": {"name": "x"}}
    ]


# ===== 2B. Fallback 实际执行 Provider 归因（原生 ChatRequestStat + 响应回退） =====


async def test_fallback_provider_attribution_via_chat_request_stats_and_cost():
    """AstrBot 触发 fallback 后，通过原生 ChatRequestStat 归因到实际执行的备用 Provider 并计费。"""
    from astrbot.core.db.po import ChatRequestStat

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: SQLModel.metadata.create_all(
                    c, tables=[ChatRequestStat.__table__], checkfirst=True
                )
            )
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        primary_provider = SimpleNamespace(
            provider_config={"id": "gemini_primary"},
            meta=lambda: SimpleNamespace(id="gemini_primary", model="gemini-2.5-pro"),
            get_model=lambda: "gemini-2.5-pro",
        )

        class _Host(SupplementMixin):
            def __init__(self):
                self.context = SimpleNamespace(
                    get_using_provider=lambda umo: primary_provider,
                    get_db=lambda: SimpleNamespace(get_db=maker),
                )

            def get_pricing(self):
                return {
                    "user": {
                        "gemini_primary": {
                            "mode": "per_token",
                            "input": 10.0,
                            "output": 30.0,
                        },
                        "gemini_fallback": {
                            "mode": "per_token",
                            "input": 1.0,
                            "output": 2.0,
                        },
                    }
                }

        host = _Host()
        event = SimpleNamespace(unified_msg_origin="group:demo-1")
        req = SimpleNamespace(
            model="gemini-2.5-pro-override",
            conversation=SimpleNamespace(cid="conv-fb-1"),
        )
        host.record_request_provider(event, req)

        # 模拟主模型失败后 AstrBot 切换到 fallback_provider 并完成请求
        now = datetime.now(UTC)
        async with maker() as session:
            session.add_all(
                [
                    ChatRequestStat(
                        created_at=now - timedelta(milliseconds=200),
                        provider_id="gemini_primary",
                        provider_model="gemini-2.5-pro-override",
                        umo="group:demo-1",
                        conversation_id="conv-fb-1",
                        plugin_id=None,
                        status="error",
                        token_input_other=None,
                        token_input_cached=None,
                        token_output=None,
                        duration=0.2,
                    ),
                    ChatRequestStat(
                        created_at=now,
                        provider_id="gemini_fallback",
                        provider_model="gemini-2.5-flash",
                        umo="group:demo-1",
                        conversation_id="conv-fb-1",
                        plugin_id=None,
                        status="completed",
                        token_input_other=1_000_000,
                        token_input_cached=0,
                        token_output=0,
                        duration=1.1,
                    ),
                ]
            )
            await session.commit()

        resp = SimpleNamespace(
            id="resp-fb",
            usage=SimpleNamespace(input_other=1_000_000, input_cached=0, output=0),
            raw_completion=None,
        )
        record = await host.collect_response(event, resp)

        assert record["conversation_id"] == "conv-fb-1"
        assert record["provider_id"] == "gemini_fallback"
        assert record["provider_model"] == "gemini-2.5-flash"
        # 必须按 fallback 的单价 ($1/1M) 计费，而非主模型的 $10/1M
        assert record["cost_amount"] == pytest.approx(1.0)
    finally:
        await engine.dispose()


async def test_primary_execution_preserves_explicit_req_model_override():
    """未发生 fallback 且仍在主 provider 上时，保留 req.model 显式覆盖。"""
    from astrbot.core.db.po import ChatRequestStat

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: SQLModel.metadata.create_all(
                    c, tables=[ChatRequestStat.__table__], checkfirst=True
                )
            )
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        primary_provider = SimpleNamespace(
            provider_config={"id": "prov-main"},
            meta=lambda: SimpleNamespace(id="prov-main", model="default-model"),
            get_model=lambda: "default-model",
        )

        class _Host(SupplementMixin):
            def __init__(self):
                self.context = SimpleNamespace(
                    get_using_provider=lambda umo: primary_provider,
                    get_db=lambda: SimpleNamespace(get_db=maker),
                )

            def get_pricing(self):
                return {"user": {"prov-main|override-model": {"mode": "per_turn", "price": 0.5}}}

        host = _Host()
        event = SimpleNamespace(unified_msg_origin="priv:1")
        host.record_request_provider(
            event,
            SimpleNamespace(model="override-model", conversation=SimpleNamespace(cid="conv-p1")),
        )
        async with maker() as session:
            session.add(
                ChatRequestStat(
                    created_at=datetime.now(UTC),
                    provider_id="prov-main",
                    provider_model="default-model",
                    umo="priv:1",
                    conversation_id="conv-p1",
                    plugin_id=None,
                    status="completed",
                    token_input_other=10,
                    token_input_cached=0,
                    token_output=5,
                    duration=0.4,
                )
            )
            await session.commit()

        rec = await host.collect_response(
            event,
            SimpleNamespace(id="r1", usage=SimpleNamespace(input_other=10, input_cached=0, output=5)),
        )
        assert rec["provider_id"] == "prov-main"
        assert rec["provider_model"] == "override-model"
        assert rec["cost_amount"] == pytest.approx(0.5)
    finally:
        await engine.dispose()


async def test_fallback_provider_attribution_from_response_field_without_db():
    """旧版 AstrBot 或无 ChatRequestStat 时，响应对象显式携带 provider_id 仍可正确归因。"""
    primary_provider = SimpleNamespace(
        provider_config={"id": "prov-main"},
        meta=lambda: SimpleNamespace(id="prov-main", model="m-main"),
    )

    class _Host(SupplementMixin):
        def __init__(self):
            self.context = SimpleNamespace(get_using_provider=lambda umo: primary_provider)

        def get_pricing(self):
            return {
                "user": {
                    "prov-main": {"mode": "per_turn", "price": 10.0},
                    "prov-fb": {"mode": "per_turn", "price": 1.5},
                }
            }

    host = _Host()
    event = SimpleNamespace(unified_msg_origin="u1")
    host.record_request_provider(event, SimpleNamespace(model="m-main"))
    resp = SimpleNamespace(
        id="r-fb",
        provider_id="prov-fb",
        provider_model="m-fb",
        usage=SimpleNamespace(input_other=100, input_cached=0, output=10),
        raw_completion=None,
    )
    rec = await host.collect_response(event, resp)
    assert rec["provider_id"] == "prov-fb"
    assert rec["provider_model"] == "m-fb"
    assert rec["cost_amount"] == pytest.approx(1.5)


# ===== 3. SQLite connect PRAGMA 监听器 + 复合索引 EXPLAIN QUERY PLAN =====


@pytest.mark.asyncio
async def test_sqlite_connect_listener_applies_all_pragmas_on_every_pooled_connection(store):
    await store.init_store()
    assert store._engine is not None

    async with store._engine.connect() as conn1, store._engine.connect() as conn2:
        for conn in (conn1, conn2):
            jm = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
            sync = (await conn.execute(text("PRAGMA synchronous"))).scalar()
            bt = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
            ts = (await conn.execute(text("PRAGMA temp_store"))).scalar()
            cs = (await conn.execute(text("PRAGMA cache_size"))).scalar()
            jsl = (await conn.execute(text("PRAGMA journal_size_limit"))).scalar()

            assert str(jm).lower() == "wal"
            assert int(sync) == 1  # NORMAL
            assert int(bt) == 30000
            assert int(ts) == 2  # MEMORY
            assert int(cs) == -8000
            assert int(jsl) == 16777216


@pytest.mark.asyncio
async def test_composite_indexes_eliminate_temp_btree_on_fresh_and_legacy_db(tmp_path: Path):
    """验证新库与迁移后的旧库均创建复合索引，且 EXPLAIN QUERY PLAN 零 USE TEMP B-TREE。"""
    db_path = tmp_path / "supplement.db"
    with sqlite3.connect(db_path) as raw:
        raw.execute(
            """CREATE TABLE cost_supplements (
                id INTEGER PRIMARY KEY, umo TEXT, provider_id TEXT,
                provider_model TEXT, conversation_id TEXT, response_id TEXT,
                token_input_other INTEGER DEFAULT 0, token_input_cached INTEGER DEFAULT 0,
                token_output INTEGER DEFAULT 0, cache_creation INTEGER, cache_read INTEGER,
                raw_usage TEXT, injection_total INTEGER, attribution TEXT, created_at DATETIME
            )"""
        )
        raw.execute(
            """CREATE TABLE cache_events (
                id INTEGER PRIMARY KEY, umo TEXT, type TEXT, severity TEXT,
                detail TEXT, before TEXT, after TEXT, created_at DATETIME
            )"""
        )
        raw.execute("CREATE INDEX ix_cost_supplements_umo ON cost_supplements (umo)")
        raw.execute(
            "CREATE INDEX ix_cost_supplements_provider_id ON cost_supplements (provider_id)"
        )
        raw.execute("CREATE INDEX ix_cost_supplements_created_at ON cost_supplements (created_at)")
        raw.execute("CREATE INDEX ix_cache_events_umo ON cache_events (umo)")
        raw.execute("CREATE INDEX ix_cache_events_type ON cache_events (type)")
        raw.execute("CREATE INDEX ix_cache_events_created_at ON cache_events (created_at)")
        raw.commit()

    host = _StoreHost(tmp_path)
    try:
        await host.init_store()
        base = datetime(2026, 12, 1, tzinfo=UTC)
        for i in range(30):
            await host.save_supplement(
                {
                    "umo": f"u{i % 3}",
                    "provider_id": f"p{i % 2}",
                    "token_input_other": 100 + i,
                    "created_at": base + timedelta(minutes=i),
                }
            )
            await host.save_cache_event(
                {
                    "umo": f"u{i % 3}",
                    "type": "tools_change" if i % 2 == 0 else "system_prompt_change",
                    "detail": f"ev-{i}",
                    "created_at": base + timedelta(minutes=i),
                }
            )
        async with host._engine.begin() as conn:
            await conn.execute(text("ANALYZE"))

        checks = [
            (
                "SELECT * FROM cost_supplements WHERE umo = 'u1' ORDER BY created_at DESC LIMIT 50",
                "ix_cost_supplements_umo_created_at",
            ),
            (
                "SELECT * FROM cost_supplements WHERE provider_id = 'p1' "
                "ORDER BY created_at DESC LIMIT 50",
                "ix_cost_supplements_provider_created_at",
            ),
            (
                "SELECT * FROM cache_events WHERE umo = 'u1' ORDER BY created_at DESC LIMIT 50",
                "ix_cache_events_umo_created_at",
            ),
            (
                "SELECT * FROM cache_events WHERE type = 'tools_change' "
                "ORDER BY created_at DESC LIMIT 50",
                "ix_cache_events_type_created_at",
            ),
            (
                "SELECT * FROM cost_supplements WHERE umo = 'u1' AND created_at >= '2026-12-01' "
                "ORDER BY created_at DESC LIMIT 50",
                "ix_cost_supplements_umo_created_at",
            ),
            (
                "SELECT * FROM cost_supplements WHERE provider_id = 'p1' "
                "AND created_at >= '2026-12-01' ORDER BY created_at DESC LIMIT 50",
                "ix_cost_supplements_provider_created_at",
            ),
        ]
        async with host._engine.connect() as conn:
            for sql, expected_idx in checks:
                rows = (await conn.execute(text(f"EXPLAIN QUERY PLAN {sql}"))).all()
                plan_text = " | ".join(str(r[3]) for r in rows)
                assert "TEMP B-TREE" not in plan_text.upper(), (
                    f"Unexpected TEMP B-TREE for {sql}: {plan_text}"
                )
                assert expected_idx in plan_text, f"Expected {expected_idx} in {plan_text}"

        typed = await host.query_cache_events(event_type="tools_change", limit=10)
        assert len(typed) == 10
        assert all(r.type == "tools_change" for r in typed)
    finally:
        await host.close_store()


# ===== 4. cache_events 紧凑 diff 与历史库压缩 (>90% 体积缩减) =====


def _build_large_tools_text(tool_count: int = 100, *, extra_tool: str | None = None) -> str:
    tools = [
        _FakeTool(
            f"plugin_tool_{i:03d}",
            f"工具 {i} 的详细说明，包含调用条件与返回格式描述 " + ("说明" * 35),
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "查询参数描述 " + ("参数" * 30)},
                    "limit": {"type": "integer", "description": "返回数量上限 " + ("限制" * 20)},
                    "scope": {"type": "string", "description": "作用域标识 " + ("范围" * 20)},
                },
                "required": ["query"],
            },
        )
        for i in range(tool_count)
    ]
    if extra_tool:
        tools.append(_FakeTool(extra_tool, "动态新增的单个工具"))
    return _format_tools(tools)


def test_diagnose_changes_keeps_large_tools_and_system_diffs_under_2kb():
    old_tools = _build_large_tools_text(100)
    new_tools = _build_large_tools_text(100, extra_tool="dynamic_new_tool")
    assert len(old_tools.encode("utf-8")) > 40_000

    base_sys_lines = [f"第 {i:03d} 条稳定规则：" + ("规范内容" * 12) for i in range(400)]
    old_sys = "\n".join(base_sys_lines + ["末尾动态块：version=1"])
    new_sys = "\n".join(base_sys_lines + ["末尾动态块：version=2"])
    assert len(old_sys.encode("utf-8")) > 35_000

    last = {
        "history_len": 10,
        "system_hash": "sys_old",
        "tools_hash": "tools_old",
        "contexts_hashes": ["h"] * 10,
        "system_text": old_sys,
        "tools_text": old_tools,
    }
    cur = {
        "history_len": 10,
        "system_hash": "sys_new",
        "tools_hash": "tools_new",
        "contexts_hashes": ["h"] * 10,
        "system_text": new_sys,
        "tools_text": new_tools,
    }
    events = diagnose_changes(cur, last, {})
    by_type = {e["type"]: e for e in events}
    assert "tools_change" in by_type
    assert "system_prompt_change" in by_type

    t_ev = by_type["tools_change"]
    assert _json_size(t_ev["before"]) <= MAX_CACHE_EVENT_BLOB_CHARS
    assert _json_size(t_ev["after"]) <= MAX_CACHE_EVENT_BLOB_CHARS
    summary = t_ev["after"]["tools_diff_summary"]
    assert summary["before_count"] == 100
    assert summary["after_count"] == 101
    assert summary["added"] == ["dynamic_new_tool"]
    assert "dynamic_new_tool" in t_ev["after"]["tools_text"]
    assert "plugin_tool_000" not in t_ev["after"]["tools_text"]

    s_ev = by_type["system_prompt_change"]
    assert _json_size(s_ev["before"]) <= MAX_CACHE_EVENT_BLOB_CHARS
    assert _json_size(s_ev["after"]) <= MAX_CACHE_EVENT_BLOB_CHARS
    sys_diff = s_ev["after"]["system_diff"]
    assert len(sys_diff) <= 10
    assert any(d["op"] == "-" and "version=1" in d["text"] for d in sys_diff)
    assert any(d["op"] == "+" and "version=2" in d["text"] for d in sys_diff)


@pytest.mark.asyncio
async def test_compact_legacy_cache_events_shrinks_db_over_90_percent_and_is_idempotent(
    store: _StoreHost,
):
    await store.init_store()
    db_path = store.get_data_dir() / "supplement.db"

    old_tools = _build_large_tools_text(100)
    new_tools = _build_large_tools_text(100, extra_tool="extra_tool_v2")
    padded_sys_diff = [
        {"op": " ", "text": f"稳定前缀第 {j:03d} 行：" + ("角色设定文本" * 18)}
        for j in range(148)
    ] + [
        {"op": "-", "text": "旧表达规则 context_at=2026-12-04"},
        {"op": "+", "text": "新表达规则 context_at=2026-12-05"},
    ]

    legacy_tools_before = json.dumps(
        {
            "history_len": 20,
            "system_hash": "sh1",
            "tools_hash": "th1",
            "contexts_count": 20,
            "tools_text": old_tools,
        },
        ensure_ascii=False,
    )
    legacy_tools_after = json.dumps(
        {
            "history_len": 20,
            "system_hash": "sh1",
            "tools_hash": "th2",
            "contexts_count": 20,
            "tools_text": new_tools,
        },
        ensure_ascii=False,
    )
    legacy_sys_before = json.dumps(
        {"history_len": 20, "system_hash": "s1", "tools_hash": "t1", "contexts_count": 20},
        ensure_ascii=False,
    )
    legacy_sys_after = json.dumps(
        {
            "history_len": 20,
            "system_hash": "s2",
            "tools_hash": "t1",
            "contexts_count": 20,
            "system_diff": padded_sys_diff,
        },
        ensure_ascii=False,
    )

    now = datetime.now(UTC)
    recent_ts = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    expired_ts = (now - timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")

    insert_sql = (
        "INSERT INTO cache_events "
        "(umo, type, severity, detail, before, after, created_at) "
        "VALUES (:u, :t, :sev, :d, :b, :a, :ts)"
    )
    async with store._engine.begin() as conn:
        for i in range(30):
            await conn.execute(
                text(insert_sql),
                {
                    "u": f"g:{i % 2}",
                    "t": "tools_change",
                    "sev": "medium",
                    "d": "工具变化",
                    "b": legacy_tools_before,
                    "a": legacy_tools_after,
                    "ts": recent_ts,
                },
            )
        for i in range(30):
            await conn.execute(
                text(insert_sql),
                {
                    "u": f"g:{i % 2}",
                    "t": "system_prompt_change",
                    "sev": "high",
                    "d": "sys 变化",
                    "b": legacy_sys_before,
                    "a": legacy_sys_after,
                    "ts": recent_ts,
                },
            )
        for _ in range(8):
            await conn.execute(
                text(insert_sql),
                {
                    "u": "g:old",
                    "t": "tools_change",
                    "sev": "medium",
                    "d": "过期旧事件",
                    "b": legacy_tools_before,
                    "a": legacy_tools_after,
                    "ts": expired_ts,
                },
            )
        for _ in range(5):
            await conn.execute(
                text(insert_sql),
                {
                    "u": "g:ok",
                    "t": "context_reset",
                    "sev": "high",
                    "d": "重置",
                    "b": legacy_sys_before,
                    "a": legacy_sys_before,
                    "ts": recent_ts,
                },
            )

    async with store._engine.connect() as conn:
        auto = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await auto.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))

    size_before = db_path.stat().st_size
    assert size_before > 3_000_000

    partial = await store.compact_legacy_cache_events(
        max_age_days=30,
        max_blob_chars=2048,
        batch_size=5,
        max_rows=10,
        run_analyze=False,
        run_vacuum=False,
    )
    assert partial["deleted"] == 8
    assert partial["scanned"] == 10
    assert partial["compacted"] == 10
    assert partial["has_more"] is True
    assert partial["vacuumed"] is False

    full = await store.compact_legacy_cache_events(
        max_age_days=30,
        max_blob_chars=2048,
        batch_size=20,
        run_analyze=True,
        run_vacuum=True,
    )
    assert full["deleted"] == 0
    assert full["compacted"] == 50
    assert full["has_more"] is False
    assert full["analyzed"] is True
    assert full["vacuumed"] is True
    assert full["bytes_saved"] > 0

    wal_path = Path(str(db_path) + "-wal")
    size_after = db_path.stat().st_size + (wal_path.stat().st_size if wal_path.exists() else 0)
    reduction_pct = (1.0 - size_after / size_before) * 100.0
    assert reduction_pct > 90.0, (
        f"Expected >90% DB reduction, got {reduction_pct:.2f}% ({size_before} -> {size_after})"
    )

    async with store._engine.connect() as conn:
        max_sizes = (
            await conn.execute(
                text(
                    "SELECT MAX(LENGTH(CAST(COALESCE(before,'') AS BLOB))), "
                    "MAX(LENGTH(CAST(COALESCE(after,'') AS BLOB))), COUNT(*) "
                    "FROM cache_events"
                )
            )
        ).one()
        assert int(max_sizes[0]) <= 2048
        assert int(max_sizes[1]) <= 2048
        assert int(max_sizes[2]) == 65
        stat1_rows = (await conn.execute(text("SELECT COUNT(*) FROM sqlite_stat1"))).scalar()
        assert int(stat1_rows or 0) > 0

    tools_rows = await store.query_cache_events(event_type="tools_change", limit=1)
    assert tools_rows
    assert tools_rows[0].after["tools_diff_summary"]["added"] == ["extra_tool_v2"]
    assert tools_rows[0].after["tools_diff_summary"]["compacted"] is True

    sys_rows = await store.query_cache_events(event_type="system_prompt_change", limit=1)
    assert sys_rows
    assert sys_rows[0].after["diff_summary"]["compacted"] is True
    assert any(
        d["op"] == "+" and "2026-12-05" in d["text"]
        for d in sys_rows[0].after["system_diff"]
    )

    second = await store.compact_legacy_cache_events(
        max_age_days=30, max_blob_chars=2048, run_analyze=True, run_vacuum=False
    )
    assert second["deleted"] == 0
    assert second["scanned"] == 0
    assert second["compacted"] == 0


@pytest.mark.asyncio
async def test_save_cache_event_guards_against_oversized_direct_writes(store: _StoreHost):
    huge = _build_large_tools_text(100)
    await store.save_cache_event(
        {
            "umo": "direct:1",
            "type": "tools_change",
            "detail": "direct write",
            "before": {"tools_hash": "a", "tools_text": huge},
            "after": {"tools_hash": "b", "tools_text": huge + "\n[new_tool] added"},
        }
    )
    rows = await store.query_cache_events(umo="direct:1", limit=1)
    assert len(rows) == 1
    assert _json_size(rows[0].before) <= MAX_CACHE_EVENT_BLOB_CHARS
    assert _json_size(rows[0].after) <= MAX_CACHE_EVENT_BLOB_CHARS


@pytest.mark.asyncio
async def test_schedule_cleanup_old_runs_bounded_compaction_without_vacuum():
    calls: list[dict] = []

    class _Host(ScheduleMixin):
        cfg = {"schedule": {"retain_days": 60}}

        async def cleanup_old_supplements(self, before):
            return 3

        async def compact_legacy_cache_events(self, max_age_days=None, max_blob_chars=2048, **kw):
            calls.append({"max_age_days": max_age_days, "max_blob_chars": max_blob_chars, **kw})
            return {"deleted": 0, "compacted": 2, "bytes_saved": 100000}

    host = _Host()
    await host.cleanup_old()
    assert len(calls) == 1
    assert calls[0]["max_age_days"] == 60
    assert calls[0]["max_blob_chars"] == 2048
    assert calls[0]["max_rows"] == 2000
    assert calls[0]["run_analyze"] is True
    assert calls[0]["run_vacuum"] is False


def test_compact_cache_event_blobs_is_idempotent_noop_for_small_payloads():
    b = {"history_len": 5, "system_hash": "a", "tools_hash": "b", "contexts_count": 5}
    a = {"history_len": 5, "system_hash": "a", "tools_hash": "c", "contexts_count": 5}
    nb, na, changed = compact_cache_event_blobs("tools_change", b, a, max_blob_chars=2048)
    assert changed is False
    assert nb == b and na == a
