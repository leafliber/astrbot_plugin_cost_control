"""``SupplementMixin`` 单测：验证 ``_extract_cache`` 对各 provider 的解析（纯函数）。"""

from types import SimpleNamespace

import pytest

from cost_control.supplement import (
    SupplementMixin,
    _extract_billing_context,
    _extract_cache,
)


def test_extract_cache_none_raw():
    cc, cr, raw, cc1h = _extract_cache(None)
    assert cc is None
    assert cr is None
    assert raw is None
    assert cc1h is None


def test_extract_cache_anthropic():
    usage = SimpleNamespace(
        cache_creation_input_tokens=100,
        cache_read_input_tokens=200,
        input_tokens=1000,
        output_tokens=500,
    )
    cc, cr, _, cc1h = _extract_cache(SimpleNamespace(usage=usage))
    assert cc == 100
    assert cr == 200
    assert cc1h is None  # 无 cache_creation 细分对象


def test_extract_cache_anthropic_1h_breakdown_object():
    """Anthropic usage.cache_creation.ephemeral_1h_input_tokens（CacheCreation 对象）。"""
    usage = SimpleNamespace(
        cache_creation_input_tokens=1000,
        cache_read_input_tokens=0,
        cache_creation=SimpleNamespace(
            ephemeral_5m_input_tokens=400, ephemeral_1h_input_tokens=600
        ),
    )
    cc, cr, _, cc1h = _extract_cache(SimpleNamespace(usage=usage))
    assert cc == 1000
    assert cr == 0
    assert cc1h == 600


