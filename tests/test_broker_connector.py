"""
Tests for the TinkoffAccount — the heart of the broker connector.

These tests use the `FakeBrokerClient` from `conftest.py` to mock the
Tinkoff SDK without any network I/O. The cardinal rule being tested:

    RiskGate violation → broker is NEVER called.

The other test classes cover: account_id auto-detection, sandbox vs real
auto-routing, error code → BrokerError mapping, portfolio + order_state
translation, and constructor validation.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from src.broker import (
    BrokerAccount,
    BrokerAuthError,
    BrokerError,
    BrokerInsufficientFundsError,
    BrokerRateLimitError,
    LimitOrder,
    MarketOrder,
    OrderSide,
    OrderState,
    SandboxAccountRegistry,
    SandboxModeError,
    TinkoffAccount,
)
from src.broker.tinkoff_account import (
    _DuckQuotation,
    _classify_tinkoff_error,
    _map_tinkoff_state,
    _money_value_to_decimal,
    _quotation_to_decimal,
    _to_tinkoff_quotation,
)
from src.risk import (
    PortfolioState,
    RiskLimits,
    RiskGate,
)


# ---------------------------------------------------------------------------
# Constructor validation
# ---------------------------------------------------------------------------


class TestTinkoffAccountConstructor:
    def test_constructor_requires_risk_gate(self) -> None:
        """A None RiskGate is rejected — the contract is non-overridable."""
        import os
        saved = {k: os.environ.pop(k, None) for k in ("TINKOFF_TOKEN", "TINKOFF_SANDBOX_TOKEN")}
        try:
            with pytest.raises(TypeError) as exc_info:
                TinkoffAccount(
                    risk_gate=None,  # type: ignore[arg-type]
                    client=_FakeClientFull(),
                    force_sandbox=True,
                )
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v
        assert "RiskGate" in str(exc_info.value)

    def test_constructor_rejects_empty_token(self) -> None:
        """If neither env var is set and no token is passed, raise SandboxModeError."""
        import os
        saved = {k: os.environ.pop(k, None) for k in ("TINKOFF_TOKEN", "TINKOFF_SANDBOX_TOKEN")}
        try:
            with pytest.raises(SandboxModeError):
                TinkoffAccount(risk_gate=_FakeGate(), client=_FakeClientFull())
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_constructor_accepts_explicit_token(self, fake_client) -> None:
        """An explicit token bypasses env detection."""
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=_FakeGate(),
            token="my-sandbox-token",
            client=fake_client,
            force_sandbox=True,
        )
        assert acc.is_sandbox is True
        assert acc._token == "my-sandbox-token"

    def test_constructor_force_sandbox_overrides_env(self, fake_client) -> None:
        """force_sandbox=True wins over the env-detected value."""
        SandboxAccountRegistry.reset()
        # Pass a token that env would treat as real (no prefix), then force sandbox.
        acc = TinkoffAccount(
            risk_gate=_FakeGate(),
            token="real-token",
            client=fake_client,
            force_sandbox=True,
        )
        assert acc.is_sandbox is True

    def test_constructor_real_account_requires_account_id(self, fake_client_real) -> None:
        """Real (non-sandbox) accounts require an explicit account_id."""
        with pytest.raises(BrokerError) as exc_info:
            TinkoffAccount(
                risk_gate=_FakeGate(),
                token="real-token",
                client=fake_client_real,
                force_sandbox=False,
            )
        assert "account_id" in str(exc_info.value).lower()

    def test_constructor_real_account_with_account_id(self, fake_client_real) -> None:
        acc = TinkoffAccount(
            risk_gate=_FakeGate(),
            token="real-token",
            account_id="REAL-001",
            client=fake_client_real,
            force_sandbox=False,
        )
        assert acc.account_id == "REAL-001"
        assert acc.is_sandbox is False


# ---------------------------------------------------------------------------
# RiskGate integration — THE HARD RULE
# ---------------------------------------------------------------------------


class TestRiskGateIntegration:
    """Every broker call goes through the gate. Verify the gate is
    non-bypassable by (a) asserting that violation => no broker call,
    and (b) asserting the error message echoes the gate's rejections."""

    def test_place_order_passes_when_gate_allows(
        self,
        fake_client,
        healthy_portfolio_state,
        sample_limit_order,
        risk_gate,
    ) -> None:
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=risk_gate,
            token="sb-tok",
            client=fake_client,
            force_sandbox=True,
        )
        result = acc.place_order(sample_limit_order, healthy_portfolio_state)
        assert result.order_id  # any non-empty ID
        # The fake client was called.
        assert any("post_sandbox_order" in c[0] for c in fake_client.calls)

    def test_place_order_rejects_when_gate_rejects(
        self,
        fake_client,
        healthy_portfolio_state,
        sample_limit_order,
        risk_gate,
    ) -> None:
        """The cardinal rule: gate violation => NO broker call."""
        # Build a gate that rejects everything.
        strict_gate = RiskGate(limits=RiskLimits(
            max_dd_pct=Decimal("15.0"),
            max_position_pct=Decimal("1.0"),  # very tight
            max_sector_pct=Decimal("5.0"),
            max_daily_loss_pct=Decimal("3.0"),
        ))
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=strict_gate,
            token="sb-tok",
            client=fake_client,
            force_sandbox=True,
        )
        # 10 lots * 250 = 2500 RUB = 0.25% of 1M equity. Should pass position.
        # Hmm wait — 10 lots * 250 = 2500. 2500/1000000 = 0.25% < 1%. OK.
        # Make a larger order: 50 lots * 250 = 12500 = 1.25% > 1% (limit).
        big_order = LimitOrder(
            symbol="BBG004730N88", side=OrderSide.BUY, quantity=Decimal("50"),
            price=Decimal("250"), account_id="SBX-001",
        )
        with pytest.raises(BrokerError) as exc_info:
            acc.place_order(big_order, healthy_portfolio_state)
        assert "RiskGate" in str(exc_info.value)
        assert "RISK_POSITION" in str(exc_info.value)
        # CRITICAL: broker was NOT called.
        post_calls = [c for c in fake_client.calls if "post" in c[0]]
        assert post_calls == []

    def test_place_order_rejects_sell_without_allow_short(
        self,
        fake_client,
        healthy_portfolio_state,
        risk_gate,
    ) -> None:
        """A SELL order must be rejected unless allow_short=True."""
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=risk_gate,
            token="sb-tok",
            client=fake_client,
            force_sandbox=True,
        )
        sell_order = LimitOrder(
            symbol="BBG004730N88", side=OrderSide.SELL, quantity=Decimal("5"),
            price=Decimal("250"), account_id="SBX-001",
        )
        with pytest.raises(BrokerError) as exc_info:
            acc.place_order(sell_order, healthy_portfolio_state)
        assert "RISK_SHORT_NOT_ALLOWED" in str(exc_info.value)
        # NO broker call.
        assert all("post" not in c[0] for c in fake_client.calls)

    def test_place_order_allows_sell_with_allow_short(
        self,
        fake_client,
        healthy_portfolio_state,
        sample_limit_order,
    ) -> None:
        """With allow_short=True, SELL orders go through."""
        SandboxAccountRegistry.reset()
        gate = RiskGate(limits=RiskLimits(
            max_dd_pct=Decimal("15.0"),
            max_position_pct=Decimal("10.0"),
            max_sector_pct=Decimal("30.0"),
            max_daily_loss_pct=Decimal("3.0"),
            allow_short=True,
        ))
        acc = TinkoffAccount(
            risk_gate=gate,
            token="sb-tok",
            client=fake_client,
            force_sandbox=True,
        )
        sell_order = LimitOrder(
            symbol="BBG004730N88", side=OrderSide.SELL, quantity=Decimal("5"),
            price=Decimal("250"), account_id="SBX-001",
        )
        result = acc.place_order(sell_order, healthy_portfolio_state)
        assert result.order_id  # any non-empty ID

    def test_market_order_requires_mark_price(
        self,
        fake_client,
        healthy_portfolio_state,
        risk_gate,
    ) -> None:
        """Market orders need a recent mark_price in meta to pass the gate."""
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=risk_gate,
            token="sb-tok",
            client=fake_client,
            force_sandbox=True,
        )
        bad_market = MarketOrder(
            symbol="BBG004730N88", side=OrderSide.BUY,
            quantity=Decimal("10"), account_id="SBX-001", meta={},
        )
        with pytest.raises(BrokerError) as exc_info:
            acc.place_order(bad_market, healthy_portfolio_state)
        assert "mark_price" in str(exc_info.value)

    def test_market_order_with_mark_price_succeeds(
        self,
        fake_client,
        healthy_portfolio_state,
        risk_gate,
    ) -> None:
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=risk_gate,
            token="sb-tok",
            client=fake_client,
            force_sandbox=True,
        )
        market = MarketOrder(
            symbol="BBG004730N88", side=OrderSide.BUY,
            quantity=Decimal("10"), account_id="SBX-001",
            meta={"mark_price": "250.00"},
        )
        result = acc.place_order(market, healthy_portfolio_state)
        assert result.order_id  # any non-empty ID


