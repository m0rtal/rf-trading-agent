"""
RF-Trading-Agent Broker Connector — Order models (Phase 1.3)

PURPOSE
-------
Pydantic models for the orders we send to the broker. These are the domain
language the slicer, the broker, and the audit log all speak. The broker
ultimately translates them into the Tinkoff `PostOrder` / `PostSandboxOrder`
gRPC calls, but the rest of the system never sees the protobuf types.

DESIGN DECISIONS
----------------
1. Two concrete order types only — `MarketOrder` and `LimitOrder`. Stop-loss
   / take-profit / iceberg are not built in the broker connector yet; the
   Tinkoff `StopOrders` service is a separate concern (out of scope for Phase 1.3).

2. `quantity` is in INSTRUMENT LOTS, not shares. Tinkoff's MOEX shares are
   traded in fixed lot sizes (e.g. SBER 10, LKOH 1). The connector accepts
   the lot count and trusts the broker to translate to share count. If a
   caller passes a non-integer lot, validation rejects it.

3. `account_id` is REQUIRED for every order. There is no "default account"
   because Phase 1.3 supports both sandbox and real accounts, and mixing them
   silently is a footgun. The connector resolves the active account_id once
   during construction and propagates it.

4. `OrderState` is a closed enum. Tinkoff returns many internal execution
   states (e.g. `EXECUTION_REPORT_STATUS_FILL` for partial fills). We collapse
   them into a small set the rest of the system reasons about:
       'pending'   — submitted, no fill yet
       'filled'    — fully executed
       'partially_filled' — some shares filled, some still pending
       'rejected'  — broker rejected the order (insufficient funds, etc.)
       'cancelled' — explicitly cancelled by us OR expired
   Anything else from Tinkoff maps to 'rejected' with a `raw_state` field.

5. `OrderResult` is immutable (`frozen=True`) once the broker returns it.
   Caller code that wants to track partial updates must use a NEW `OrderResult`
   (idempotency — same `order_id` can have multiple snapshots).

6. `client_order_id` is the connector's idempotency key. If the connector
   retries a network call, the broker will dedupe by `client_order_id`. We
   generate a UUID4 by default but the caller can override (e.g. for tests).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class OrderSide(str, Enum):
    """Direction of the order. Maps to Tinkoff `OrderDirection`."""

    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    """Type of order. Maps to Tinkoff `OrderType`."""

    MARKET = "market"
    LIMIT = "limit"


class OrderState(str, Enum):
    """Coarse-grained order state. The broker translates Tinkoff's verbose
    `OrderExecutionReportStatus` enum into one of these six values."""

    PENDING = "pending"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"  # defensive: any unmapped Tinkoff state


# ---------------------------------------------------------------------------
# Base + concrete orders
# ---------------------------------------------------------------------------


class _BaseOrder(BaseModel):
    """Internal base — never instantiated directly. Concrete subclasses are
    `MarketOrder` and `LimitOrder`. The `order_type` Literal is what the
    broker dispatches on."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Symbol as known to the broker (e.g. 'BBG004730N88' for SBER FIGI,
    # or 'SBER' for ticker — the broker normalises on submit).
    symbol: str = Field(..., min_length=1, description="Ticker or FIGI")
    side: OrderSide
    # Quantity in LOTS (integer). Tinkoff expects `quantity` in lots for
    # equity orders. Use a Decimal for consistency with the rest of the
    # system but enforce integer at the validator.
    quantity: Decimal = Field(..., gt=Decimal("0"))
    account_id: str = Field(..., min_length=1)
    # Idempotency token. If the connector retries after a network blip,
    # the broker will dedupe on this. UUID4 by default.
    client_order_id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        description="Idempotency token (UUID4 by default)",
    )
    # Optional metadata for the audit log. NOT sent to the broker.
    meta: dict[str, str] = Field(default_factory=dict)

    @field_validator("quantity")
    @classmethod
    def _quantity_is_integer_lots(cls, v: Decimal) -> Decimal:
        """Tinkoff's `quantity` for MOEX shares is in INTEGER LOTS.

        A fractional lot is a programmer error (or upstream LLM hallucination).
        Reject explicitly rather than silently rounding — silent rounding
        would also round e.g. 10.5 lots down to 10 lots, losing the user's
        intent.
        """
        if v != v.to_integral_value():
            raise ValueError(
                f"quantity must be an integer number of lots (got {v}); "
                "fractional lots are not supported by Tinkoff MOEX"
            )
        if v < 1:
            raise ValueError("quantity must be >= 1 lot")
        return v