def test_extract_cache_anthropic_1h_breakdown_dict():
    """dict 形态的 cache_creation 细分（部分兼容层 / 反序列化路径）。"""
    usage = SimpleNamespace(
        cache_creation_input_tokens=300,
        cache_creation={"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 300},
    )
    cc, _, _, cc1h = _extract_cache(SimpleNamespace(usage=usage))
    assert cc == 300
    assert cc1h == 300


def test_extract_cache_openai_prompt_tokens_details():
    ptd = SimpleNamespace(cached_tokens=150)
    usage = SimpleNamespace(prompt_tokens_details=ptd, prompt_tokens=1000)
    cc, cr, _, cc1h = _extract_cache(SimpleNamespace(usage=usage))
    assert cc is None
    assert cr == 150
    assert cc1h is None


def test_extract_cache_openai_responses_input_tokens_details():
    # openai_responses 供应商的 raw_completion.usage 是 ResponseUsage：
    # input_tokens / output_tokens / input_tokens_details.cached_tokens
    itd = SimpleNamespace(cached_tokens=150)
    usage = SimpleNamespace(
        input_tokens=1000,
        output_tokens=500,
        input_tokens_details=itd,
        output_tokens_details=SimpleNamespace(reasoning_tokens=99),
    )
    cc, cr, _, cc1h = _extract_cache(SimpleNamespace(usage=usage))
    assert cc is None
    assert cr == 150
    assert cc1h is None


def test_extract_cache_deepseek_hit_only_no_creation_mapping():
    # DeepSeek miss token 已在 TokenUsage.input_other（AstrBot openai_source：
    # input_other = prompt_tokens - cached，DeepSeek 无 prompt_tokens_details 故
    # cached=0、input_other=hit+miss）。miss 若再映射 cache_creation 会按
    # input + cache_creation 双重计费（≈2 倍），且 DeepSeek 缓存本无写入费。
    usage = SimpleNamespace(prompt_cache_hit_tokens=80, prompt_cache_miss_tokens=20)
    cc, cr, _, cc1h = _extract_cache(SimpleNamespace(usage=usage))
    assert cr == 80
    assert cc is None  # miss 绝不冒充 cache_creation
    assert cc1h is None


def test_extract_cache_google_usage_metadata():
    um = SimpleNamespace(cached_content_token_count=300)
    cc, cr, raw, cc1h = _extract_cache(SimpleNamespace(usage_metadata=um))
    assert cc is None
    assert cr == 300
    assert cc1h is None


def test_extract_cache_no_usage():
    cc, cr, raw, cc1h = _extract_cache(SimpleNamespace())
    assert cc is None
    assert cr is None
    assert raw is None
    assert cc1h is None


# ===== request_id 采集（ensure_request_id 生成 + _read_request_id 读回）=====


def test_ensure_request_id_generates_once():
    from cost_control.supplement import SupplementMixin

    # ensure_request_id 不引用 self，传任意实例作 self 即可
    event = SimpleNamespace()
    SupplementMixin.ensure_request_id(object(), event)  # type: ignore[arg-type]
    rid1 = getattr(event, "_cost_control_request_id", None)
    assert rid1 and rid1.startswith("cc_")
    # 第二次调用幂等：不覆盖已有值
    SupplementMixin.ensure_request_id(object(), event)  # type: ignore[arg-type]
    assert getattr(event, "_cost_control_request_id", None) == rid1


def test_read_request_id_reads_back():
    from cost_control.supplement import _read_request_id

    event = SimpleNamespace(_cost_control_request_id="cc_abc123")
    assert _read_request_id(event) == "cc_abc123"


def test_read_request_id_none_when_absent():
    from cost_control.supplement import _read_request_id

    assert _read_request_id(SimpleNamespace()) is None


# ===== 计费上下文（billing_context，全部取响应侧，归一化到 params 嵌套形态） =====


def test_extract_billing_context_service_tier_from_raw_attr():

    raw = SimpleNamespace(service_tier="priority")
    ctx = _extract_billing_context(raw)
    assert ctx["params"]["service_tier"] == "priority"


def test_extract_billing_context_service_tier_from_raw_dict():

    ctx = _extract_billing_context({"service_tier": "flex"})
    assert ctx["params"]["service_tier"] == "flex"


def test_extract_billing_context_cache_ttl_1h_from_response_breakdown():
    # 1h 缓存写唯一可得信号：响应侧 ephemeral_1h 细分（请求侧无 headers 可读）。
    ctx = _extract_billing_context(None, cache_creation_1h=600)
    assert ctx["params"]["cache_ttl_1h"] is True


def test_extract_billing_context_1h_zero_or_absent_not_flagged():
    assert _extract_billing_context(None, cache_creation_1h=0) == {}
    assert _extract_billing_context(None) == {}
    assert _extract_billing_context(SimpleNamespace()) == {}


def test_extract_billing_context_debug_logs_keys_only(caplog):
    import logging as _logging

    caplog.set_level(_logging.DEBUG, logger="cost_control.supplement")
    _extract_billing_context(SimpleNamespace(service_tier="flex"), cache_creation_1h=5)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "params_keys" in text
    assert "flex" not in text  # 只记字段名，绝不记值


# ===== collect_response 集成：billing_context 贯通到成本计算 =====


class _CollectHost(SupplementMixin):
    """最小宿主：绕开真实 context/store，只驱动 collect_response 逻辑。"""

    def __init__(self, pricing: dict) -> None:
        self.context = SimpleNamespace(
            # 返回带 meta() 的 provider（id=prov, model=m），走真实定价匹配链路
            get_using_provider=lambda umo: SimpleNamespace(
                meta=lambda: SimpleNamespace(id="prov", model="m")
            )
        )
        self._pricing = pricing

    def get_pricing(self) -> dict:
        return self._pricing

    def _get_umo(self, event: object) -> str:  # noqa: D102 - 继承签名
        return "session-1"


def test_collect_response_service_tier_flows_into_per_tier_cost():
    import asyncio

    user = {
        "prov": {
            "mode": "per_tier",
            "base": {"input": 1.0, "output": 2.0},
            "service_tiers": [{"match": "priority", "input_multiplier": 2.0}],
        }
    }
    host = _CollectHost({"user": user})
    resp = SimpleNamespace(
        id="r1",
        usage=SimpleNamespace(input_other=1_000_000, input_cached=0, output=0),
        raw_completion=SimpleNamespace(service_tier="priority"),
    )
    rec = asyncio.run(host.collect_response(SimpleNamespace(unified_msg_origin="u"), resp))
    # params 嵌套形态写入记录，供 tiered_expr 的 param() / per_tier 读取
    assert rec["billing_context"]["params"]["service_tier"] == "priority"
    # priority 倍率 2.0 生效：1M × 2.0 = $2
    assert rec["cost_amount"] == pytest.approx(2.0)


def test_collect_response_service_tier_flows_into_tiered_expr_param():
    import asyncio

    user = {
        "prov": {
            "mode": "tiered_expr",
            "expr": '(tier("std", p * (param("service_tier") == "fast" ? 4 : 2)))',
        }
    }
    host = _CollectHost({"user": user})
    resp = SimpleNamespace(
        id="r2",
        usage=SimpleNamespace(input_other=100_000, input_cached=0, output=0),
        # service_tier 来自响应侧（OpenAI ChatCompletion.service_tier）
        raw_completion=SimpleNamespace(service_tier="fast"),
    )
    rec = asyncio.run(host.collect_response(SimpleNamespace(unified_msg_origin="u"), resp))
    assert rec["billing_context"]["params"]["service_tier"] == "fast"
    # p=100000 × 4（fast） / 1M = $0.4，param() 必须读到响应侧 service_tier
    assert rec["cost_amount"] == pytest.approx(0.4)


def test_collect_response_anthropic_1h_cache_billed_via_cc1h():
    """响应侧 ephemeral_1h 细分 → cache_creation_1h / cache_ttl_1h / cc1h 变量计价。"""
    import asyncio

    user = {"prov": {"mode": "tiered_expr", "expr": 'tier("std", cc + cc1h * 2)'}}
    host = _CollectHost({"user": user})
    raw = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens=0,
            output_tokens=0,
            cache_creation_input_tokens=1_000_000,
            cache_read_input_tokens=0,
            cache_creation=SimpleNamespace(
                ephemeral_5m_input_tokens=400_000, ephemeral_1h_input_tokens=600_000
            ),
        )
    )
    resp = SimpleNamespace(
        id="r-1h",
        usage=SimpleNamespace(input_other=0, input_cached=0, output=0),
        raw_completion=raw,
    )
    rec = asyncio.run(host.collect_response(SimpleNamespace(unified_msg_origin="u"), resp))
    assert rec["cache_creation"] == 1_000_000
    # 1h 细分不落独立列；持久化形态是 billing_context 的 cache_ttl_1h 标志，
    # 金额在采集时已按 cc1h 价固化进 cost_amount。
    assert rec["billing_context"]["params"]["cache_ttl_1h"] is True
    # 5m 写 400k ×1 + 1h 写 600k ×2 = 1.6M token 单位 → $1.6
    assert rec["cost_amount"] == pytest.approx(1.6)