# ---------------------------------------------------------------------------
# Portfolio + positions
# ---------------------------------------------------------------------------


class TestPortfolioOperations:
    def test_get_portfolio_sandbox(
        self,
        fake_client,
        healthy_portfolio_state,
        risk_gate,
    ) -> None:
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=risk_gate,
            token="sb-tok",
            client=fake_client,
            force_sandbox=True,
        )
        snap = acc.get_portfolio()
        assert snap.account_id == "SBX-001"
        assert snap.is_sandbox is True
        assert snap.total_equity_rub == Decimal("1000000")
        assert snap.cash_rub == Decimal("500000")
        assert len(snap.positions) == 1
        assert snap.positions[0].symbol == "BBG004730N88"

    def test_get_portfolio_real(
        self,
        fake_client_real,
        healthy_portfolio_state,
        risk_gate,
    ) -> None:
        acc = TinkoffAccount(
            risk_gate=risk_gate,
            token="real-tok",
            account_id="REAL-001",
            client=fake_client_real,
            force_sandbox=False,
        )
        snap = acc.get_portfolio()
        assert snap.is_sandbox is False
        # Real mode uses operations.get_portfolio, not sandbox.get_sandbox_portfolio.
        assert any("operations.get_portfolio" in c[0] for c in fake_client_real.calls)

    def test_get_positions_returns_list(self, fake_client, risk_gate) -> None:
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=risk_gate, token="sb-tok",
            client=fake_client, force_sandbox=True,
        )
        positions = acc.get_positions()
        assert isinstance(positions, list)
        assert len(positions) == 1
        assert positions[0].instrument_type == "share"


