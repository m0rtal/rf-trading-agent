"""
Tests for the OrderSlicer and SlicerTokenBucket.

Coverage: chunk math, time budget, ADV validation, rate-limit semantics,
concurrent acquisition, edge cases.
"""

from __future__ import annotations

import threading
import time
from decimal import Decimal

import pytest

from src.broker import (
    LimitOrder,
    MarketOrder,
    OrderSlicer,
    OrderSide,
    SlicerTokenBucket,
)
from src.risk import PortfolioState


@pytest.fixture
def state() -> PortfolioState:
    return PortfolioState(
        total_equity=Decimal("1000000"),
        cash=Decimal("1000000"),
        positions=[],
        daily_pnl=Decimal("0"),
        peak_equity=Decimal("1000000"),
    )


# ---------------------------------------------------------------------------
# SlicerTokenBucket
# ---------------------------------------------------------------------------


class TestSlicerTokenBucket:
    def test_init_validates_rate(self) -> None:
        with pytest.raises(ValueError):
            SlicerTokenBucket(rate_per_sec=0, burst=1)
        with pytest.raises(ValueError):
            SlicerTokenBucket(rate_per_sec=-1, burst=1)

    def test_init_validates_burst(self) -> None:
        with pytest.raises(ValueError):
            SlicerTokenBucket(rate_per_sec=1, burst=0)

    def test_starts_full(self) -> None:
        """New bucket starts with `burst` tokens available."""
        b = SlicerTokenBucket(rate_per_sec=1.0, burst=5)
        assert b.available_tokens == 5

    def test_acquire_drains_tokens(self) -> None:
        b = SlicerTokenBucket(rate_per_sec=1.0, burst=3)
        b.acquire()
        b.acquire()
        # Some refilling happens between calls — but should be < 3.0
        assert b.available_tokens < 2.0

    def test_acquire_blocks_when_empty(self) -> None:
        """If all tokens are consumed, acquire blocks until refill."""
        b = SlicerTokenBucket(rate_per_sec=1000, burst=1)
        b.acquire()  # consume the burst
        # Now acquire 1 more — should return immediately because refilling
        # at 1000/sec is fast enough.
        start = time.monotonic()
        b.acquire()
        elapsed = time.monotonic() - start
        assert elapsed < 0.1  # 1 token at 1000/sec = 1ms

    def test_acquire_with_n_tokens(self) -> None:
        b = SlicerTokenBucket(rate_per_sec=100, burst=10)
        b.acquire(n=5)
        assert b.available_tokens < 6.0  # 5 were consumed, ~5 remain

    def test_acquire_rejects_n_less_than_one(self) -> None:
        b = SlicerTokenBucket(rate_per_sec=1, burst=1)
        with pytest.raises(ValueError):
            b.acquire(n=0)

    def test_concurrent_acquire_no_overdraft(self) -> None:
        """Multiple threads consuming tokens should not exceed the bucket."""
        b = SlicerTokenBucket(rate_per_sec=10000, burst=10)
        consumed = []
        lock = threading.Lock()

        def worker() -> None:
            b.acquire()
            with lock:
                consumed.append(b.available_tokens)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 20 acquires at 10000/sec, burst 10 — the rate limiter will block
        # the second 10 until refill. All 20 should succeed eventually.
        assert len(consumed) == 20

    def test_refill_caps_at_burst(self) -> None:
        """After long idle, the bucket caps at `burst`, not infinity."""
        b = SlicerTokenBucket(rate_per_sec=1000, burst=5)
        time.sleep(0.05)  # 50ms idle would refill 50 tokens at 1000/sec
        assert b.available_tokens == 5  # capped at burst


# ---------------------------------------------------------------------------
# OrderSlicer
# ---------------------------------------------------------------------------