def test_collect_response_deepseek_miss_not_double_billed():
    """DeepSeek miss token 只按 input_other 收一次，不再冒充 cache_creation 加收。"""
    import asyncio

    user = {"prov": {"mode": "per_token", "input": 1.0, "input_cached": 0.1, "output": 2.0}}
    host = _CollectHost({"user": user})
    # AstrBot openai_source 映射：input_other = prompt_tokens - 0 = hit(80)+miss(20)
    resp = SimpleNamespace(
        id="r-ds",
        usage=SimpleNamespace(input_other=100, input_cached=0, output=0),
        raw_completion=SimpleNamespace(
            usage=SimpleNamespace(
                prompt_tokens=100,
                prompt_cache_hit_tokens=80,
                prompt_cache_miss_tokens=20,
            )
        ),
    )
    rec = asyncio.run(host.collect_response(SimpleNamespace(unified_msg_origin="u"), resp))
    assert rec["cache_read"] == 80
    assert rec["cache_creation"] is None
    assert rec["token_input_other"] == 20
    assert rec["token_input_cached"] == 80
    # miss 按输入价，hit 按缓存价，输入总量仍然是 100。
    assert rec["cost_amount"] == pytest.approx((20 + 80 * 0.1) / 1_000_000)


def test_collect_response_expr_failure_records_class_not_silent(caplog):
    import asyncio
    import logging as _logging

    user = {"prov": {"mode": "tiered_expr", "expr": "p * * c"}}  # 语法错误
    host = _CollectHost({"user": user})
    resp = SimpleNamespace(
        id="r3",
        usage=SimpleNamespace(input_other=10, input_cached=0, output=0),
        raw_completion=None,
    )
    # 失败降级路径要求 debug 级可定位日志（不含凭据/请求体）。
    caplog.set_level(_logging.DEBUG, logger="cost_control.cost")
    rec = asyncio.run(host.collect_response(SimpleNamespace(unified_msg_origin="u"), resp))
    assert rec["cost_amount"] is None  # 失败成本保留 NULL，禁止固化为假零值
    ctx = rec.get("billing_context") or {}
    assert ((ctx.get("params") or {}).get("expr_error")) == "SyntaxError"
    cost_records = [r for r in caplog.records if r.name == "cost_control.cost"]
    assert cost_records, "失败路径必须发出 cost_control.cost 日志"
    # 安全诊断必须停留在 DEBUG 级（不得升级为 WARNING/ERROR 打断计费主链路）。
    assert all(r.levelname == "DEBUG" for r in cost_records)
    text = "\n".join(r.getMessage() for r in cost_records)
    assert "class=SyntaxError" in text  # debug 日志含失败类别
    assert "p * * c" not in text  # 绝不记录表达式原文


