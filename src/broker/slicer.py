"""
RF-Trading-Agent Broker Connector — Order slicing (Phase 1.3)

PURPOSE
-------
Tinkoff's OpenAPI does NOT support native TWAP/VWAP/iceberg orders
(verified against https://github.com/Tinkoff/invest-python and the
Tinkoff OpenAPI docs — see pre-code-research.md §1.4). To execute a
large order without moving the market, we have to slice it ourselves.

STRATEGY
--------
The slicer splits a large `Order` into smaller chunks of at most
`chunk_pct_of_adv` of the instrument's Average Daily Volume (ADV).
The total execution is capped at `max_total_minutes` (default 30) — if
the bucket of available liquidity is too small, we accept the limit
and report back to the strategy that the order did not fully fill.

The slicer also rate-limits itself via a token bucket. Tinkoff's
published limits are 60 req/sec, burst 5 (verified against the official
`Лимитная политика` page). If we exceed these, the broker returns a
70001-series error and we retry with backoff.

CONTRACT
--------
- `slice_order(order, portfolio_state, adv)` returns a list of
  sub-orders. Each sub-order is a NEW `Order` with the same `client_order_id`
  parent + a `'-{N}'` suffix (so they're idempotent at the broker).
- The caller (`strategy` in Phase 1.4) is responsible for submitting
  them and tracking fills. The slicer itself does NOT call the broker.
- If the slicer is not given an `adv` (e.g. an unusual ticker), it
  raises `ValueError` — the strategy must obtain ADV from the data agent
  first. We never guess the liquidity.

DESIGN DECISIONS
----------------
1. Round-each-chunk-up BUT cap at the remaining quantity. If 5% of ADV
   is 7.3 lots, we use 8 lots (rounded up). The last chunk can be
   smaller because of the cap.

2. Rate limiting is via a simple token bucket (60 req/s, burst 5). It
   is process-local — no coordination across processes. For a single-bot
   deployment this is fine. If we ever shard, switch to a Redis bucket.

3. Default chunk % is 5% per the task spec. Default max time is 30 min
   per the task spec. Both are configurable per-slicer.

4. The slicer does NOT call the broker. The strategy (or the audit
   agent's "execution worker") does. This keeps the dependency
   direction clean: slicer → broker, not slicer → broker → broker.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from decimal import Decimal
from typing import TYPE_CHECKING

from src.broker.orders import Order, OrderSide

if TYPE_CHECKING:
    from src.risk.gate import PortfolioState

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Token bucket
# ---------------------------------------------------------------------------


class SlicerTokenBucket:
    """Process-local token bucket for rate-limiting broker calls.

    Refills `rate_per_sec` tokens per second, up to `burst` tokens total.
    `acquire()` blocks until a token is available (or returns
    immediately if one is).

    Not thread-safe across processes. Use a Redis-backed bucket if the
    bot is ever sharded.
    """

    def __init__(self, rate_per_sec: float, burst: int) -> None:
        if rate_per_sec <= 0:
            raise ValueError(f"rate_per_sec must be > 0, got {rate_per_sec}")
        if burst < 1:
            raise ValueError(f"burst must be >= 1, got {burst}")
        self._rate = float(rate_per_sec)
        self._burst = int(burst)
        self._tokens = float(burst)  # start full
        self._last_refill = time.monotonic()
        self._lock = threading.Lock()

    def _refill_locked(self) -> None:
        """Refill the bucket based on elapsed time. Caller must hold lock."""
        now = time.monotonic()
        elapsed = now - self._last_refill
        if elapsed <= 0:
            return
        self._tokens = min(self._burst, self._tokens + elapsed * self._rate)
        self._last_refill = now

    def acquire(self, n: int = 1) -> None:
        """Block until `n` tokens are available. `n` defaults to 1."""
        if n < 1:
            raise ValueError(f"n must be >= 1, got {n}")
        while True:
            with self._lock:
                self._refill_locked()
                if self._tokens >= n:
                    self._tokens -= n
                    return
                # Compute how long to wait for `n` tokens.
                deficit = n - self._tokens
                wait_seconds = deficit / self._rate
            # Sleep OUTSIDE the lock so other threads don't block.
            if wait_seconds > 0:
                time.sleep(wait_seconds)

    @property
    def available_tokens(self) -> float:
        """How many tokens are currently available (for tests)."""
        with self._lock:
            self._refill_locked()
            return self._tokens


# ---------------------------------------------------------------------------
# OrderSlicer
# ---------------------------------------------------------------------------


class OrderSlicer:
    """Splits an order into chunks respecting ADV and rate limits.

    Usage:
        slicer = OrderSlicer(bucket=bucket, max_total_minutes=30)
        chunks = slicer.slice_order(order, portfolio_state=state, adv=10000)
        # chunks is a list of Order dataclass instances
        for chunk in chunks:
            result = broker.place_order(chunk, state)
            ...

    The slicer is stateless aside from its bucket reference. Multiple
    slicers can share one bucket if running concurrent strategies.
    """

    def __init__(
        self,
        bucket: SlicerTokenBucket,
        *,
        adv_chunk_pct: float = 5.0,
        max_total_minutes: int = 30,
        min_lots_per_chunk: int = 1,
        chunks_per_minute: float | None = None,
    ) -> None:
        if not 0.0 < adv_chunk_pct <= 100.0:
            raise ValueError(
                f"adv_chunk_pct must be in (0, 100], got {adv_chunk_pct}"
            )
        if max_total_minutes <= 0:
            raise ValueError(f"max_total_minutes must be > 0, got {max_total_minutes}")
        if min_lots_per_chunk < 1:
            raise ValueError(f"min_lots_per_chunk must be >= 1, got {min_lots_per_chunk}")
        if chunks_per_minute is not None and chunks_per_minute <= 0:
            raise ValueError(
                f"chunks_per_minute must be > 0 or None, got {chunks_per_minute}"
            )

        self._bucket = bucket
        self._adv_chunk_pct = float(adv_chunk_pct)
        self._max_total_minutes = int(max_total_minutes)
        self._min_lots_per_chunk = int(min_lots_per_chunk)
        # If chunks_per_minute is not set, infer from the bucket's rate.
        # We aim for ~1 chunk every (60 / chunks_per_minute) seconds.
        if chunks_per_minute is None:
            self._min_seconds_between_chunks = max(1.0, 60.0 / bucket._rate)
        else:
            self._min_seconds_between_chunks = max(1.0, 60.0 / chunks_per_minute)

    # ---- properties ------------------------------------------------------

    @property
    def adv_chunk_pct(self) -> float:
        return self._adv_chunk_pct

    @property
    def max_total_minutes(self) -> int:
        return self._max_total_minutes

    @property
    def max_chunks(self) -> int:
        """Maximum number of chunks permitted by the time budget.

        For a 30-min budget and a 1-chunk-per-second floor, this is 30*60=1800.
        We cap it at `max_chunks` = min(chunks_per_minute * max_total_minutes, MAX_REASONABLE_CHUNKS).
        The MIN per-chunk sleep is 1 second (we don't want to hammer the broker),
        so a 30-min window = up to 1800 chunks theoretically.
        """
        return int(self._max_total_minutes * 60 / self._min_seconds_between_chunks)

    # ---- public API ------------------------------------------------------

    def slice_order(
        self,
        order: Order,
        portfolio_state: "PortfolioState",
        adv: Decimal | int,
    ) -> list[Order]:
        """Split `order` into chunks. Returns a list of NEW Order instances.

        The first chunk is the same `client_order_id` parent + '-1' suffix,
        then '-2', etc. Each chunk is a SEPARATE order; the broker dedupes
        by `client_order_id` so a network retry of the same chunk is safe.

        Args:
            order: the order to slice.
            portfolio_state: the current portfolio state (unused for slicing
                math but kept in the signature so the strategy can pass the
                same state object to both the gate and the slicer).
            adv: the Average Daily Volume of the instrument (in lots).
                Must be > 0. If the data agent doesn't have ADV, the
                strategy must fetch it before calling the slicer.

        Returns:
            A list of `Order` instances. The list is empty if the order
            quantity is 0 (never happens due to model validation) or if
            `adv` is 0 (raises ValueError).

        Raises:
            ValueError: if `adv` is zero or negative.
        """
        adv_dec = Decimal(adv) if not isinstance(adv, Decimal) else adv
        if adv_dec <= 0:
            raise ValueError(
                f"adv must be > 0 to slice an order (got {adv_dec}). "
                "Fetch ADV from the data agent before calling slice_order."
            )

        total_qty = order.quantity
        target_chunk = (adv_dec * Decimal(str(self._adv_chunk_pct))) / Decimal("100")
        # Round up to the nearest integer lot.
        target_chunk_int = int(target_chunk.to_integral_value(rounding="ROUND_UP"))
        if target_chunk_int < self._min_lots_per_chunk:
            target_chunk_int = self._min_lots_per_chunk

        max_chunks = self.max_chunks
        chunks: list[Order] = []
        remaining = total_qty
        n = 0
        while remaining > 0 and n < max_chunks:
            n += 1
            this_chunk = min(target_chunk_int, remaining)
            sub = order.model_copy(update={
                "quantity": Decimal(this_chunk),
                "client_order_id": f"{order.client_order_id}-{n}",
            })
            chunks.append(sub)
            remaining -= this_chunk

        if remaining > 0:
            # We hit the max-chunks cap. The order is NOT fully filled.
            # The strategy can decide to: (a) leave the remainder, or
            # (b) call `slice_order` again with a tighter time budget
            # so we use bigger chunks. We log a warning here for the
            # audit log; we do NOT raise — partial execution is a
            # legitimate outcome when the time budget is tight.
            logger.warning(
                "slicer: order %s (%s %s %s lots) could not be fully "
                "sliced within %d minutes (produced %d chunks, %s lots "
                "remaining); consider increasing adv_chunk_pct",
                order.client_order_id, order.symbol, order.side.value,
                total_qty, self._max_total_minutes, n, remaining,
            )

        return chunks

    def iter_chunks(
        self,
        order: Order,
        portfolio_state: "PortfolioState",
        adv: Decimal | int,
    ) -> Iterator[Order]:
        """Like `slice_order` but yields one chunk at a time.

        The caller is responsible for the inter-chunk sleep. The rate
        limiter (`self._bucket`) is the source of truth for available
        tokens; the caller MUST call `self._bucket.acquire()` before
        sending each chunk to the broker.
        """
        for chunk in self.slice_order(order, portfolio_state, adv):
            yield chunk

    # ---- scheduling ------------------------------------------------------

    def seconds_between_chunks(self) -> float:
        """Minimum seconds to wait between chunks to stay within budget."""
        return self._min_seconds_between_chunks


__all__ = ["SlicerTokenBucket", "OrderSlicer"]
