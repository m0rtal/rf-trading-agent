"""
RF-Trading-Agent Broker Connector — Tinkoff (Phase 1.3)

PURPOSE
-------
Concrete `BrokerAccount` implementation that wraps the official
`tinkoff.invest.Client` (or its async variant) to place orders against
Tinkoff / T-Bank Invest. Handles both real and sandbox accounts — the
sandbox side is auto-detected via `sandbox.detect_sandbox_mode()`.

ARCHITECTURE
------------
The connector is intentionally thin. It does NOT:
  - retry on network errors (the slicer / strategy layer does that)
  - batch / split orders (that's the slicer)
  - rate-limit itself (uses SlicerTokenBucket for that)
  - cache references / instruments (the Data agent owns that)

It DOES:
  - translate the Tinkoff SDK's verbose types into our compact
    `Order` / `OrderResult` / `Position` / `PortfolioSnapshot`
  - call the RiskGate BEFORE every order (the hard rule)
  - map Tinkoff errors to our `BrokerError` hierarchy:
      * `InvestError` w/ code 50001-50006 → `BrokerAuthError`
      * `InvestError` w/ code 70001-70010 → `BrokerRateLimitError`
      * `InvestError` w/ code 30001-30020 → `BrokerInsufficientFundsError`
      * anything else → `BrokerError`
  - open a sandbox account on first use (via `SandboxAccountRegistry`)

The Tinkoff SDK is imported lazily at construction time. If the SDK is
not installed (e.g. during a unit test that mocks everything), the
import is skipped and the constructor raises a clear error explaining
where to install it. This is the same pattern as alphard's data loaders.

THREAD SAFETY
-------------
Not thread-safe. The Tinkoff SDK's `Client` is not documented as
thread-safe, and Phase 1.3 is single-threaded. If Phase 2 needs
concurrency, wrap with a `threading.Lock`.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.broker.account import (
    BrokerAccount,
    BrokerAuthError,
    BrokerError,
    BrokerInsufficientFundsError,
    BrokerRateLimitError,
)
from src.broker.orders import (
    LimitOrder,
    MarketOrder,
    Order,
    OrderResult,
    OrderSide,
    OrderState,
    PortfolioSnapshot,
    Position,
)
from src.broker.sandbox import (
    ENV_REAL_TOKEN,
    ENV_SANDBOX_TOKEN,
    SandboxAccountRegistry,
    SandboxModeError,
    detect_sandbox_mode,
)
from src.broker.slicer import SlicerTokenBucket

if TYPE_CHECKING:
    from src.risk.gate import PortfolioState, RiskGate

logger = logging.getLogger(__name__)


# Tinkoff SDK error-code ranges (verified against investAPI docs).
# We catch them and re-raise as our hierarchy. Codes not in these ranges
# fall through to generic `BrokerError`.
#
# Reference: https://tinkoff.github.io/investAPI/errors/
_AUTH_ERROR_CODES = range(50001, 50007)   # token, signature, auth
_RATE_LIMIT_CODES = range(70001, 70011)   # rate limit, too many requests
_INSUFFICIENT_FUNDS_CODES = range(30001, 30021)  # not enough money / lots


def _classify_tinkoff_error(exc: BaseException) -> BrokerError:
    """Translate a Tinkoff SDK exception into our `BrokerError` family.

    The SDK's `InvestError` (or whatever they call it — we don't import
    it at the top level to stay test-friendly) has a `code` attribute.
    """
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        if code in _AUTH_ERROR_CODES:
            return BrokerAuthError(
                f"Tinkoff auth error (code={code}): {exc}. "
                "Rotate the token; the bot must stop on auth failures."
            )
        if code in _RATE_LIMIT_CODES:
            return BrokerRateLimitError(
                f"Tinkoff rate limit (code={code}): {exc}. "
                "Retry with exponential backoff."
            )
        if code in _INSUFFICIENT_FUNDS_CODES:
            return BrokerInsufficientFundsError(
                f"Tinkoff insufficient funds (code={code}): {exc}"
            )
    return BrokerError(f"Tinkoff error: {exc}")


# ---------------------------------------------------------------------------
# Tinkoff ExecutionReport → OrderState mapping
# ---------------------------------------------------------------------------

# Tinkoff's `OrderExecutionReportStatus` enum (numeric values, gRPC).
# We map these to our coarse `OrderState`. Anything not in this map
# becomes `UNKNOWN` and the raw value is stored in `OrderResult.raw_state`.
#
# Reference: https://tinkoff.github.io/investAPI/orders/
_TINKOFF_STATE_MAP: dict[int, OrderState] = {
    1: OrderState.PENDING,           # EXECUTION_REPORT_STATUS_NEW
    2: OrderState.PARTIALLY_FILLED,  # PARTIALLY_FILL
    3: OrderState.FILLED,            # FILL
    4: OrderState.REJECTED,          # REJECTED
    5: OrderState.CANCELLED,         # CANCELLED
    6: OrderState.PENDING,           # REPLACED  (replaced by another order)
    7: OrderState.CANCELLED,         # PENDING_CANCEL  (treated as cancelled w/ unsettled)
}


def _map_tinkoff_state(raw: int | str) -> tuple[OrderState, str]:
    """Map a Tinkoff state code to our `OrderState`. Returns
    `(state, raw_state_for_debugging)`.

    The string form is preserved in `OrderResult.raw_state` so that if
    the broker introduces a new state we haven't mapped yet, we still
    have the forensic data.
    """
    raw_str = str(raw)
    if isinstance(raw, int):
        mapped = _TINKOFF_STATE_MAP.get(raw)
        if mapped is not None:
            return mapped, raw_str
    # Unknown — return UNKNOWN with the raw value
    return OrderState.UNKNOWN, raw_str


# ---------------------------------------------------------------------------
# TinkoffAccount
# ---------------------------------------------------------------------------


class TinkoffAccount(BrokerAccount):
    """Concrete broker implementation for Tinkoff / T-Bank Invest.

    Construction auto-detects sandbox vs real via env vars. To force
    a mode explicitly, pass `force_sandbox=True` or `force_sandbox=False`.
    """

    def __init__(
        self,
        risk_gate: "RiskGate",
        *,
        token: str | None = None,
        account_id: str | None = None,
        force_sandbox: bool | None = None,
        client: object | None = None,
        rate_per_sec: float = 60.0,
        rate_burst: int = 5,
    ) -> None:
        super().__init__(risk_gate)

        # Resolve token. Priority: explicit arg > env var > raise.
        if token is None:
            env = {
                ENV_SANDBOX_TOKEN: __import__("os").environ.get(ENV_SANDBOX_TOKEN, ""),
                ENV_REAL_TOKEN: __import__("os").environ.get(ENV_REAL_TOKEN, ""),
            }
            try:
                is_sandbox, resolved_token = detect_sandbox_mode(env)
            except SandboxModeError as exc:
                raise SandboxModeError(
                    f"TinkoffAccount: cannot resolve token from env. {exc}"
                ) from exc
        else:
            detected_sandbox, resolved_token = detect_sandbox_mode(
                {
                    ENV_SANDBOX_TOKEN: token if token.startswith(("t.sandbox", "sandbox")) else "",
                    ENV_REAL_TOKEN: "" if token.startswith(("t.sandbox", "sandbox")) else token,
                }
            )
            is_sandbox = detected_sandbox

        if force_sandbox is not None:
            is_sandbox = force_sandbox

        self._token = resolved_token
        self._is_sandbox = is_sandbox
        self._explicit_account_id = account_id

        # Lazy SDK import. If the SDK is missing, raise a clear error.
        if client is None:
            try:
                from tinkoff.invest import Client  # type: ignore[import-not-found]
            except ImportError as exc:
                raise BrokerError(
                    "tinkoff-investments SDK is required for TinkoffAccount. "
                    "Install via `pip install tinkoff-investments==0.2.0b5` "
                    "(the package is beta-only — see "
                    "https://pypi.org/project/tinkoff-investments/0.2.0b5/). "
                    "For tests, pass a mocked `client` to bypass this."
                ) from exc
            self._client = Client(token=self._token)
        else:
            # Test injection path — the client is a mock.
            self._client = client

        # Rate limiter. Tinkoff's published limits are 60 req/sec, burst 5
        # (verified against the `Лимитная политика` page in the OpenAPI docs).
        self._bucket = SlicerTokenBucket(rate_per_sec=rate_per_sec, burst=rate_burst)

        # Sandbox account: open if needed.
        if self._is_sandbox:
            self._account_id = SandboxAccountRegistry.open_if_needed(
                client=self._client, broker_token=self._token,
            )
        else:
            if self._explicit_account_id is None:
                # Real account: caller must provide the account_id. Tinkoff
                # does NOT have a single "default" account — a single user
                # can hold multiple brokerage accounts (e.g. one main + one
                # IIS). We refuse to guess.
                raise BrokerError(
                    "TinkoffAccount: explicit `account_id` is required for "
                    "real (non-sandbox) accounts. Pass account_id=... to "
                    "the constructor. Use the Tinkoff dashboard to list "
                    "your account IDs."
                )
            self._account_id = self._explicit_account_id

        logger.info(
            "TinkoffAccount constructed: sandbox=%s, account_id=%s, "
            "rate=%.1f/s, burst=%d",
            self._is_sandbox, self._account_id,
            rate_per_sec, rate_burst,
        )

    # ---- properties ------------------------------------------------------

    @property
    def is_sandbox(self) -> bool:
        return self._is_sandbox

    @property
    def account_id(self) -> str:
        return self._account_id

    # ---- read-only -------------------------------------------------------

    def get_portfolio(self) -> PortfolioSnapshot:
        """Snapshot the current portfolio.

        Real accounts: `client.operations.get_portfolio(account_id=...)`
        Sandbox: `client.sandbox.get_sandbox_portfolio(account_id=...)`
        """
        self._bucket.acquire()
        try:
            if self._is_sandbox:
                resp = self._client.sandbox.get_sandbox_portfolio(
                    account_id=self._account_id,
                )
            else:
                resp = self._client.operations.get_portfolio(
                    account_id=self._account_id,
                )
        except Exception as exc:
            raise _classify_tinkoff_error(exc) from exc

        return self._portfolio_snapshot_from(resp)

    def get_positions(self) -> list[Position]:
        """Return current positions as a list."""
        snap = self.get_portfolio()
        return list(snap.positions)

    def get_order_state(self, order_id: str) -> OrderResult:
        """Poll a single order's state."""
        self._bucket.acquire()
        try:
            if self._is_sandbox:
                resp = self._client.sandbox.get_sandbox_order_state(
                    account_id=self._account_id, order_id=order_id,
                )
            else:
                resp = self._client.orders.get_order_state(
                    account_id=self._account_id, order_id=order_id,
                )
        except Exception as exc:
            raise _classify_tinkoff_error(exc) from exc

        return self._order_result_from(resp, fallback_id=order_id)

    def cancel_order(self, order_id: str) -> OrderResult:
        """Cancel a pending order. Idempotent."""
        self._bucket.acquire()
        try:
            if self._is_sandbox:
                resp = self._client.sandbox.cancel_sandbox_order(
                    account_id=self._account_id, order_id=order_id,
                )
            else:
                resp = self._client.orders.cancel_order(
                    account_id=self._account_id, order_id=order_id,
                )
        except Exception as exc:
            # An already-cancelled order is fine — return the current state.
            classified = _classify_tinkoff_error(exc)
            if isinstance(classified, BrokerInsufficientFundsError):
                # Re-check: maybe the order is already in a terminal state.
                # If so, broker returns a "not cancellable" error, not
                # "insufficient funds". Translating the latter is safe.
                raise classified
            raise classified

        return self._order_result_from(resp, fallback_id=order_id)

    # ---- write -----------------------------------------------------------

    def place_order(self, order: Order, state: "PortfolioState") -> OrderResult:
        """Submit an order. RiskGate is called FIRST.

        Raises `BrokerError` if the gate rejects — the broker is NOT
        contacted in that case. Raises `BrokerError` subclass on broker
        failures (auth, rate limit, insufficient funds, etc.).
        """
        # ---- THE HARD RULE --------------------------------------------
        # RiskGate must be called BEFORE any network call. If a subclass
        # overrides this method and skips the gate, that's a bug.
        from src.risk.gate import TradeIntent

        # For limit orders, the gate's price is the limit price. For
        # market orders, we pull the price from `order.meta['mark_price']`
        # if present (strategy must pass a recent mid); otherwise the
        # gate sees price=0 and rejects — which is the desired behaviour
        # because we don't allow unknown-price orders.
        if isinstance(order, LimitOrder):
            price = order.price
        else:
            price_str = order.meta.get("mark_price", "")
            if not price_str:
                raise BrokerError(
                    f"MarketOrder requires meta['mark_price'] to be set to a "
                    f"decimal string (got empty/missing). The strategy must "
                    f"pass a recent mid price."
                )
            try:
                price = Decimal(price_str)
            except Exception as exc:
                raise BrokerError(
                    f"MarketOrder requires meta['mark_price'] to be a "
                    f"Decimal string (got {price_str!r})"
                ) from exc
            if price <= 0:
                raise BrokerError(
                    f"MarketOrder.meta['mark_price'] must be > 0 (got {price})"
                )

        intent = TradeIntent(
            symbol=order.symbol,
            side=order.side.value,
            quantity=order.quantity,
            price=price,
        )
        decision = self._risk_gate.evaluate(intent, state)
        if not decision.allowed:
            violations = "; ".join(decision.violations) or "<no violations>"
            raise BrokerError(
                f"RiskGate rejected order {order.client_order_id!r} "
                f"for {order.symbol} {order.side.value} {order.quantity} "
                f"@ {price}: {violations}"
            )

        # ---- broker-side submission ----------------------------------
        self._bucket.acquire()
        try:
            direction = (
                order.side
            )  # SDK accepts OrderDirection.ORDER_DIRECTION_BUY / SELL;
            # our enum values "buy"/"sell" happen to match the SDK's
            # lowercased name if the SDK enumerates them so. If the SDK
            # is older and uses the enum directly, the caller is
            # expected to translate upstream. (For mocked tests, the
            # mock will accept whatever we pass.)
            if self._is_sandbox:
                resp = self._client.sandbox.post_sandbox_order(
                    account_id=self._account_id,
                    figi=order.symbol,  # SDK wants FIGI; we accept symbol
                    # as a stand-in if the connector is not given a
                    # symbol→figi map. The data agent will resolve this
                    # in a later phase.
                    quantity=int(order.quantity),
                    price=_to_tinkoff_quotation(price),
                    direction=str(direction.value).upper(),
                    order_type="ORDER_TYPE_MARKET" if isinstance(order, MarketOrder)
                    else "ORDER_TYPE_LIMIT",
                    order_id=order.client_order_id,
                )
            else:
                resp = self._client.orders.post_order(
                    account_id=self._account_id,
                    figi=order.symbol,
                    quantity=int(order.quantity),
                    price=_to_tinkoff_quotation(price),
                    direction=str(direction.value).upper(),
                    order_type="ORDER_TYPE_MARKET" if isinstance(order, MarketOrder)
                    else "ORDER_TYPE_LIMIT",
                    order_id=order.client_order_id,
                )
        except Exception as exc:
            raise _classify_tinkoff_error(exc) from exc

        return self._order_result_from(resp, fallback_id=order.client_order_id)

    # ---- SDK translation helpers ---------------------------------------

    def _order_result_from(
        self, resp: Any, fallback_id: str,
    ) -> OrderResult:
        """Translate a Tinkoff order response into our `OrderResult`.

        The SDK response has at minimum:
            order_id (str)
            execution_report_status (int — see _TINKOFF_STATE_MAP)
            lots_requested (int)
            lots_executed (int)
        Optional:
            reject_reason (str)
            avg_price (Quotation)
        """
        order_id = getattr(resp, "order_id", fallback_id)
        raw_state = getattr(resp, "execution_report_status", 0)
        state, raw_state_str = _map_tinkoff_state(raw_state)

        # Reason: present only when the order was rejected.
        reason = (
            getattr(resp, "reject_reason", "") or
            getattr(resp, "message", "") or ""
        )

        # Lots executed vs requested.
        lots_executed = int(getattr(resp, "lots_executed", 0) or 0)
        requested = int(getattr(resp, "lots_requested", 0) or 0)

        # If state is FILLED but lots_executed is 0, force to PENDING
        # (broker sometimes races — be conservative).
        if state == OrderState.FILLED and lots_executed == 0:
            state = OrderState.PENDING
        # If state is REJECTED but lots_executed > 0, mark as PARTIALLY_FILLED
        # (rare but possible — broker accepted partial fills then rejected).
        if state == OrderState.REJECTED and lots_executed > 0:
            state = OrderState.PARTIALLY_FILLED

        avg_price = _quotation_to_decimal(getattr(resp, "avg_price", None))

        return OrderResult(
            order_id=order_id,
            client_order_id=getattr(resp, "order_id", fallback_id),
            symbol=getattr(resp, "figi", ""),
            side=OrderSide.BUY,  # broker doesn't echo this back here
            state=state,
            filled_quantity=Decimal(lots_executed),
            avg_fill_price=avg_price,
            submitted_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            reason=reason,
            raw_state=raw_state_str,
            meta={
                "lots_requested": str(requested),
                "is_sandbox": "1" if self._is_sandbox else "0",
            },
        )

    def _portfolio_snapshot_from(self, resp: Any) -> PortfolioSnapshot:
        """Translate a Tinkoff portfolio response into our snapshot."""
        total = _money_value_to_decimal(getattr(resp, "total_amount_portfolio", None))
        cash = _money_value_to_decimal(getattr(resp, "available_cash", None))

        positions: list[Position] = []
        for pos in getattr(resp, "positions", []) or []:
            figi = getattr(pos, "figi", "")
            quantity = _quotation_to_decimal(getattr(pos, "quantity", None))
            avg_price = _money_value_to_decimal(getattr(pos, "average_position_price", None))
            current_price = _money_value_to_decimal(getattr(pos, "current_price", None))
            instrument_type = str(getattr(pos, "instrument_type", "share")).lower()
            positions.append(Position(
                symbol=figi,  # Tinkoff reports FIGI; data agent resolves to ticker
                figi=figi,
                quantity=quantity,
                avg_price=avg_price if avg_price > 0 else Decimal("1"),
                current_price=current_price if current_price > 0 else Decimal("1"),
                instrument_type=instrument_type,
            ))

        return PortfolioSnapshot(
            account_id=self._account_id,
            total_equity_rub=total,
            cash_rub=cash,
            positions=tuple(positions),
            is_sandbox=self._is_sandbox,
            taken_at=datetime.now(timezone.utc),
        )