# ---------------------------------------------------------------------------
# Order state + cancel
# ---------------------------------------------------------------------------


class TestOrderStateOperations:
    def test_get_order_state_sandbox(self, fake_client, risk_gate) -> None:
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=risk_gate, token="sb-tok",
            client=fake_client, force_sandbox=True,
        )
        result = acc.get_order_state("O-1")
        assert result.state == OrderState.FILLED
        assert result.filled_quantity == Decimal("10")

    def test_get_order_state_real(self, fake_client_real, risk_gate) -> None:
        acc = TinkoffAccount(
            risk_gate=risk_gate, token="real-tok",
            account_id="REAL-001", client=fake_client_real, force_sandbox=False,
        )
        result = acc.get_order_state("O-2")
        assert result.state == OrderState.FILLED
        assert any("orders.get_order_state" in c[0] for c in fake_client_real.calls)

    def test_cancel_order_sandbox(self, fake_client, risk_gate) -> None:
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=risk_gate, token="sb-tok",
            client=fake_client, force_sandbox=True,
        )
        result = acc.cancel_order("O-3")
        assert result.state == OrderState.CANCELLED

    def test_cancel_order_real(self, fake_client_real, risk_gate) -> None:
        acc = TinkoffAccount(
            risk_gate=risk_gate, token="real-tok",
            account_id="REAL-001", client=fake_client_real, force_sandbox=False,
        )
        result = acc.cancel_order("O-4")
        assert result.state == OrderState.CANCELLED


# ---------------------------------------------------------------------------
# Error code mapping
# ---------------------------------------------------------------------------


class TestErrorMapping:
    def test_auth_error_code_mapped(self) -> None:
        exc = _FakeTinkoffError(code=50003, message="Bad token")
        result = _classify_tinkoff_error(exc)
        assert isinstance(result, BrokerAuthError)

    def test_rate_limit_error_code_mapped(self) -> None:
        exc = _FakeTinkoffError(code=70002, message="Too many requests")
        result = _classify_tinkoff_error(exc)
        assert isinstance(result, BrokerRateLimitError)

    def test_insufficient_funds_code_mapped(self) -> None:
        exc = _FakeTinkoffError(code=30005, message="Not enough cash")
        result = _classify_tinkoff_error(exc)
        assert isinstance(result, BrokerInsufficientFundsError)

    def test_unknown_code_maps_to_broker_error(self) -> None:
        exc = _FakeTinkoffError(code=99999, message="Weird")
        result = _classify_tinkoff_error(exc)
        assert isinstance(result, BrokerError)
        assert not isinstance(result, (BrokerAuthError, BrokerRateLimitError, BrokerInsufficientFundsError))

    def test_exception_without_code_maps_to_broker_error(self) -> None:
        exc = Exception("No code attribute")
        result = _classify_tinkoff_error(exc)
        assert isinstance(result, BrokerError)

    def test_place_order_propagates_broker_error(
        self,
        fake_client,
        healthy_portfolio_state,
        risk_gate,
        sample_limit_order,
    ) -> None:
        """When the broker raises an error, the connector re-raises as BrokerError."""
        SandboxAccountRegistry.reset()
        fake_client.post_side_effect = _FakeTinkoffError(code=70002, message="throttled")
        acc = TinkoffAccount(
            risk_gate=risk_gate, token="sb-tok",
            client=fake_client, force_sandbox=True,
        )
        with pytest.raises(BrokerRateLimitError):
            acc.place_order(sample_limit_order, healthy_portfolio_state)


# ---------------------------------------------------------------------------
# State mapping
# ---------------------------------------------------------------------------