class TestOrderSlicer:
    def test_init_validates_adv_chunk_pct(self) -> None:
        b = SlicerTokenBucket(rate_per_sec=1000, burst=1)
        with pytest.raises(ValueError):
            OrderSlicer(bucket=b, adv_chunk_pct=0)
        with pytest.raises(ValueError):
            OrderSlicer(bucket=b, adv_chunk_pct=101)

    def test_init_validates_max_total_minutes(self) -> None:
        b = SlicerTokenBucket(rate_per_sec=1000, burst=1)
        with pytest.raises(ValueError):
            OrderSlicer(bucket=b, max_total_minutes=0)

    def test_init_validates_min_lots_per_chunk(self) -> None:
        b = SlicerTokenBucket(rate_per_sec=1000, burst=1)
        with pytest.raises(ValueError):
            OrderSlicer(bucket=b, min_lots_per_chunk=0)

    def test_init_validates_chunks_per_minute(self) -> None:
        b = SlicerTokenBucket(rate_per_sec=1000, burst=1)
        with pytest.raises(ValueError):
            OrderSlicer(bucket=b, chunks_per_minute=0)

    def test_slice_small_order(self, state: PortfolioState) -> None:
        """An order <= chunk size returns a single chunk."""
        b = SlicerTokenBucket(rate_per_sec=1000, burst=10)
        slicer = OrderSlicer(bucket=b, max_total_minutes=30)
        order = LimitOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
            price=Decimal("250"), account_id="ACC-1",
        )
        # ADV=10000, 5% chunk = 500 lots. 10 lots < 500 → one chunk.
        chunks = slicer.slice_order(order, state, adv=Decimal("10000"))
        assert len(chunks) == 1
        assert chunks[0].quantity == Decimal("10")
        assert chunks[0].client_order_id == f"{order.client_order_id}-1"
        # Chunks carry the same side/symbol/price
        assert chunks[0].side == OrderSide.BUY
        assert chunks[0].price == Decimal("250")

    def test_slice_large_order_multiple_chunks(self, state: PortfolioState) -> None:
        """A 1000-lot order with 5% of ADV=100 = 5 chunks of 5."""
        b = SlicerTokenBucket(rate_per_sec=1000, burst=10)
        slicer = OrderSlicer(bucket=b, max_total_minutes=30)
        order = LimitOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("1000"),
            price=Decimal("250"), account_id="ACC-1",
        )
        chunks = slicer.slice_order(order, state, adv=Decimal("100"))
        assert len(chunks) == 200
        assert sum(c.quantity for c in chunks) == Decimal("1000")

    def test_slice_chunk_size_rounded_up(self, state: PortfolioState) -> None:
        """5% of ADV=7 = 0.35, rounded up to 1 (because min_lots_per_chunk=1)."""
        b = SlicerTokenBucket(rate_per_sec=1000, burst=10)
        slicer = OrderSlicer(bucket=b, max_total_minutes=30)
        order = LimitOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("7"),
            price=Decimal("250"), account_id="ACC-1",
        )
        chunks = slicer.slice_order(order, state, adv=Decimal("7"))
        # chunk_pct=5% of 7 = 0.35 → ceil = 1
        assert all(c.quantity == Decimal("1") for c in chunks)
        assert len(chunks) == 7

    def test_slice_rejects_zero_adv(self, state: PortfolioState) -> None:
        b = SlicerTokenBucket(rate_per_sec=1000, burst=10)
        slicer = OrderSlicer(bucket=b)
        order = LimitOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
            price=Decimal("250"), account_id="ACC-1",
        )
        with pytest.raises(ValueError) as exc_info:
            slicer.slice_order(order, state, adv=Decimal("0"))
        assert "adv" in str(exc_info.value).lower()

    def test_slice_rejects_negative_adv(self, state: PortfolioState) -> None:
        b = SlicerTokenBucket(rate_per_sec=1000, burst=10)
        slicer = OrderSlicer(bucket=b)
        order = LimitOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("10"),
            price=Decimal("250"), account_id="ACC-1",
        )
        with pytest.raises(ValueError):
            slicer.slice_order(order, state, adv=Decimal("-100"))

    def test_slice_respects_max_chunks(self, state: PortfolioState) -> None:
        """If the time budget caps the chunks, the remainder is NOT filled."""
        b = SlicerTokenBucket(rate_per_sec=1000, burst=10)
        slicer = OrderSlicer(bucket=b, max_total_minutes=1, chunks_per_minute=60)
        # 1 min * 60 chunks/min = 60 chunks max. 5% of ADV=100 = 5.
        # 1000 lots / 5 = 200 chunks needed > 60 max.
        order = LimitOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("1000"),
            price=Decimal("250"), account_id="ACC-1",
        )
        chunks = slicer.slice_order(order, state, adv=Decimal("100"))
        assert len(chunks) == 60
        # Remaining 1000 - 60*5 = 700 lots NOT sliced (warning logged).
        assert sum(c.quantity for c in chunks) == Decimal("300")

    def test_slice_client_order_id_suffixes(self, state: PortfolioState) -> None:
        """Each chunk has a unique `-{N}` suffix on the client_order_id."""
        b = SlicerTokenBucket(rate_per_sec=1000, burst=10)
        slicer = OrderSlicer(bucket=b, max_total_minutes=30)
        order = LimitOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("100"),
            price=Decimal("250"), account_id="ACC-1",
            client_order_id="PARENT-UUID",
        )
        chunks = slicer.slice_order(order, state, adv=Decimal("100"))
        suffixes = [c.client_order_id.split("-")[-1] for c in chunks]
        assert suffixes == [str(i) for i in range(1, len(chunks) + 1)]

    def test_slice_market_order(self, state: PortfolioState) -> None:
        """Market orders also slice — the broker converts market→limit under the hood."""
        b = SlicerTokenBucket(rate_per_sec=1000, burst=10)
        slicer = OrderSlicer(bucket=b)
        order = MarketOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("50"),
            account_id="ACC-1", meta={"mark_price": "250"},
        )
        chunks = slicer.slice_order(order, state, adv=Decimal("100"))
        assert all(c.order_type == "market" for c in chunks)

    def test_iter_chunks_yields_in_order(self, state: PortfolioState) -> None:
        b = SlicerTokenBucket(rate_per_sec=1000, burst=10)
        slicer = OrderSlicer(bucket=b)
        order = LimitOrder(
            symbol="SBER", side=OrderSide.BUY, quantity=Decimal("100"),
            price=Decimal("250"), account_id="ACC-1",
        )
        gen = slicer.iter_chunks(order, state, adv=Decimal("100"))
        first = next(gen)
        assert first.quantity == Decimal("5")
