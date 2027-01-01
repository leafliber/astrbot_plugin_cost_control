"""预算、明细、报表和未定价告警的币种一致性。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cost_control.analytics import _aggregate_supplements
from cost_control.budget import BudgetMixin
from cost_control.config import CONFIG_DEFAULTS, get_currency_symbol
from cost_control.web_api import WebApiMixin


def test_default_currency_is_a_code_and_legacy_symbols_still_work():
    assert CONFIG_DEFAULTS["currency_symbol"] == "USD"
    for symbol in ("$", "＄"):
        assert get_currency_symbol({"currency_symbol": symbol}) == "USD"


def test_record_defaults_to_usd_and_preserves_original_amount():
    row = SimpleNamespace(cost_amount=14, currency_symbol="CNY")
    record = WebApiMixin._supplement_to_dict(row, rates={"CNY": 7})
    assert record["cost"] == 2
    assert record["cost_original"] == 14
    assert record["currency_symbol"] == "CNY"


def test_report_converts_mixed_currency_snapshots_before_adding():
    rows = [
        SimpleNamespace(umo="s", cost_amount=14, currency_symbol="CNY"),
        SimpleNamespace(umo="s", cost_amount=1, currency_symbol="USD"),
    ]
    report = _aggregate_supplements(rows, pricing={}, rates={"CNY": 7})
    assert report["by_session"][0]["cost"] == 3


async def test_override_cost_defaults_to_usd():
    host = BudgetMixin()
    host.query_usage_cost_rows = AsyncMock(return_value=[{"provider_id": "p", "count": 2}])
    used = await host._override_used(
        {"target_type": "provider", "target_value": "p"},
        "cost",
        umo="s",
        model=None,
        user_id=None,
        provider_id="p",
        d_start=datetime(2026, 1, 1, tzinfo=UTC),
        pricing={"user": {"p": {"mode": "per_turn", "price": 7, "currency": "CNY"}}},
        rates={"CNY": 7},
    )
    assert used == 2


@pytest.fixture
def alert_host():
    host = WebApiMixin()
    host.context = SimpleNamespace(get_config=lambda: {})
    host.get_pricing = lambda: {}
    host.query_supplements = AsyncMock(return_value=[])
    host.query_usage_grouped = AsyncMock(return_value=[])
    host.get_budgets = host.get_budgets_cost = lambda: {}
    host.query_usage = AsyncMock(return_value={})
    return host


@pytest.mark.parametrize(("currency", "zero"), [("CNY", "¥0"), ("EUR", "€0"), ("$", "$0")])
async def test_unpriced_alert_uses_main_currency(alert_host, currency, zero):
    alert_host.cfg = {"currency_symbol": currency}
    alert_host.query_usage_grouped.return_value = [
        {"provider_model": "unpriced", "token_input_other": 12}
    ]
    alerts = (await alert_host.api_alerts())["data"]
    assert [a["code"] for a in alerts] == ["unpriced_models"]
    assert f"计为 {zero}" in alerts[0]["detail"]


async def test_budget_alert_converts_both_usage_and_limit_to_main_currency(alert_host):
    # 8 EUR = 63 CNY, 10 USD = 70 CNY. Comparing raw amounts would give 80%.
    alert_host.cfg = {
        "currency_symbol": "CNY",
        "exchange_rates": {"CNY": 7, "EUR": 8 / 9},
        "budgets_cost_currency": {"global_daily": "USD"},
    }
    alert_host.get_budgets_cost = lambda: {"global_daily": 10}
    alert_host.get_pricing = lambda: {
        "user": {"p": {"mode": "per_turn", "price": 8, "currency": "EUR"}}
    }
    alert_host.query_usage_cost_rows = AsyncMock(return_value=[{"provider_id": "p", "count": 1}])
    alerts = (await alert_host.api_alerts())["data"]
    assert [a["code"] for a in alerts] == ["budget_near_limit"]
    assert "90%" in alerts[0]["detail"]