class TestStateMapping:
    def test_mapped_states(self) -> None:
        # 1=PENDING, 3=FILLED, 5=CANCELLED
        assert _map_tinkoff_state(1)[0] == OrderState.PENDING
        assert _map_tinkoff_state(3)[0] == OrderState.FILLED
        assert _map_tinkoff_state(5)[0] == OrderState.CANCELLED
        assert _map_tinkoff_state(2)[0] == OrderState.PARTIALLY_FILLED
        assert _map_tinkoff_state(4)[0] == OrderState.REJECTED

    def test_unmapped_state_returns_unknown(self) -> None:
        state, raw = _map_tinkoff_state(999)
        assert state == OrderState.UNKNOWN
        assert raw == "999"

    def test_raw_state_preserved_in_result(self, fake_client, risk_gate) -> None:
        SandboxAccountRegistry.reset()
        fake_client.next_get_order_state_response = _StubObject(
            order_id="O-1",
            execution_report_status=999,  # unknown
            lots_requested=10,
            lots_executed=0,
            reject_reason="",
            avg_price=_StubQuotation(units=0, nano=0),
            figi="BBG004730N88",
        )
        acc = TinkoffAccount(
            risk_gate=risk_gate, token="sb-tok",
            client=fake_client, force_sandbox=True,
        )
        result = acc.get_order_state("O-1")
        assert result.state == OrderState.UNKNOWN
        assert result.raw_state == "999"


# ---------------------------------------------------------------------------
# Quotation marshalling
# ---------------------------------------------------------------------------


class TestQuotationMarshalling:
    def test_quotation_to_decimal_simple(self) -> None:
        assert _quotation_to_decimal(_DuckQuotation(units=10, nano=0)) == Decimal("10")

    def test_quotation_to_decimal_with_nano(self) -> None:
        assert _quotation_to_decimal(_DuckQuotation(units=10, nano=500_000_000)) == Decimal("10.5")

    def test_quotation_to_decimal_negative(self) -> None:
        assert _quotation_to_decimal(_DuckQuotation(units=-10, nano=0)) == Decimal("-10")

    def test_quotation_to_decimal_none(self) -> None:
        assert _quotation_to_decimal(None) == Decimal("0")

    def test_money_value_to_decimal(self) -> None:
        assert _money_value_to_decimal(_DuckQuotation(units=100, nano=0)) == Decimal("100")

    def test_to_tinkoff_quotation_returns_duck(self) -> None:
        """When the SDK is missing, _to_tinkoff_quotation returns a duck."""
        q = _to_tinkoff_quotation(Decimal("12.5"))
        assert hasattr(q, "units")
        assert hasattr(q, "nano")
        assert q.units == 12
        assert q.nano == 500_000_000


# ---------------------------------------------------------------------------
# Rate-limited broker calls
# ---------------------------------------------------------------------------


class TestRateLimiting:
    def test_place_order_consumes_token(self, fake_client, healthy_portfolio_state, risk_gate, sample_limit_order) -> None:
        """`place_order` should consume a rate-limit token."""
        SandboxAccountRegistry.reset()
        acc = TinkoffAccount(
            risk_gate=risk_gate, token="sb-tok",
            client=fake_client, force_sandbox=True,
            rate_per_sec=1000, rate_burst=2,
        )
        # Bucket starts full at burst=2.
        assert acc._bucket.available_tokens > 1.9
        acc.place_order(sample_limit_order, healthy_portfolio_state)
        # One token consumed.
        assert acc._bucket.available_tokens < 1.9


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeClientFull:
    """Minimal client for constructor tests that DOES NOT touch the broker.

    Has the surface the TinkoffAccount constructor expects (sandbox /
    orders / operations services) but each method raises NotImplementedError.
    These tests should fail BEFORE any broker call is attempted.
    """

    class _Service:
        def __getattr__(self, name):
            raise NotImplementedError(
                f"_FakeClientFull service is not implemented for {name!r}; "
                "the test should not reach this point."
            )

    @property
    def sandbox(self) -> "_Service":
        return self._Service()

    @property
    def orders(self) -> "_Service":
        return self._Service()

    @property
    def operations(self) -> "_Service":
        return self._Service()


def _FakeGate() -> RiskGate:
    return RiskGate(limits=RiskLimits(
        max_dd_pct=Decimal("15.0"),
        max_position_pct=Decimal("10.0"),
        max_sector_pct=Decimal("30.0"),
        max_daily_loss_pct=Decimal("3.0"),
    ))


class _FakeTinkoffError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _StubObject:
    def __init__(self, **kwargs) -> None:
        for k, v in kwargs.items():
            setattr(self, k, v)


class _StubQuotation:
    def __init__(self, units: int, nano: int) -> None:
        self.units = units
        self.nano = nano