def test_collect_response_missing_expr_sets_explicit_marker(caplog):
    """规则缺 expr 的降级路径同样要有显式 _expr_error/billing_context 标记与 debug 日志。"""
    import asyncio
    import logging as _logging

    host = _CollectHost({"user": {"prov": {"mode": "tiered_expr"}}})
    resp = SimpleNamespace(
        id="r5",
        usage=SimpleNamespace(input_other=7, input_cached=0, output=0),
        raw_completion=None,
    )
    caplog.set_level(_logging.DEBUG, logger="cost_control.cost")
    rec = asyncio.run(host.collect_response(SimpleNamespace(unified_msg_origin="u"), resp))
    assert rec["cost_amount"] is None
    ctx = rec.get("billing_context") or {}
    assert ((ctx.get("params") or {}).get("expr_error")) == "missing_expr"
    cost_records = [r for r in caplog.records if r.name == "cost_control.cost"]
    assert any("class=missing_expr" in r.getMessage() for r in cost_records)
    assert all(r.levelname == "DEBUG" for r in cost_records)


def test_collect_response_success_debug_logs_stay_safe(caplog):
    """求值成功路径的变量类别诊断必须是 DEBUG 且绝不泄漏表达式/用量数值。"""
    import asyncio
    import logging as _logging

    user = {"prov": {"mode": "tiered_expr", "expr": 'tier("std", p * 2)'}}
    host = _CollectHost({"user": user})
    resp = SimpleNamespace(
        id="r6",
        usage=SimpleNamespace(input_other=123_456, input_cached=2_000, output=999),
        raw_completion=None,
    )
    caplog.set_level(_logging.DEBUG, logger="cost_control.cost")
    rec = asyncio.run(host.collect_response(SimpleNamespace(unified_msg_origin="u"), resp))
    assert rec["cost_amount"] > 0
    cost_records = [r for r in caplog.records if r.name == "cost_control.cost"]
    assert any("tiered_expr 归一化变量" in r.getMessage() for r in cost_records)
    assert all(r.levelname == "DEBUG" for r in cost_records)
    text = "\n".join(r.getMessage() for r in cost_records)
    assert 'tier("std", p * 2)' not in text  # 表达式原文只出现在长度计数里
    assert "123456" not in text and "123_456" not in text  # 用量数值绝不入日志


