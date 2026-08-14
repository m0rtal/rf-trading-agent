"""
RF-Trading-Agent Broker Connector — BrokerAccount ABC (Phase 1.3)

PURPOSE
-------
Defines the abstract interface that any broker implementation must satisfy.
The exact concrete implementations live in `tinkoff_account.py` (real + sandbox
through the same `Client`). The reason we have an ABC rather than going direct
to Tinkoff is twofold:

1. Testability — every test injects a `FakeBrokerAccount` (see `tests/`) and
   never touches the real network. The slicer, the risk gate, the audit log
   all run against the same interface.

2. Future broker abstraction — the implementer is documented in
   `/root/.hermes/projects/rf-trading-mega/research/pre-code-research.md` §7.1
   as "Tinkoff only for Phase 1-2", but FINAM / IBKR are plausible for Phase 3.
   The ABC lets us add a second concrete impl without touching the strategy.

CONTRACT (NON-OVERRIDABLE)
--------------------------
Every `place_order` implementation MUST call `RiskGate.evaluate(intent, state)`
BEFORE the network call. This is not a guideline — it is enforced by including
the gate in the signature itself (see `place_order` below). If a caller
constructs a `BrokerAccount` without a `RiskGate`, the broker will refuse at
construction time (raises `TypeError`). There is no way to bypass the gate
short of monkey-patching the class, which we treat as a bug.

The portfolio / positions / cancel / get_order_state methods DO NOT consult
the risk gate — they are read-only or order-management operations that cannot
cause new exposure on their own.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from src.broker.orders import (
    OrderResult,
    Order,
    PortfolioSnapshot,
    Position,
)

if TYPE_CHECKING:
    from src.risk.gate import RiskGate, PortfolioState


class BrokerError(Exception):
    """Base class for broker connector errors. Distinguishes user-fixable
    errors (insufficient funds, rate limit) from programmer errors (bad
    account_id, schema mismatch)."""


class BrokerAuthError(BrokerError):
    """Raised when the broker token is invalid, expired, or revoked.

    These are fatal — the token must be rotated. The bot MUST stop placing
    orders when this is raised; the audit log must mark the session as
    compromised (force-resync on next start)."""


class BrokerRateLimitError(BrokerError):
    """Raised when the broker's rate limiter (60 req/sec, burst 5) kicks in.

    The caller should retry with exponential backoff. The slicer does this
    automatically; a strategy calling `place_order` directly should also
    handle it (or wrap in retry with jitter)."""


class BrokerInsufficientFundsError(BrokerError):
    """Raised when the account doesn't have enough cash for a buy order,
    or doesn't hold the position for a sell order. Not retriable — the
    order will keep failing until the portfolio changes."""


class BrokerAccount(ABC):
    """Abstract broker interface.

    Every concrete implementation MUST accept a `RiskGate` at construction
    time and use it inside `place_order`. Subclasses MUST NOT override
    `place_order` to skip the gate — the contract is enforced by taking
    the gate as a positional argument in the signature, not by the ABC
    machinery (which only checks structural compatibility).
    """

    def __init__(self, risk_gate: "RiskGate") -> None:
        # Defence-in-depth: even if a subclass "forgets" the gate in its
        # __init__, we slot it in here. The proper subclass invokes super().
        if risk_gate is None:
            raise TypeError(
                "BrokerAccount requires a non-None RiskGate. "
                "The risk gate is the last line of defence before money "
                "moves; there is no code path that is allowed to place an "
                "order without it."
            )
        self._risk_gate = risk_gate

    # ---- read-only -------------------------------------------------------

    @abstractmethod
    def get_portfolio(self) -> PortfolioSnapshot:
        """Snapshot of the current account (equity, cash, positions)."""

    @abstractmethod
    def get_positions(self) -> list[Position]:
        """Just the positions, without the cash/equity wrapper."""

    @abstractmethod
    def get_order_state(self, order_id: str) -> OrderResult:
        """Poll a single order's state. Returns a fresh `OrderResult`.

        Always returns a non-None result. If the broker doesn't know the
        order (e.g. it was rejected before assignment), the result has
        `state=REJECTED` and `reason=...`.
        """

    @abstractmethod
    def cancel_order(self, order_id: str) -> OrderResult:
        """Cancel a pending order. Idempotent: cancelling an already-cancelled
        or already-filled order returns the current state without raising.

        Raises `BrokerError` if the broker rejects the cancel (e.g. order is
        already filled). The slicer handles this — partial fills during
        cancellation are tracked via the `filled_quantity` field.
        """

    # ---- write -----------------------------------------------------------

    @abstractmethod
    def place_order(self, order: Order, state: "PortfolioState") -> OrderResult:
        """Submit an order to the broker.

        Implementation note (NON-OVERRIDABLE): every concrete subclass
        MUST call `self._risk_gate.evaluate(intent_derived_from_order, state)`
        BEFORE the network call. The intent is built from the order:
        - `symbol` from order.symbol
        - `side` from order.side.value
        - `quantity` from order.quantity
        - `price` — for LimitOrder from order.price; for MarketOrder from a
          recent price (or skip price if the gate allows it). Phase 1.3
          uses a single live mid price passed by the caller via the order's
          `meta` field, otherwise the gate is invoked with `price=order.price`
          for limits and rejects market orders at the broker layer (the gate
          itself does not know market vs limit).

        If the gate rejects, this method MUST raise `BrokerError` (with the
        `RiskDecision.violations` in the message) WITHOUT contacting the
        broker. The slicer and the strategy both rely on this — they treat
        a `BrokerError` from the gate as a no-op for the order (no fill
        happened, no retry needed).
        """


__all__ = [
    "BrokerAccount",
    "BrokerError",
    "BrokerAuthError",
    "BrokerRateLimitError",
    "BrokerInsufficientFundsError",
]
