"""Tests for the order pydantic models in src/broker/orders.py.

Coverage: model validation, immutability, fractional-lot rejection,
impractical-price rejection, OrderState mapping, Position/Portfolio math.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.broker.orders import (
    LimitOrder,
    MarketOrder,
    OrderResult,
    OrderSide,
    OrderState,
    PortfolioSnapshot,
    Position,
)


# ---------------------------------------------------------------------------
# MarketOrder validation
# ---------------------------------------------------------------------------


class TestMarketOrder:
    def test_market_order_valid(self) -> None:
        order = MarketOrder(
            symbol="SBER",
            side=OrderSide.BUY,
            quantity=Decimal("10"),
            account_id="ACC-1",
            meta={"mark_price": "250"},
        )
        assert order.symbol == "SBER"
        assert order.side == OrderSide.BUY
        assert order.quantity == Decimal("10")
        assert order.order_type == "market"
        # Client order ID is auto-generated UUID
        assert len(order.client_order_id) == 36  # UUID4 length

    def test_market_order_explicit_client_order_id(self) -> None:
        order = MarketOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
            account_id="ACC-1", client_order_id="my-uuid",
            meta={"mark_price": "250"},
        )
        assert order.client_order_id == "my-uuid"

    def test_market_order_rejects_fractional_lots(self) -> None:
        """Quantity must be INTEGER lots — Tinkoff MOEX shares trade in fixed lots."""
        with pytest.raises(ValidationError) as exc_info:
            MarketOrder(
                symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10.5"),
                account_id="ACC-1", meta={"mark_price": "250"},
            )
        assert "integer" in str(exc_info.value).lower()

    def test_market_order_rejects_zero_quantity(self) -> None:
        with pytest.raises(ValidationError):
            MarketOrder(
                symbol="SBER", side=OrderSide.BUY, quantity=Decimal("0"),
                account_id="ACC-1", meta={"mark_price": "250"},
            )

    def test_market_order_rejects_negative_quantity(self) -> None:
        with pytest.raises(ValidationError):
            MarketOrder(
                symbol="SBER", side=OrderSide.BUY, quantity=Decimal("-5"),
                account_id="ACC-1", meta={"mark_price": "250"},
            )

    def test_market_order_requires_symbol(self) -> None:
        with pytest.raises(ValidationError):
            MarketOrder(
                symbol="", side=OrderSide.BUY, quantity=Decimal("10"),
                account_id="ACC-1", meta={"mark_price": "250"},
            )

    def test_market_order_is_frozen(self) -> None:
        """Frozen model — once constructed, fields cannot be mutated."""
        order = MarketOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
            account_id="ACC-1", meta={"mark_price": "250"},
        )
        with pytest.raises(ValidationError):
            order.symbol = "GAZP"  # type: ignore[misc]

    def test_market_order_rejects_unknown_field(self) -> None:
        """extra='forbid' — typos in field names raise ValidationError."""
        with pytest.raises(ValidationError):
            MarketOrder(
                symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
                account_id="ACC-1", meta={"mark_price": "250"},
                symbo="SBER",  # typo
            )


# ---------------------------------------------------------------------------
# LimitOrder validation
# ---------------------------------------------------------------------------


class TestLimitOrder:
    def test_limit_order_valid(self) -> None:
        order = LimitOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
            price=Decimal("250.00"), account_id="ACC-1",
        )
        assert order.order_type == "limit"
        assert order.price == Decimal("250.00")

    def test_limit_order_rejects_negative_price(self) -> None:
        with pytest.raises(ValidationError):
            LimitOrder(
                symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
                price=Decimal("-100"), account_id="ACC-1",
            )

    def test_limit_order_rejects_zero_price(self) -> None:
        with pytest.raises(ValidationError):
            LimitOrder(
                symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
                price=Decimal("0"), account_id="ACC-1",
            )

    def test_limit_order_rejects_impractical_price(self) -> None:
        """A limit price of 100M+ is almost certainly a unit/decimals bug."""
        with pytest.raises(ValidationError) as exc_info:
            LimitOrder(
                symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
                price=Decimal("100000000"), account_id="ACC-1",
            )
        assert "implausibly large" in str(exc_info.value).lower()

    def test_limit_order_accepts_reasonable_high_price(self) -> None:
        """Boundary: 10M is the cutoff, 9.99M is OK."""
        order = LimitOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
            price=Decimal("9999999"), account_id="ACC-1",
        )
        assert order.price == Decimal("9999999")


# ---------------------------------------------------------------------------
# OrderResult
# ---------------------------------------------------------------------------


class TestOrderResult:
    def test_terminal_states(self) -> None:
        """FILLED, REJECTED, CANCELLED are terminal; PENDING / PARTIALLY_FILLED are not."""
        for state in [OrderState.FILLED, OrderState.REJECTED, OrderState.CANCELLED]:
            r = OrderResult(
                order_id="O-1", client_order_id="C-1", symbol="SBER",
                side=OrderSide.BUY, state=state,
            )
            assert r.is_terminal is True

        for state in [OrderState.PENDING, OrderState.PARTIALLY_FILLED, OrderState.UNKNOWN]:
            r = OrderResult(
                order_id="O-1", client_order_id="C-1", symbol="SBER",
                side=OrderSide.BUY, state=state,
            )
            assert r.is_terminal is False

    def test_results_are_frozen(self) -> None:
        r = OrderResult(
            order_id="O-1", client_order_id="C-1", symbol="SBER",
            side=OrderSide.BUY, state=OrderState.FILLED,
        )
        with pytest.raises(ValidationError):
            r.state = OrderState.REJECTED  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Position math
# ---------------------------------------------------------------------------


class TestPositionMath:
    def _pos(self, qty: str, avg: str, cur: str) -> Position:
        return Position(
            symbol="SBER", figi="BBG004730N88",
            quantity=Decimal(qty), avg_price=Decimal(avg),
            current_price=Decimal(cur),
        )

    def test_market_value(self) -> None:
        assert self._pos("10", "250", "260").market_value == Decimal("2600")

    def test_unrealised_pnl_profit(self) -> None:
        assert self._pos("10", "250", "260").unrealised_pnl == Decimal("100")

    def test_unrealised_pnl_loss(self) -> None:
        assert self._pos("10", "250", "240").unrealised_pnl == Decimal("-100")

    def test_unrealised_pnl_zero(self) -> None:
        assert self._pos("10", "250", "250").unrealised_pnl == Decimal("0")


# ---------------------------------------------------------------------------
# PortfolioSnapshot
# ---------------------------------------------------------------------------


class TestPortfolioSnapshot:
    def test_default_empty(self) -> None:
        snap = PortfolioSnapshot(
            account_id="ACC-1", total_equity_rub=Decimal("100"), cash_rub=Decimal("100"),
        )
        assert snap.positions == ()
        assert snap.cash_rub == Decimal("100")
        assert snap.is_sandbox is False
