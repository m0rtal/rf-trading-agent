"""
RF-Trading-Agent Broker Connector — Sandbox auto-detect (Phase 1.3)

PURPOSE
-------
Single source of truth for "is this token a sandbox token or a real one".
The Tinkoff team has not standardised a token prefix on their dashboard,
so we use a convention adopted by the project: real tokens are taken from
the `TINKOFF_TOKEN` (or `TINKOFF_REAL_TOKEN`) env var, sandbox tokens from
`TINKOFF_SANDBOX_TOKEN`. If only `TINKOFF_SANDBOX_TOKEN` is set, we
auto-detect the sandbox mode and warn loudly.

Also provides the `SandboxAccountRegistry` — a tiny in-memory cache of
sandbox account IDs, because the Tinkoff sandbox API requires you to
OPEN a sandbox account before you can place orders against it, and the
account ID is generated server-side. The registry's `open_if_needed()`
method is idempotent: opening twice returns the same ID.

DESIGN DECISIONS
----------------
1. Auto-detect by ENV VAR NAME, not by token prefix. The Tinkoff dashboard
   does not annotate tokens as sandbox/real — they are opaque strings. The
   convention `TINKOFF_SANDBOX_TOKEN` is the only reliable signal. If a
   user wants to swap sandbox <-> real, they change the env var, not the
   code. Single env switch, no code change — see task acceptance criteria.

2. The conventional prefix `t.sandbox_` or `t.sandbox-` is supported as a
   SECONDARY signal: if the token starts with `t.sandbox` AND neither
   env var is set, treat it as sandbox. If both env vars are set, the
   NAMED env var wins (env var name is the override).

3. The registry is per-process and not thread-safe. The Tinkoff sandbox
   account is opened once at startup, then reused for the rest of the
   session. Concurrent opens would create multiple sandbox accounts and
   inflate the count on the Tinkoff dashboard — annoying, not fatal.
   For Phase 1.3 we don't run multi-threaded; if Phase 2 needs it we'll
   add a lock.

4. The registry is exposed as a class with class-level state. This is
   unusual but pragmatic: the connector is a singleton in our process
   (one broker account per Phase 1.3 deployment), and a registry that's
   carried around as an instance field is harder to mock. Class-level
   state is easier to reset in tests via `SandboxAccountRegistry.reset()`.
"""

from __future__ import annotations

import logging
import os
import warnings
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # Imported lazily to keep this module import-time cheap for tests.
    pass

logger = logging.getLogger(__name__)


# Conventional env var names. Exposed as constants so tests can monkey-patch
# `os.environ` without typos.
ENV_REAL_TOKEN = "TINKOFF_TOKEN"
ENV_SANDBOX_TOKEN = "TINKOFF_SANDBOX_TOKEN"

# The Tinkoff dashboard allows users to (optionally) prefix their sandbox
# tokens with `t.sandbox_` or `t.sandbox-`. We honour it as a secondary
# signal — see module-level docstring.
SANDBOX_TOKEN_PREFIXES = ("t.sandbox_", "t.sandbox-", "sandbox_", "sandbox-")


class SandboxModeError(Exception):
    """Raised when the broker config is inconsistent — e.g. both sandbox
    and real tokens are set, or neither is set."""


def detect_sandbox_mode(env: dict[str, str] | None = None) -> tuple[bool, str]:
    """Return `(is_sandbox, token)` based on the current environment.

    Decision priority (highest first):
        1. `TINKOFF_SANDBOX_TOKEN` set, `TINKOFF_TOKEN` unset => sandbox
        2. `TINKOFF_TOKEN` set, `TINKOFF_SANDBOX_TOKEN` unset => real
        3. Both set => raise `SandboxModeError` (refuse to guess)
        4. Neither set => raise `SandboxModeError`
        5. Token starts with `t.sandbox_` (or similar) AND neither
           env var is named explicitly => treat as sandbox, but EMIT A
           WARNING. This is the fallback path for users who copy their
           sandbox token directly into env without setting the named var.

    Args:
        env: Override `os.environ` for tests. Defaults to `os.environ`.

    Returns:
        (is_sandbox, token) tuple.

    Raises:
        SandboxModeError: env config is ambiguous or missing.
    """
    if env is None:
        env = dict(os.environ)

    sandbox_token = env.get(ENV_SANDBOX_TOKEN, "").strip()
    real_token = env.get(ENV_REAL_TOKEN, "").strip()

    if sandbox_token and real_token:
        raise SandboxModeError(
            f"Both {ENV_SANDBOX_TOKEN!r} and {ENV_REAL_TOKEN!r} are set. "
            "Refusing to guess — unset one. The project convention is to "
            "set ONE of them, never both."
        )

    if sandbox_token:
        return True, sandbox_token

    if real_token:
        return False, real_token

    # Neither set. Check if `TINKOFF_TOKEN` (or any other name) starts with
    # the conventional sandbox prefix — last-resort fallback.
    for key, value in env.items():
        v = value.strip()
        if not v:
            continue
        if v.startswith(SANDBOX_TOKEN_PREFIXES):
            warnings.warn(
                f"Auto-detected sandbox token via prefix in env[{key!r}]. "
                "This is a fallback — set TINKOFF_SANDBOX_TOKEN explicitly "
                "to silence this warning.",
                stacklevel=2,
            )
            logger.warning(
                "sandbox auto-detect: token in env[%s] matches prefix; "
                "treating as sandbox", key,
            )
            return True, v

    raise SandboxModeError(
        f"Neither {ENV_SANDBOX_TOKEN!r} nor {ENV_REAL_TOKEN!r} is set. "
        "Set one of them to a Tinkoff token. See README 'Configuration'."
    )