class MarketOrder(_BaseOrder):
    """Market order: execute at best available price. No price field."""

    order_type: Literal["market"] = "market"


class LimitOrder(_BaseOrder):
    """Limit order: execute at `price` or better (buy) / worse (sell)."""

    order_type: Literal["limit"] = "limit"
    price: Decimal = Field(..., gt=Decimal("0"))

    @field_validator("price")
    @classmethod
    def _price_reasonable(cls, v: Decimal) -> Decimal:
        """Defensive upper bound: a limit price of 1 billion roubles/share
        is almost certainly a bug. Reject before the broker rejects."""
        if v > Decimal("10000000"):
            raise ValueError(
                f"price {v} is implausibly large (> 10M); "
                "check the unit (per-share vs per-lot) and decimals"
            )
        return v


# Union alias for type hints.
Order = Union[MarketOrder, LimitOrder]


# ---------------------------------------------------------------------------
# Broker response
# ---------------------------------------------------------------------------


class OrderResult(BaseModel):
    """What the broker returns after a successful `place_order` call.

    Snapshot semantics: an `OrderResult` is the state at the moment the
    broker acknowledge the order. To poll for later state changes, call
    `BrokerAccount.get_order_state(order_id)` and get a NEW `OrderResult`
    with the same `order_id` but updated `state` / `filled_quantity`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    order_id: str = Field(..., min_length=1, description="Broker-assigned order ID")
    client_order_id: str = Field(..., min_length=1)
    symbol: str
    side: OrderSide
    state: OrderState
    # How many lots were actually filled (0 if the order is still pending or
    # was rejected outright). For PARTIALLY_FILLED, this is < quantity but > 0.
    filled_quantity: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    # Average execution price across all fills. Zero if no fills yet.
    avg_fill_price: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    # When the broker acknowledged the order (UTC).
    submitted_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # When the broker last updated the state (UTC). For a freshly placed
    # order, this equals `submitted_at`.
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # If `state == REJECTED` or CANCELLED, a human-readable reason.
    # Otherwise empty. NOTE: never parrot this back to a UI without review;
    # Tinkoff's Russian text is fine for logs but ugly in dashboards.
    reason: str = ""
    # If the broker's internal state didn't map to our coarse enum, the
    # raw string is preserved here for forensics. Empty on the common path.
    raw_state: str = ""
    # Arbitrary metadata (e.g. exchange commission, figi). NOT validated.
    meta: dict[str, str] = Field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        """True if the order is in a final state (no more updates expected)."""
        return self.state in {OrderState.FILLED, OrderState.REJECTED, OrderState.CANCELLED}


# ---------------------------------------------------------------------------
# Position / Portfolio snapshots (broker-side)
# ---------------------------------------------------------------------------


class Position(BaseModel):
    """A single open position as reported by the broker.

    Distinct from `src.risk.gate.Position` (which is the risk-side view).
    The broker-side model has `figi` (Tinkoff's internal ID) and `instrument_type`
    that the risk-side model does not.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str = Field(..., min_length=1)
    figi: str = Field(..., min_length=1, description="Tinkoff Financial Instrument Global Identifier")
    quantity: Decimal = Field(..., ge=Decimal("0"), description="Lots held (0 = closed)")
    avg_price: Decimal = Field(..., gt=Decimal("0"), description="Average entry price")
    current_price: Decimal = Field(..., gt=Decimal("0"), description="Last traded price")
    instrument_type: str = Field(default="share", description="share / bond / etf / ...")
    # In which currency the price is denominated. Default 'RUB' for MOEX.
    currency: str = Field(default="RUB", min_length=3, max_length=3)

    @property
    def market_value(self) -> Decimal:
        """Position value at current_price."""
        return self.quantity * self.current_price

    @property
    def unrealised_pnl(self) -> Decimal:
        """Unrealised P&L at current_price (positive = profit)."""
        return (self.current_price - self.avg_price) * self.quantity


class PortfolioSnapshot(BaseModel):
    """Point-in-time snapshot of the broker account.

    Used by the audit log and the risk agent's reconciliation cron.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str = Field(..., min_length=1)
    total_equity_rub: Decimal = Field(..., ge=Decimal("0"))
    cash_rub: Decimal = Field(..., ge=Decimal("0"))
    positions: tuple[Position, ...] = Field(default_factory=tuple)
    # True if this snapshot was taken from a Tinkoff sandbox account.
    is_sandbox: bool = False
    taken_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


__all__ = [
    "OrderSide",
    "OrderType",
    "OrderState",
    "MarketOrder",
    "LimitOrder",
    "Order",
    "OrderResult",
    "Position",
    "PortfolioSnapshot",
]