def test_collect_response_created_datetime_reaches_time_funcs(monkeypatch):
    """collect_response 固化的 created_at 是 datetime；时间函数（IANA 时区）必须能用。

    PR#10 #4：时间函数只认 epoch 导致时段倍率全部回退当前时刻——这里用固定时刻的
    month() 分支证明 datetime 被真正消费。
    """
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace as NS

    import cost_control.supplement as supplement_mod

    fixed = datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)  # 上海 2023-11-15 06:13
    monkeypatch.setattr(supplement_mod, "datetime", NS(now=lambda tz=None: fixed))

    user = {
        "prov": {
            "mode": "tiered_expr",
            # 用可求值分支探测 IANA 时区下的日期：11 月 ×3，否则 ×1
            "expr": (
                'tier("t", p * (month("Asia/Shanghai") == 11 '
                '? day("Asia/Shanghai") == 15 ? 3 : 1 : 1))'
            ),
        }
    }
    host = _CollectHost({"user": user})
    resp = NS(
        id="r4",
        usage=NS(input_other=100_000, input_cached=0, output=0),
        raw_completion=None,
    )
    rec = asyncio.run(host.collect_response(NS(unified_msg_origin="u"), resp))
    # p=100k × 3 → $0.3；若 datetime 未被消费则回退 now()（非 2023-11）得 ×1
    assert rec["cost_amount"] == pytest.approx(0.3)


def test_cache_dict_payload_and_invalid_field_do_not_hide_valid_usage():
    raw = {
        "usage": {
            "cache_creation_input_tokens": "bad",
            "cache_read_input_tokens": 250,
            "cache_creation": {"ephemeral_1h_input_tokens": 100},
        }
    }
    cc, cr, usage, cc1h = _extract_cache(raw)
    assert (cc, cr, cc1h) == (None, 250, 100)
    assert usage == raw["usage"]
    assert _extract_cache({"usage": {"input_tokens_details": {"cached_tokens": 123}}})[1] == 123


def test_usage_normalization_preserves_totals_and_existing_cache_breakdown():
    from cost_control.supplement import _normalize_usage

    assert _normalize_usage(SimpleNamespace(input_other=100, input_cached=0, output=5), 80) == (
        20,
        80,
        5,
    )
    assert _normalize_usage(SimpleNamespace(input_other=20, input_cached=80, output=5), 80) == (
        20,
        80,
        5,
    )
    assert _normalize_usage(SimpleNamespace(input_other=20, input_cached=0), 80) == (20, 0, 0)


async def test_response_uses_requested_model_and_provider_snapshot():
    host = _CollectHost(
        {
            "user": {
                "prov|override": {"mode": "per_turn", "price": 2},
                "changed": {"mode": "per_turn", "price": 99},
            }
        }
    )
    event = SimpleNamespace()
    host.record_request_provider(event, SimpleNamespace(model="override"))
    host.context.get_using_provider = lambda umo: SimpleNamespace(
        meta=lambda: SimpleNamespace(id="changed", model="other-model")
    )
    record = await host.collect_response(event, SimpleNamespace(raw_completion={"id": "raw-id"}))
    assert record["provider_id"] == "prov"
    assert record["provider_model"] == "override"
    assert record["cost_amount"] == 2
    assert record["response_id"] == "raw-id"


def test_supplement_has_no_active_agent_runners_import():
    """回归：supplement.py 必须完全移除 AstrBot 4.30 已删除的 _ACTIVE_AGENT_RUNNERS 依赖。"""
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "cost_control" / "supplement.py").read_text(
        encoding="utf-8"
    )
    assert "_ACTIVE_AGENT_RUNNERS" not in src
    assert "process_stage.follow_up" not in src


