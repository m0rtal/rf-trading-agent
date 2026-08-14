"""
Shared test fixtures for the broker connector tests.

The fixtures here are imported by every `test_*.py` in this directory.
Anything that's only used by one test file should live there, not here.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from src.broker import (
    BrokerAccount,
    LimitOrder,
    MarketOrder,
    OrderResult,
    OrderSide,
    OrderState,
    PortfolioSnapshot,
    Position,
    SlicerTokenBucket,
)
from src.risk import PortfolioState, RiskGate, RiskLimits, TradeIntent


# ---------------------------------------------------------------------------
# Risk fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def risk_limits() -> RiskLimits:
    """Standard risk limits for testing."""
    return RiskLimits(
        max_dd_pct=Decimal("15.0"),
        max_position_pct=Decimal("10.0"),
        max_sector_pct=Decimal("30.0"),
        max_daily_loss_pct=Decimal("3.0"),
    )


@pytest.fixture
def risk_gate(risk_limits: RiskLimits) -> RiskGate:
    """A ready-to-use RiskGate."""
    return RiskGate(limits=risk_limits)


@pytest.fixture
def healthy_portfolio_state() -> PortfolioState:
    """A healthy portfolio: no drawdown, no loss, no positions."""
    return PortfolioState(
        total_equity=Decimal("1000000"),
        cash=Decimal("1000000"),
        positions=[],
        daily_pnl=Decimal("0"),
        peak_equity=Decimal("1000000"),
    )


# ---------------------------------------------------------------------------
# Broker fixtures
# ---------------------------------------------------------------------------


class FakeBrokerClient:
    """A duck-typed mock of the Tinkoff `Client`.

    Records every method call so tests can verify that the connector
    did (or didn't) call the broker. For the success path, returns
    a customisable response object. For the failure path, raises an
    exception with a `code` attribute (mirroring Tinkoff's `InvestError`).
    """

    def __init__(self, sandbox: bool = True, account_id: str = "SBX-001") -> None:
        self.sandbox_mode = sandbox
        self._account_id = account_id
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        # Allow per-test override of the response.
        self.next_post_response: Any = None
        self.next_post_kwargs_response: Any = None
        self.next_get_portfolio_response: Any = None
        self.next_get_order_state_response: Any = None
        self.next_cancel_response: Any = None
        self.next_open_sandbox_response: Any = None
        self.next_get_sandbox_accounts_response: Any = None
        # Allow per-test injection of side effects.
        self.post_side_effect: Any = None
        self.get_portfolio_side_effect: Any = None

    # ---- helpers used by tests ------------------------------------------

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))

    @property
    def sandbox(self) -> "FakeSandboxService":
        return FakeSandboxService(self)

    @property
    def orders(self) -> "FakeOrdersService":
        return FakeOrdersService(self)

    @property
    def operations(self) -> "FakeOperationsService":
        return FakeOperationsService(self)


class FakeSandboxService:
    def __init__(self, client: FakeBrokerClient) -> None:
        self._client = client

    def open_sandbox_account(self) -> Any:
        self._client._record("sandbox.open_sandbox_account")
        if self._client.next_open_sandbox_response is not None:
            return self._client.next_open_sandbox_response
        return _StubObject(account_id="SBX-OPENED-1")

    def get_sandbox_accounts(self) -> Any:
        self._client._record("sandbox.get_sandbox_accounts")
        if self._client.next_get_sandbox_accounts_response is not None:
            return self._client.next_get_sandbox_accounts_response
        # Return the client's configured account_id so SandboxAccountRegistry
        # caches the same value the test expects.
        return _StubObject(accounts=[_StubObject(
            account_id=self._client._account_id, opened_date="2026-01-01",
        )])

    def get_sandbox_portfolio(self, account_id: str) -> Any:
        self._client._record("sandbox.get_sandbox_portfolio", account_id)
        if self._client.get_portfolio_side_effect is not None:
            raise self._client.get_portfolio_side_effect
        if self._client.next_get_portfolio_response is not None:
            return self._client.next_get_portfolio_response
        return _StubObject(
            total_amount_portfolio=_StubMoneyValue(units=1000000, nano=0),
            available_cash=_StubMoneyValue(units=500000, nano=0),
            positions=[
                _StubObject(
                    figi="BBG004730N88",
                    quantity=_StubQuotation(units=10, nano=0),
                    average_position_price=_StubMoneyValue(units=250, nano=0),
                    current_price=_StubMoneyValue(units=260, nano=0),
                    instrument_type="share",
                ),
            ],
        )

    def get_sandbox_order_state(self, account_id: str, order_id: str) -> Any:
        self._client._record("sandbox.get_sandbox_order_state", account_id, order_id)
        if self._client.next_get_order_state_response is not None:
            return self._client.next_get_order_state_response
        return _StubObject(
            order_id=order_id,
            execution_report_status=3,  # FILLED
            lots_requested=10,
            lots_executed=10,
            reject_reason="",
            avg_price=_StubQuotation(units=250, nano=0),
            figi="BBG004730N88",
        )

    def cancel_sandbox_order(self, account_id: str, order_id: str) -> Any:
        self._client._record("sandbox.cancel_sandbox_order", account_id, order_id)
        if self._client.next_cancel_response is not None:
            return self._client.next_cancel_response
        return _StubObject(
            order_id=order_id,
            execution_report_status=5,  # CANCELLED
            lots_requested=10,
            lots_executed=0,
            reject_reason="",
            avg_price=_StubQuotation(units=0, nano=0),
            figi="BBG004730N88",
        )

    def post_sandbox_order(self, **kwargs: Any) -> Any:
        self._client._record("sandbox.post_sandbox_order", **kwargs)
        if self._client.post_side_effect is not None:
            raise self._client.post_side_effect
        if self._client.next_post_response is not None:
            return self._client.next_post_response
        return _StubObject(
            order_id=kwargs.get("order_id", "BROKER-ORDER-1"),
            execution_report_status=1,  # PENDING
            lots_requested=int(kwargs.get("quantity", 0)),
            lots_executed=0,
            reject_reason="",
            avg_price=_StubQuotation(units=0, nano=0),
            figi=kwargs.get("figi", ""),
        )


class FakeOrdersService:
    def __init__(self, client: FakeBrokerClient) -> None:
        self._client = client

    def post_order(self, **kwargs: Any) -> Any:
        self._client._record("orders.post_order", **kwargs)
        if self._client.post_side_effect is not None:
            raise self._client.post_side_effect
        return _StubObject(
            order_id=kwargs.get("order_id", "BROKER-ORDER-1"),
            execution_report_status=1,
            lots_requested=int(kwargs.get("quantity", 0)),
            lots_executed=0,
            reject_reason="",
            avg_price=_StubQuotation(units=0, nano=0),
            figi=kwargs.get("figi", ""),
        )

    def cancel_order(self, account_id: str, order_id: str) -> Any:
        self._client._record("orders.cancel_order", account_id, order_id)
        return _StubObject(
            order_id=order_id,
            execution_report_status=5,
            lots_requested=10,
            lots_executed=0,
            reject_reason="",
            avg_price=_StubQuotation(units=0, nano=0),
            figi="BBG004730N88",
        )

    def get_order_state(self, account_id: str, order_id: str) -> Any:
        self._client._record("orders.get_order_state", account_id, order_id)
        return _StubObject(
            order_id=order_id,
            execution_report_status=3,
            lots_requested=10,
            lots_executed=10,
            reject_reason="",
            avg_price=_StubQuotation(units=250, nano=0),
            figi="BBG004730N88",
        )


class FakeOperationsService:
    def __init__(self, client: FakeBrokerClient) -> None:
        self._client = client

    def get_portfolio(self, account_id: str) -> Any:
        self._client._record("operations.get_portfolio", account_id)
        if self._client.get_portfolio_side_effect is not None:
            raise self._client.get_portfolio_side_effect
        return _StubObject(
            total_amount_portfolio=_StubMoneyValue(units=1000000, nano=0),
            available_cash=_StubMoneyValue(units=500000, nano=0),
            positions=[],
        )


class _StubObject:
    """Bare-bones object that accepts any attribute access."""

    def __init__(self, **kwargs: Any) -> None:
        for k, v in kwargs.items():
            setattr(self, k, v)


class _StubMoneyValue:
    def __init__(self, units: int, nano: int) -> None:
        self.units = units
        self.nano = nano


class _StubQuotation:
    def __init__(self, units: int, nano: int) -> None:
        self.units = units
        self.nano = nano


@pytest.fixture
def fake_client() -> FakeBrokerClient:
    """A Tinkoff client mock in sandbox mode."""
    return FakeBrokerClient(sandbox=True, account_id="SBX-001")


@pytest.fixture
def fake_client_real() -> FakeBrokerClient:
    """A Tinkoff client mock in real mode."""
    return FakeBrokerClient(sandbox=False, account_id="REAL-001")


# ---------------------------------------------------------------------------
# Order fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_market_order() -> MarketOrder:
    """A small market order (10 lots). Strategy must pass mark_price in meta."""
    return MarketOrder(
        symbol="BBG004730N88",
        side=OrderSide.BUY,
        quantity=Decimal("10"),
        account_id="SBX-001",
        meta={"mark_price": "250.00"},
    )


@pytest.fixture
def sample_limit_order() -> LimitOrder:
    """A small limit order at 250."""
    return LimitOrder(
        symbol="BBG004730N88",
        side=OrderSide.BUY,
        quantity=Decimal("10"),
        price=Decimal("250.00"),
        account_id="SBX-001",
    )


# ---------------------------------------------------------------------------
# Rate-limit helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def fast_bucket() -> SlicerTokenBucket:
    """A bucket that won't slow down tests: 1000 req/sec, burst 1000."""
    return SlicerTokenBucket(rate_per_sec=1000, burst=1000)
