"""RF-Trading-Agent Broker Connector (Phase 1.3).

Public surface:

  Models (from `orders.py`):
    MarketOrder, LimitOrder, Order, OrderResult, OrderSide, OrderType,
    OrderState, Position, PortfolioSnapshot

  Abstract interface (from `account.py`):
    BrokerAccount, BrokerError, BrokerAuthError, BrokerRateLimitError,
    BrokerInsufficientFundsError

  Sandbox detection (from `sandbox.py`):
    detect_sandbox_mode, SandboxAccountRegistry, ENV_SANDBOX_TOKEN,
    ENV_REAL_TOKEN, SandboxModeError

  Concrete implementation (from `tinkoff_account.py`):
    TinkoffAccount

  Slicing + rate limiting (from `slicer.py`):
    OrderSlicer, SlicerTokenBucket
"""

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
    OrderType,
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
from src.broker.slicer import OrderSlicer, SlicerTokenBucket
from src.broker.tinkoff_account import TinkoffAccount

__all__ = [
    # Orders
    "MarketOrder",
    "LimitOrder",
    "Order",
    "OrderResult",
    "OrderSide",
    "OrderState",
    "OrderType",
    "Position",
    "PortfolioSnapshot",
    # Account ABC
    "BrokerAccount",
    "BrokerError",
    "BrokerAuthError",
    "BrokerRateLimitError",
    "BrokerInsufficientFundsError",
    # Sandbox
    "ENV_REAL_TOKEN",
    "ENV_SANDBOX_TOKEN",
    "SandboxAccountRegistry",
    "SandboxModeError",
    "detect_sandbox_mode",
    # Slicer
    "OrderSlicer",
    "SlicerTokenBucket",
    # Concrete
    "TinkoffAccount",
]