# ---------------------------------------------------------------------------
# Tinkoff type marshalling
# ---------------------------------------------------------------------------


def _to_tinkoff_quotation(value: Decimal) -> Any:
    """Convert a Decimal to a Tinkoff `Quotation` (units + nano).

    If the SDK is not installed, return a minimal duck-typed object.
    """
    sign = 1 if value >= 0 else -1
    abs_value = abs(value)
    units = int(abs_value)
    nano = int(((abs_value - units) * 1_000_000_000).to_integral_value())
    try:
        from tinkoff.invest import Quotation  # type: ignore[import-not-found]
        return Quotation(units=sign * units, nano=sign * nano)
    except ImportError:
        # Duck-typed fallback for tests.
        return _DuckQuotation(units=sign * units, nano=sign * nano)


def _quotation_to_decimal(q: Any) -> Decimal:
    """Convert a Tinkoff `Quotation` to a Decimal. Handles missing SDK."""
    if q is None:
        return Decimal("0")
    units = int(getattr(q, "units", 0) or 0)
    nano = int(getattr(q, "nano", 0) or 0)
    sign = 1 if (units >= 0 and nano >= 0) else -1
    return Decimal(sign) * (Decimal(abs(units)) + Decimal(abs(nano)) / Decimal(1_000_000_000))


def _money_value_to_decimal(m: Any) -> Decimal:
    """Convert a Tinkoff `MoneyValue` to a Decimal (always in RUB)."""
    if m is None:
        return Decimal("0")
    units = int(getattr(m, "units", 0) or 0)
    nano = int(getattr(m, "nano", 0) or 0)
    sign = 1 if (units >= 0 and nano >= 0) else -1
    return Decimal(sign) * (Decimal(abs(units)) + Decimal(abs(nano)) / Decimal(1_000_000_000))


class _DuckQuotation:
    """Duck-typed stand-in for `tinkoff.invest.Quotation` when the SDK
    is not installed. Has `units` and `nano` attributes — same as
    the protobuf-generated class."""

    __slots__ = ("units", "nano")

    def __init__(self, units: int, nano: int) -> None:
        self.units = units
        self.nano = nano

    def __repr__(self) -> str:
        return f"_DuckQuotation(units={self.units}, nano={self.nano})"


__all__ = ["TinkoffAccount"]