async def test_collection_correlates_multi_step_chat_request_stats_and_respects_watermark():
    """AstrBot >=4.30 原生 ChatRequestStat 按 conversation_id + created_at 关联多步 tool-loop 用量。"""
    from datetime import UTC, datetime, timedelta

    from astrbot.core.db.po import ChatRequestStat
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlmodel import SQLModel

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: SQLModel.metadata.create_all(
                    c, tables=[ChatRequestStat.__table__], checkfirst=True
                )
            )
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        now = datetime.now(UTC)
        started = now - timedelta(seconds=5)
        async with maker() as session:
            session.add_all(
                [
                    # step 1（核心对话工具调用轮）
                    ChatRequestStat(
                        created_at=started + timedelta(seconds=1),
                        provider_id="p",
                        provider_model="m",
                        umo="u",
                        conversation_id="conv-1",
                        plugin_id=None,
                        status="completed",
                        token_input_other=1000,
                        token_input_cached=300,
                        token_output=250,
                        duration=1.2,
                    ),
                    # step 2（最终回复轮）
                    ChatRequestStat(
                        created_at=started + timedelta(seconds=3),
                        provider_id="p",
                        provider_model="m",
                        umo="u",
                        conversation_id="conv-1",
                        plugin_id=None,
                        status="completed",
                        token_input_other=200,
                        token_input_cached=100,
                        token_output=50,
                        duration=0.8,
                    ),
                    # 后台插件调用（带 plugin_id，绝不能混入核心对话归因）
                    ChatRequestStat(
                        created_at=started + timedelta(seconds=2),
                        provider_id="p",
                        provider_model="m",
                        umo="u",
                        conversation_id="conv-1",
                        plugin_id="astrbot_plugin_memory_companion",
                        status="completed",
                        token_input_other=9999,
                        token_input_cached=0,
                        token_output=5000,
                        duration=2.0,
                    ),
                    # 另一会话（不同 conversation_id，绝不能串台）
                    ChatRequestStat(
                        created_at=started + timedelta(seconds=2),
                        provider_id="p",
                        provider_model="m",
                        umo="u2",
                        conversation_id="conv-other",
                        plugin_id=None,
                        status="completed",
                        token_input_other=8888,
                        token_input_cached=0,
                        token_output=1111,
                        duration=1.0,
                    ),
                ]
            )
            await session.commit()

        host = SupplementMixin()
        host.context = SimpleNamespace(get_db=lambda: SimpleNamespace(get_db=maker))
        host.get_pricing = lambda: {"user": {"p": {"mode": "per_token", "input": 1}}}

        event = SimpleNamespace(
            unified_msg_origin="u",
            conversation_id="conv-1",
            _cost_control_provider=("p", "m"),
            _cost_control_req_started_at=started,
        )
        response = SimpleNamespace(
            usage=SimpleNamespace(input_other=200, input_cached=100, output=50),
            raw_completion={
                "usage": {"cache_read_input_tokens": 100, "cache_creation_input_tokens": 10}
            },
        )
        record = await host.collect_response(event, response)
        assert (
            record["token_input_other"],
            record["token_input_cached"],
            record["token_output"],
        ) == (1200, 400, 300)
        assert record["cache_read"] == 400
        assert record["raw_usage"]["cache_read_input_tokens"] == 100
        assert record["billing_context"]["collection"]["usage_scope"] == "chat_request_stats"
        assert record["billing_context"]["collection"]["step_count"] == 2
        assert record["billing_context"]["collection"]["raw_usage_scope"] == "final_response"

        # 紧接着第二轮（无新 ChatRequestStat 行时，水位线防重复计入第一轮）
        event2 = SimpleNamespace(
            unified_msg_origin="u",
            conversation_id="conv-1",
            _cost_control_provider=("p", "m"),
            _cost_control_req_started_at=started,
        )
        rec2 = await host.collect_response(
            event2,
            SimpleNamespace(
                usage=SimpleNamespace(input_other=50, input_cached=10, output=5),
                raw_completion=None,
            ),
        )
        assert (rec2["token_input_other"], rec2["token_input_cached"], rec2["token_output"]) == (
            50,
            10,
            5,
        )
    finally:
        await engine.dispose()


async def test_captured_provider_with_unknown_model_falls_back_to_response_model():
    host = _CollectHost({})
    event = SimpleNamespace(_cost_control_provider=("captured", None))
    provider_id, model = await host._get_provider_info("u", {"model": "actual"}, event=event)
    assert (provider_id, model) == ("captured", "actual")