class SandboxAccountRegistry:
    """Per-process cache of (broker_token → sandbox_account_id).

    The Tinkoff sandbox API requires `OpenSandboxAccount` to be called before
    any sandbox order. The returned `account_id` is then used as the routing
    key for all subsequent sandbox calls. Without this cache, every restart
    would leak a new sandbox account on the Tinkoff dashboard.

    Usage:
        registry = SandboxAccountRegistry()
        account_id = registry.open_if_needed(
            client=client,  # Tinkoff Client
            broker_token=token,
        )
        # ... later, in another module ...
        same_id = registry.get(token)
        assert same_id == account_id  # idempotent

    The class-level state is intentional: one broker per process. Tests
    should call `reset()` in their setUp / tearDown.
    """

    # Class-level cache. Key = broker_token, Value = sandbox_account_id.
    # Empty string means "tried to open but failed"; we don't retry within
    # the same process to avoid hammering the broker.
    _cache: dict[str, str] = {}

    @classmethod
    def open_if_needed(
        cls,
        client: object,
        broker_token: str,
    ) -> str:
        """Open a sandbox account if we haven't already cached one for this
        token. Returns the account_id.

        `client` is the Tinkoff `Client` object (kept as `object` here to
        keep this module import-time cheap — the broker module imports it
        when actually placing orders).

        The `client.sandbox.open_sandbox_account()` call is the documented
        Tinkoff entry point. If the broker has already opened an account
        for this token (e.g. user manually opened one in the dashboard),
        we list existing accounts and reuse the most recent.
        """
        cached = cls._cache.get(broker_token)
        if cached:
            return cached

        # We have to talk to the broker. Lazy import to keep this module
        # light when only env-detect is used.
        sandbox_service = getattr(client, "sandbox", None)
        if sandbox_service is None:
            raise SandboxModeError(
                "client.sandbox is not available — are you using a real "
                "Client? Sandbox opens require the sandbox service."
            )

        # Prefer listing existing accounts first — this is idempotent and
        # avoids creating a new sandbox account on the dashboard if the
        # user already opened one.
        existing_resp = sandbox_service.get_sandbox_accounts()
        existing = list(getattr(existing_resp, "accounts", []) or [])
        if existing:
            # Tinkoff returns sandbox accounts in unspecified order; pick
            # the most recent by opened_at if present, else the first.
            def _opened_at(acc: object) -> str:
                return getattr(acc, "opened_date", "") or ""

            existing.sort(key=_opened_at, reverse=True)
            account_id = existing[0].account_id
            cls._cache[broker_token] = account_id
            logger.info(
                "sandbox: reusing existing account_id=%s for token (length=%d)",
                account_id, len(broker_token),
            )
            return account_id

        # No existing account — open one.
        resp = sandbox_service.open_sandbox_account()
        account_id = getattr(resp, "account_id", "")
        if not account_id:
            raise SandboxModeError(
                "open_sandbox_account returned an empty account_id; "
                "broker response was %r" % (resp,)
            )
        cls._cache[broker_token] = account_id
        logger.info(
            "sandbox: opened fresh account_id=%s for token (length=%d)",
            account_id, len(broker_token),
        )
        return account_id

    @classmethod
    def get(cls, broker_token: str) -> str | None:
        """Return the cached account_id, or None if not opened yet."""
        return cls._cache.get(broker_token)

    @classmethod
    def reset(cls) -> None:
        """Clear the cache. Tests call this in setUp/tearDown."""
        cls._cache.clear()


__all__ = [
    "ENV_REAL_TOKEN",
    "ENV_SANDBOX_TOKEN",
    "SANDBOX_TOKEN_PREFIXES",
    "SandboxModeError",
    "detect_sandbox_mode",
    "SandboxAccountRegistry",
]
