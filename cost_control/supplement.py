"""补充采集 Mixin。

在 ``on_llm_response`` 钩子里解析 ``LLMResponse.usage``（``TokenUsage``）与
``LLMResponse.raw_completion`` 中的 cache 字段（如 Anthropic 的
``cache_creation_input_tokens`` / ``cache_read_input_tokens``），补充原生
用量表未记录的信息，交由 ``StoreMixin.save_supplement`` 写入独立库。

AstrBot >=4.30 适配：
- 通过 AstrBot >=4.30 原生 ``ChatRequestStat``（按 ``conversation_id + created_at``
  加单调游标关联）获取多步 tool-loop 累计用量与自动 fallback 后实际执行的
  Provider/模型；在 AstrBot <4.30 或无原生表时平滑回退到 ``resp`` /
  请求尾部快照。

注意：``TokenUsage`` 仅含 ``input_other`` / ``input_cached`` / ``output``，
``cache_creation`` 需从 ``raw_completion`` 解析。不同 provider 的 raw 类型不同
（Anthropic Message / OpenAI ChatCompletion / OpenAI Response（Responses API）/
Google GenerateContentResponse），cache 字段命名各异，按 duck-typing 兼容，
解析失败降级为 None。

计费上下文（service_tier / 1h 缓存写标志）一律取**响应侧**：Anthropic
``usage.cache_creation.ephemeral_1h_input_tokens`` 与 OpenAI
``service_tier``。
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .cache_diag import is_cache_metering_distorted

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

# 生产环境经 root logger 汇入 astrbot/loguru；测试经 caplog 可捕获。
logger = logging.getLogger("cost_control.supplement")

_MAX_CORRELATED_CONVERSATIONS = 2048


def _field(value: Any, key: str, default: Any = None) -> Any:
    """兼容 SDK 对象与 JSON 字典，不要求供应商使用同一 SDK。"""
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def _token_count(value: Any) -> int | None:
    try:
        count = int(value)
        return count if count >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _extract_cache(
    raw: Any,
) -> tuple[int | None, int | None, dict[str, Any] | None, int | None]:
    """提取缓存写、读、原始用量及 1h 写入细分，兼容对象和字典响应。

    DeepSeek 的 miss 属于普通输入，不能当作额外缓存写入收费。
    每个字段独立解析，坏字段不应掩盖其他有效用量。
    """
    usage = _field(raw, "usage")
    usage_meta = _field(raw, "usage_metadata")
    raw_usage = None
    source = usage if usage is not None else usage_meta
    try:
        if isinstance(source, dict):
            raw_usage = dict(source)
        elif source is not None and hasattr(source, "model_dump"):
            raw_usage = source.model_dump()
    except Exception:
        pass

    cache_creation = _token_count(_field(usage, "cache_creation_input_tokens"))
    cache_creation_1h = _token_count(
        _field(_field(usage, "cache_creation"), "ephemeral_1h_input_tokens")
    )
    cache_read = None
    for value in (
        _field(usage, "cache_read_input_tokens"),
        _field(_field(usage, "prompt_tokens_details"), "cached_tokens"),
        _field(_field(usage, "input_tokens_details"), "cached_tokens"),
        _field(usage, "prompt_cache_hit_tokens"),
        _field(usage_meta, "cached_content_token_count"),
    ):
        parsed = _token_count(value)
        if parsed is not None:
            cache_read = parsed
            break
    return cache_creation, cache_read, raw_usage, cache_creation_1h


def _normalize_usage(usage: Any, cache_read: int | None) -> tuple[int, int, int]:
    """补齐宿主未识别的缓存命中分量，保持 TokenUsage 总输入不变。"""
    other = _token_count(_field(usage, "input_other")) or 0
    cached = _token_count(_field(usage, "input_cached")) or 0
    output = _token_count(_field(usage, "output")) or 0
    # 例如 DeepSeek 的 hit 扩展没有被 AstrBot 映射到 input_cached。
    # 已有缓存分量时保留宿主结果，以免把多步聚合用量替换成单步 raw 用量。
    if cached == 0 and cache_read is not None and 0 <= cache_read <= other:
        cached, other = cache_read, other - cache_read
    return other, cached, output


def _safe_sender_id(event: Any) -> str | None:
    """从 ``AstrMessageEvent`` 读取发送者 user_id（健壮封装，绝不抛异常）。"""
    try:
        fn = getattr(event, "get_sender_id", None)
        if not callable(fn):
            return None
        v = fn()
        if v is None:
            return None
        s = str(v).strip()
        return s or None
    except Exception:
        return None


def _read_request_id(event: Any) -> str | None:
    """读回 ``on_llm_request_head`` 挂到 event 上的用户请求 ID（健壮只读）。"""
    try:
        rid = getattr(event, "_cost_control_request_id", None)
        if rid is None:
            return None
        s = str(rid).strip()
        return s or None
    except Exception:
        return None


def _extract_billing_context(
    raw: Any,
    cache_creation_1h: int | None = None,
) -> dict[str, Any]:
    """从**响应侧**提取计费上下文，归一化到 ``{"params": {...}}`` 形态。

    计费字段全部来自响应（权威且可得）：

    - ``service_tier``：OpenAI ``ChatCompletion.service_tier``（attr 或 dict）；
    - ``cache_ttl_1h``：Anthropic ``usage.cache_creation.ephemeral_1h_input_tokens
      > 0`` 时置 True（1h 缓存写，2× 价）。

    全异常吞掉返回 ``{}``。
    """
    try:
        params: dict[str, Any] = {}
        st = getattr(raw, "service_tier", None)
        if st is None and isinstance(raw, dict):
            st = raw.get("service_tier")
        if st is not None:
            s = str(st).strip()
            if s:
                params["service_tier"] = s
        if cache_creation_1h is not None and int(cache_creation_1h) > 0:
            params["cache_ttl_1h"] = True
        if not params:
            return {}
        out = {"params": params}
        logger.debug(
            "[cost_control] 计费上下文字段 params_keys=%s",
            sorted(params),
        )
        return out
    except Exception:
        return {}


def _extract_provider_id_model(provider: Any) -> tuple[str | None, str | None]:
    """从 AstrBot Provider 对象提取 ``(provider_id, provider_model)``。

    与 AstrBot 核心记录原生统计的口径一致：优先 ``provider_config["id"]``，
    缺失时回退 ``provider.meta().id``；模型优先 ``provider.get_model()``，
    缺失时回退 ``provider.meta().model``。
    """
    if provider is None:
        return None, None
    provider_id: str | None = None
    model: str | None = None
    try:
        cfg = getattr(provider, "provider_config", None)
        if isinstance(cfg, dict):
            pid = cfg.get("id")
            if pid:
                provider_id = str(pid).strip() or None
    except Exception:
        pass
    try:
        meta_fn = getattr(provider, "meta", None)
        meta = meta_fn() if callable(meta_fn) else None
        if meta is not None:
            if not provider_id:
                pid = getattr(meta, "id", None)
                if pid:
                    provider_id = str(pid).strip() or None
            meta_model = getattr(meta, "model", None)
            if meta_model:
                model = str(meta_model).strip() or None
    except Exception:
        pass
    try:
        get_model = getattr(provider, "get_model", None)
        if callable(get_model):
            gm = get_model()
            if gm:
                model = str(gm).strip() or model
    except Exception:
        pass
    return provider_id, model


class SupplementMixin:
    """``on_llm_response`` 钩子补充采集 usage + cache 字段的 Mixin。"""

    # 由 ``Main`` 宿主提供（Mixin 不定义 ``__init__``）。
    context: Any

    async def _correlate_chat_request_stats(
        self,
        *,
        conversation_id: str | None,
        started_at: datetime | None,
        ended_at: datetime,
    ) -> dict[str, Any] | None:
        """按 ``conversation_id + created_at`` 关联 AstrBot >=4.30 原生 ``ChatRequestStat``。

        通过官方持久化账本同时获得：
        1. 多步 function-calling / tool-loop 的完整累计 token 用量；
        2. 发生自动 fallback 后实际执行成功的最终 ``provider_id`` / ``provider_model``。

        仅关联核心对话行（``plugin_id IS NULL`` 或空白），并按会话维护单调
        ``last_stat_id`` 游标防止相邻轮次重复计入。宿主无 ``ChatRequestStat``
        或数据库不可用时静默返回 ``None``。
        """
        if not conversation_id:
            return None
        try:
            from sqlalchemy import Float, Integer, String, literal, or_
            from sqlmodel import func, select

            from .usage_query import (
                _to_utc_naive,
                detect_available_stat_tables,
                detect_chat_stat_columns,
                flush_chat_usage_writer,
                resolve_stat_models,
            )

            chat_model, _ = resolve_stat_models()
            if chat_model is None:
                return None

            ctx = getattr(self, "context", None)
            get_db = getattr(ctx, "get_db", None)
            if not callable(get_db):
                return None
            db = get_db()
            if db is None or not callable(getattr(db, "get_db", None)):
                return None

            await flush_chat_usage_writer(db, timeout=0.5)

            watermarks: dict[str, int] = getattr(self, "_last_correlated_stat_ids", None)  # type: ignore[assignment]
            if watermarks is None:
                watermarks = {}
                self._last_correlated_stat_ids = watermarks
            last_id = watermarks.get(conversation_id)

            end_utc = _to_utc_naive(ended_at + timedelta(seconds=1))
            if started_at is not None:
                start_utc = _to_utc_naive(started_at - timedelta(seconds=1))
            else:
                start_utc = _to_utc_naive(ended_at - timedelta(seconds=30))

            async with db.get_db() as session:
                has_chat, _ = await detect_available_stat_tables(
                    session,
                    chat_model=chat_model,
                    provider_model=None,
                )
                if not has_chat:
                    return None
                chat_columns = await detect_chat_stat_columns(session, chat_model)
                required_cols = (
                    "id",
                    "created_at",
                    "status",
                    "provider_id",
                    "provider_model",
                    "conversation_id",
                    "plugin_id",
                    "token_input_other",
                    "token_input_cached",
                    "token_output",
                )
                if not chat_columns or any(col not in chat_columns for col in required_cols):
                    return None

                def _opt_col(name: str, sa_type: Any) -> Any:
                    if name in chat_columns and hasattr(chat_model, name):
                        return getattr(chat_model, name).label(name)
                    return literal(None, type_=sa_type).label(name)

                stmt = (
                    select(
                        chat_model.id.label("id"),
                        chat_model.status.label("status"),
                        chat_model.provider_id.label("provider_id"),
                        chat_model.provider_model.label("provider_model"),
                        chat_model.token_input_other.label("token_input_other"),
                        chat_model.token_input_cached.label("token_input_cached"),
                        chat_model.token_output.label("token_output"),
                        _opt_col("time_to_first_token", Float),
                        _opt_col("time_to_first_chunk", Float),
                        _opt_col("usage_source", String),
                        _opt_col("token_output_reported", Integer),
                        _opt_col("token_output_estimated", Integer),
                    )
                    .where(chat_model.conversation_id == conversation_id)
                    .where(
                        or_(
                            chat_model.plugin_id.is_(None),
                            func.trim(chat_model.plugin_id) == "",
                        )
                    )
                    .where(chat_model.created_at >= start_utc)
                    .where(chat_model.created_at <= end_utc)
                )
                if last_id is not None:
                    stmt = stmt.where(chat_model.id > last_id)
                stmt = stmt.order_by(chat_model.created_at.asc(), chat_model.id.asc())
                rows = list((await session.execute(stmt)).mappings().all())

            if not rows:
                return None

            max_id = max(
                (int(r["id"]) for r in rows if r.get("id") is not None),
                default=None,
            )
            if max_id is not None:
                if len(watermarks) >= _MAX_CORRELATED_CONVERSATIONS:
                    watermarks.pop(next(iter(watermarks)))
                watermarks[conversation_id] = max_id

            total_other = sum(_token_count(r.get("token_input_other")) or 0 for r in rows)
            total_cached = sum(_token_count(r.get("token_input_cached")) or 0 for r in rows)
            total_output = sum(_token_count(r.get("token_output")) or 0 for r in rows)

            final_row = next(
                (r for r in reversed(rows) if r.get("status") == "completed"),
                rows[-1],
            )
            final_pid = str(final_row.get("provider_id") or "").strip() or None
            final_model = str(final_row.get("provider_model") or "").strip() or None

            step_sources = [
                str(r.get("usage_source") or "").strip().lower()
                for r in rows
                if r.get("usage_source")
            ]
            usage_source: str | None = None
            if "estimated" in step_sources:
                usage_source = "estimated"
            elif step_sources:
                usage_source = step_sources[-1]
            streaming = any(
                r.get("time_to_first_chunk") is not None
                or (
                    r.get("time_to_first_token") is not None
                    and float(r["time_to_first_token"]) > 0
                )
                for r in rows
            )
            rep_outputs = [
                v
                for v in (_token_count(r.get("token_output_reported")) for r in rows)
                if v is not None
            ]
            est_outputs = [
                v
                for v in (_token_count(r.get("token_output_estimated")) for r in rows)
                if v is not None
            ]
            distorted = any(is_cache_metering_distorted(r) for r in rows)
            return {
                "usage": (total_other, total_cached, total_output),
                "provider_id": final_pid,
                "provider_model": final_model,
                "cache_known": (
                    all(r.get("token_input_cached") is not None for r in rows) and not distorted
                ),
                "cache_metering_distorted": distorted,
                "usage_source": usage_source,
                "streaming": streaming,
                "token_output_reported": sum(rep_outputs) if rep_outputs else None,
                "token_output_estimated": sum(est_outputs) if est_outputs else None,
                "step_count": len(rows),
                "max_id": max_id,
            }
        except Exception:
            return None

    async def collect_response(
        self,
        event: AstrMessageEvent,
        resp: Any,
    ) -> dict[str, Any]:
        """从 LLM 响应解析 usage 与 raw cache 字段，组装补充记录 dict。

        Args:
            event: 触发响应的 ``AstrMessageEvent``。
            resp: ``LLMResponse`` 对象，含 ``usage`` 与 ``raw_completion``。

        Returns:
            包含 umo / provider_id / provider_model / token 三类 /
            cache_creation / cache_read / raw_usage / response_id / created_at
            / cost_amount / currency_symbol 的补充记录 dict。
        """
        from .cost import TieredExprEvaluationError, compute_cost_with_currency

        created = datetime.now(UTC)
        umo = self._get_umo(event)
        conversation_id = self._get_conversation_id(event)
        started_at = getattr(event, "_cost_control_req_started_at", None)

        usage = getattr(resp, "usage", None)
        raw = getattr(resp, "raw_completion", None)
        cache_creation, cache_read, raw_usage, cache_creation_1h = _extract_cache(raw)
        token_input_other, token_input_cached, token_output = _normalize_usage(usage, cache_read)

        if cache_read is None:
            cache_read = _token_count(_field(usage, "reported_cached"))
            if cache_read is None and token_input_cached > 0:
                cache_read = token_input_cached

        correlated = await self._correlate_chat_request_stats(
            conversation_id=conversation_id,
            started_at=started_at,
            ended_at=created,
        )
        total_usage = correlated["usage"] if correlated is not None else None
        response_usage = _normalize_usage(usage, None)
        has_prior_usage = total_usage is not None and sum(total_usage) > sum(response_usage)
        if total_usage is not None and has_prior_usage:
            # 仅补齐最终一轮可以确证的缓存分类差值，不能用最终 raw 的缓存量
            # 代替整个多步轮次的累计缓存命中。
            cached_delta = token_input_cached - response_usage[1]
            token_input_other, token_input_cached, token_output = total_usage
            cached_delta = min(max(0, cached_delta), token_input_other)
            token_input_other -= cached_delta
            token_input_cached += cached_delta
            cache_read = token_input_cached

        provider_id, provider_model = await self._get_provider_info(
            umo, raw, event=event, resp=resp, correlated=correlated
        )
        response_id = getattr(resp, "id", None) or _field(raw, "id")
        user_id = _safe_sender_id(event)
        request_id = _read_request_id(event)

        # 计费上下文（service_tier / 1h 缓存判定 / 计量质量标记），供计费与缓存诊断使用。
        resp_usage_source = str(_field(usage, "source") or "").strip().lower() or None
        corr_usage_source = (
            str(correlated.get("usage_source") or "").strip().lower() or None
            if isinstance(correlated, dict)
            else None
        )
        if "estimated" in (resp_usage_source, corr_usage_source):
            usage_source: str | None = "estimated"
        else:
            usage_source = corr_usage_source or resp_usage_source

        resp_reported_output = _token_count(_field(usage, "reported_output"))
        resp_estimated_output = _token_count(_field(usage, "estimated_output"))
        corr_reported_output = (
            correlated.get("token_output_reported") if isinstance(correlated, dict) else None
        )
        corr_estimated_output = (
            correlated.get("token_output_estimated") if isinstance(correlated, dict) else None
        )
        token_output_reported = (
            corr_reported_output if corr_reported_output is not None else resp_reported_output
        )
        token_output_estimated = (
            corr_estimated_output if corr_estimated_output is not None else resp_estimated_output
        )
        is_streaming = bool(correlated.get("streaming")) if isinstance(correlated, dict) else False
        metering_distorted = bool(
            (isinstance(correlated, dict) and correlated.get("cache_metering_distorted"))
            or is_cache_metering_distorted(
                {
                    "usage_source": usage_source,
                    "cache_read": cache_read,
                    "token_input_cached": token_input_cached,
                    "token_output": token_output,
                    "token_output_reported": token_output_reported,
                    "token_output_estimated": token_output_estimated,
                    "streaming": is_streaming,
                    "raw_usage": raw_usage,
                }
            )
        )

        billing_context = _extract_billing_context(raw, cache_creation_1h)
        billing_context["cache_reported"] = (cache_read is not None) and not metering_distorted
        if usage_source and usage_source != "unknown":
            billing_context["usage_source"] = usage_source
        if metering_distorted:
            billing_context["cache_metering_distorted"] = True
            billing_context["cache_metering_reason"] = "relay_unreported"
            if is_streaming:
                billing_context["streaming"] = True
            if token_output_reported is not None:
                billing_context["token_output_reported"] = token_output_reported
            if token_output_estimated is not None:
                billing_context["token_output_estimated"] = token_output_estimated
        if has_prior_usage and correlated is not None:
            billing_context["collection"] = {
                "usage_scope": "chat_request_stats",
                "step_count": int(correlated.get("step_count", 1) or 1),
                "raw_usage_scope": "final_response",
                "cache_creation_scope": "final_response",
            }
        bc_params = billing_context.get("params") if isinstance(billing_context, dict) else None
        bc_params = bc_params if isinstance(bc_params, dict) else {}
        # 1h 缓存写：优先 Anthropic 响应侧 ephemeral_1h 细分；provider 未返回
        # 细分但计费上下文标记了 1h 时，退化为整段 cache_creation 按 1h 计。
        cc1h = int(cache_creation_1h or 0)
        if cc1h <= 0 and bc_params.get("cache_ttl_1h"):
            cc1h = int(cache_creation or 0)

        # 固化原始货币成本金额与符号（展示时按当前汇率换算到主货币）。
        usage_dict = {
            "token_input_other": token_input_other,
            "token_input_cached": token_input_cached,
            "token_output": token_output,
            "cache_creation": cache_creation,
            "cache_creation_1h": cc1h,
            "billing_context": billing_context,
            "created_at": created,
        }
        raw_cost: float | None
        try:
            raw_cost, cur = compute_cost_with_currency(
                usage_dict, provider_id, provider_model, self.get_pricing()
            )
        except TieredExprEvaluationError:
            # 表达式失败不得固化为 0；保留 NULL 供后续修正规则后重算/回填。
            raw_cost, cur = None, "USD"
        except Exception as e:
            # 其余计算失败同样不得静默固化为 0 成本（资损防线）。
            logging.getLogger(__name__).warning(
                "[cost_control] 成本计算异常，保留 NULL 待回填: %s", e, exc_info=True
            )
            raw_cost, cur = None, "USD"
        # tiered_expr 命中的阶梯名（tier() 回填到 usage_dict），供审计与调试；
        # 求值失败时把失败类别固化进 billing_context.params（绝不静默归零）。
        matched_tier = usage_dict.pop("_matched_tier", None)
        pricing_period_id = usage_dict.pop("_pricing_period_id", None)
        pricing_period_name = usage_dict.pop("_pricing_period_name", None)
        expr_error = usage_dict.pop("_expr_error", None)
        if expr_error and isinstance(billing_context, dict):
            billing_context.setdefault("params", {})["expr_error"] = str(expr_error)

        return {
            "umo": umo,
            "provider_id": provider_id or "",
            "provider_model": provider_model,
            "conversation_id": conversation_id,
            "token_input_other": token_input_other,
            "token_input_cached": token_input_cached,
            "token_output": token_output,
            "cache_creation": cache_creation,
            "cache_read": cache_read,
            "raw_usage": raw_usage,
            "response_id": response_id,
            "request_id": request_id,
            "user_id": user_id,
            "billing_context": billing_context or None,
            "matched_tier": matched_tier,
            "pricing_period_id": pricing_period_id,
            "pricing_period_name": pricing_period_name,
            "cost_amount": round(raw_cost, 6) if raw_cost is not None else None,
            "currency_symbol": cur,
            "created_at": created,
        }

    def _get_umo(self, event: Any) -> str:
        return str(
            getattr(event, "unified_msg_origin", None) or getattr(event, "session_id", None) or ""
        )

    def _get_conversation_id(self, event: Any) -> str | None:
        cid = (
            getattr(event, "conversation_id", None)
            or getattr(event, "_cost_control_conversation_id", None)
            or getattr(getattr(event, "agent_session", None), "session_id", None)
        )
        return str(cid).strip() or None if cid else None

    async def _get_provider_info(
        self,
        umo: str | None,
        raw: Any,
        *,
        event: Any = None,
        resp: Any = None,
        correlated: dict[str, Any] | None = None,
    ) -> tuple[str | None, str | None]:
        captured = getattr(event, "_cost_control_provider", None)
        captured_pid: str | None = None
        captured_model: str | None = None
        if isinstance(captured, tuple) and len(captured) >= 2:
            captured_pid, captured_model = captured[0], captured[1]
        req_model = getattr(event, "_cost_control_req_model", None)

        # 1. 优先采纳 AstrBot >=4.30 ChatRequestStat 关联到的最终执行 Provider（捕获自动 fallback）。
        if isinstance(correlated, dict):
            corr_pid = correlated.get("provider_id")
            corr_model = correlated.get("provider_model")
            if corr_pid:
                if captured_pid and corr_pid != captured_pid:
                    # 发生了 fallback：使用实际执行的备用 provider 与其模型，绝不沿用主模型。
                    return corr_pid, corr_model or _field(raw, "model")
                return (
                    corr_pid,
                    req_model or corr_model or captured_model or _field(raw, "model"),
                )

        # 2. 若响应对象本身显式携带实际执行 Provider 标识，次优先采纳。
        if resp is not None:
            resp_pid = _field(resp, "provider_id")
            if resp_pid:
                resp_pid_s = str(resp_pid).strip()
                if resp_pid_s:
                    resp_model = _field(resp, "provider_model") or _field(raw, "model")
                    if not resp_model and captured_pid == resp_pid_s:
                        resp_model = captured_model
                    return resp_pid_s, resp_model

        # 3. 回退到请求尾部快照（防等待响应期间会话切换模型导致记错账）。
        if captured is not None:
            return captured_pid, captured_model or _field(raw, "model")

        # 4. 兜底查询当前会话 Provider。
        provider_id: str | None = None
        model: str | None = None
        try:
            prov = self.context.get_using_provider(umo)
            if prov is not None:
                provider_id, model = _extract_provider_id_model(prov)
        except Exception:
            pass
        if model is None and raw is not None:
            try:
                model = _field(raw, "model")
            except Exception:
                model = None
        return provider_id, model

    def record_request_provider(self, event: Any, req: Any) -> None:
        """在请求尾部固定初始 Provider/模型与会话标识，防止等待响应期间切换导致记错账。"""
        try:
            prov = self.context.get_using_provider(self._get_umo(event))
            pid, prov_model = _extract_provider_id_model(prov)
            req_model = getattr(req, "model", None) or None
            model = req_model or prov_model
            event._cost_control_provider = (pid, model)
            event._cost_control_req_model = req_model
        except Exception:
            event._cost_control_provider = None
            event._cost_control_req_model = None
        try:
            conv = getattr(req, "conversation", None)
            cid = (
                getattr(conv, "cid", None)
                or getattr(event, "conversation_id", None)
                or getattr(getattr(event, "agent_session", None), "session_id", None)
            )
            if cid:
                event._cost_control_conversation_id = str(cid).strip()
            if not getattr(event, "_cost_control_req_started_at", None):
                event._cost_control_req_started_at = datetime.now(UTC)
        except Exception:
            pass

    def ensure_request_id(self, event: Any) -> None:
        """为一次用户请求（pipeline）生成 request_id 并记录起始时间（幂等、绝不抛异常）。

        在 ``on_llm_request_head``（最高优先级）调用：若 event 还没有
        ``_cost_control_request_id`` 则生成 ``cc_<16hex>`` 并 setattr，同时记录
        ``_cost_control_req_started_at`` 供 ``ChatRequestStat`` 轮次关联使用。
        """
        try:
            if not getattr(event, "_cost_control_req_started_at", None):
                try:
                    setattr(event, "_cost_control_req_started_at", datetime.now(UTC))
                except Exception:
                    pass
            if getattr(event, "_cost_control_request_id", None):
                return
            rid = f"cc_{uuid.uuid4().hex[:16]}"
            try:
                setattr(event, "_cost_control_request_id", rid)
            except Exception:
                pass
        except Exception:
            pass
