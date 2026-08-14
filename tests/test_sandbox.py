"""
Tests for the sandbox auto-detect and SandboxAccountRegistry.

Coverage: env var resolution, fallback paths, ambiguity rejection,
registry idempotency, lookups, reset.
"""

from __future__ import annotations

import warnings

import pytest

from src.broker.sandbox import (
    ENV_REAL_TOKEN,
    ENV_SANDBOX_TOKEN,
    SANDBOX_TOKEN_PREFIXES,
    SandboxAccountRegistry,
    SandboxModeError,
    detect_sandbox_mode,
)


class TestDetectSandboxMode:
    """All `detect_sandbox_mode` paths."""

    def test_no_env_raises(self) -> None:
        with pytest.raises(SandboxModeError):
            detect_sandbox_mode({})

    def test_empty_env_raises(self) -> None:
        with pytest.raises(SandboxModeError):
            detect_sandbox_mode({ENV_REAL_TOKEN: "", ENV_SANDBOX_TOKEN: ""})

    def test_both_set_raises(self) -> None:
        with pytest.raises(SandboxModeError) as exc_info:
            detect_sandbox_mode({
                ENV_REAL_TOKEN: "real-token",
                ENV_SANDBOX_TOKEN: "sandbox-token",
            })
        assert "Both" in str(exc_info.value)

    def test_only_sandbox_returns_sandbox(self) -> None:
        is_sandbox, token = detect_sandbox_mode({ENV_SANDBOX_TOKEN: "sb-tok-123"})
        assert is_sandbox is True
        assert token == "sb-tok-123"

    def test_only_real_returns_real(self) -> None:
        is_sandbox, token = detect_sandbox_mode({ENV_REAL_TOKEN: "real-tok-456"})
        assert is_sandbox is False
        assert token == "real-tok-456"

    def test_whitespace_stripped(self) -> None:
        """Trailing/leading whitespace in env vars is trimmed."""
        is_sandbox, token = detect_sandbox_mode({ENV_SANDBOX_TOKEN: "  sb-tok  "})
        assert token == "sb-tok"

    def test_prefix_fallback_in_named_var_does_not_trigger(self) -> None:
        """If a sandbox-prefixed token is in TINKOFF_TOKEN, the named-var
        logic wins (treats as real). The prefix fallback is only for
        arbitrary env var names."""
        is_sandbox, token = detect_sandbox_mode({ENV_REAL_TOKEN: "t.sandbox_xyz"})
        assert is_sandbox is False  # explicit TINKOFF_TOKEN wins

    def test_prefix_fallback_in_arbitrary_var_works(self) -> None:
        """A sandbox-prefixed token in ANY other env var triggers the fallback."""
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            is_sandbox, token = detect_sandbox_mode({"MY_TOKEN": "t.sandbox_xyz789"})
        assert is_sandbox is True
        assert token == "t.sandbox_xyz789"

    def test_all_prefixes_recognised(self) -> None:
        for prefix in SANDBOX_TOKEN_PREFIXES:
            with warnings.catch_warnings(record=True):
                warnings.simplefilter("always")
                is_sandbox, token = detect_sandbox_mode({"X": f"{prefix}value"})
            assert is_sandbox is True, f"prefix {prefix!r} not recognised"

    def test_prefix_fallback_emits_warning(self) -> None:
        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter("always")
            detect_sandbox_mode({"X": "t.sandbox_xyz"})
        assert any("sandbox token" in str(w.message).lower() for w in captured)


class TestSandboxAccountRegistry:
    """In-memory cache of (broker_token → sandbox_account_id)."""

    def setup_method(self) -> None:
        """Reset the registry before each test."""
        SandboxAccountRegistry.reset()

    def teardown_method(self) -> None:
        SandboxAccountRegistry.reset()

    def test_open_if_needed_returns_account_id(self) -> None:
        client = _FakeClientForRegistry()
        account_id = SandboxAccountRegistry.open_if_needed(
            client=client, broker_token="tok-1",
        )
        assert account_id == "SBX-LISTED-1"

    def test_open_if_needed_is_idempotent(self) -> None:
        client = _FakeClientForRegistry()
        id1 = SandboxAccountRegistry.open_if_needed(client=client, broker_token="tok-1")
        id2 = SandboxAccountRegistry.open_if_needed(client=client, broker_token="tok-1")
        assert id1 == id2
        # The fake client was called once (just get_sandbox_accounts).
        # The registry returned the existing account — no open_sandbox_account call.
        assert client.sandbox_calls == ["get_sandbox_accounts"]

    def test_open_if_needed_distinguishes_tokens(self) -> None:
        """Different tokens get different cached entries.

        Use two distinct fake clients — each one tied to a different token —
        and verify the cache holds separate entries.
        """
        client1 = _FakeClientForRegistry(
            mode=_FakeClientForRegistry._Mode.NO_EXISTING,
            open_id="OPEN-1",
        )
        client2 = _FakeClientForRegistry(
            mode=_FakeClientForRegistry._Mode.NO_EXISTING,
            open_id="OPEN-2",
        )
        id1 = SandboxAccountRegistry.open_if_needed(client=client1, broker_token="tok-1")
        id2 = SandboxAccountRegistry.open_if_needed(client=client2, broker_token="tok-2")
        assert id1 == "OPEN-1"
        assert id2 == "OPEN-2"
        assert id1 != id2
        # get() returns the right one for each token.
        assert SandboxAccountRegistry.get("tok-1") == "OPEN-1"
        assert SandboxAccountRegistry.get("tok-2") == "OPEN-2"

    def test_get_returns_none_before_open(self) -> None:
        assert SandboxAccountRegistry.get("never-opened") is None

    def test_get_returns_cached_after_open(self) -> None:
        client = _FakeClientForRegistry()
        SandboxAccountRegistry.open_if_needed(client=client, broker_token="tok-1")
        assert SandboxAccountRegistry.get("tok-1") == "SBX-LISTED-1"

    def test_reset_clears_cache(self) -> None:
        client = _FakeClientForRegistry()
        SandboxAccountRegistry.open_if_needed(client=client, broker_token="tok-1")
        SandboxAccountRegistry.reset()
        assert SandboxAccountRegistry.get("tok-1") is None

    def test_open_if_needed_raises_when_sandbox_service_missing(self) -> None:
        class _NoSandboxClient:
            pass
        with pytest.raises(SandboxModeError) as exc_info:
            SandboxAccountRegistry.open_if_needed(
                client=_NoSandboxClient(), broker_token="tok-1",
            )
        assert "sandbox is not available" in str(exc_info.value).lower()

    def test_open_if_needed_raises_on_empty_account_id(self) -> None:
        """When no existing accounts and open_sandbox_account returns empty → raise."""
        client = _FakeClientForRegistry(
            mode=_FakeClientForRegistry._Mode.NO_OPEN,
        )
        with pytest.raises(SandboxModeError) as exc_info:
            SandboxAccountRegistry.open_if_needed(client=client, broker_token="tok-1")
        assert "empty account_id" in str(exc_info.value).lower()

    def test_open_if_needed_creates_when_no_existing(self) -> None:
        """No existing accounts → call open_sandbox_account, get the new ID."""
        client = _FakeClientForRegistry(
            mode=_FakeClientForRegistry._Mode.NO_EXISTING,
            open_id="SBX-NEW",
        )
        account_id = SandboxAccountRegistry.open_if_needed(
            client=client, broker_token="tok-1",
        )
        assert account_id == "SBX-NEW"
        assert "open_sandbox_account" in client.sandbox_calls


class _FakeClientForRegistry:
    """Minimal client for SandboxAccountRegistry tests.

    The registry has two paths:
        1. List existing accounts via `get_sandbox_accounts()`.
        2. Open a new one via `open_sandbox_account()`.

    Use `_Mode` to control which path is exercised:
        EXISTING:    _fake_get_accounts returns [account]; open is NEVER called.
        NO_EXISTING: _fake_get_accounts returns []; open returns `_open_id`.
        NO_OPEN:     _fake_get_accounts returns []; open returns "" (forces error).
    """

    class _Mode:
        EXISTING = "existing"
        NO_EXISTING = "no_existing"
        NO_OPEN = "no_open"

    DEFAULT_MODE = _Mode.EXISTING
    DEFAULT_ACCOUNT_ID = "SBX-LISTED-1"
    DEFAULT_OPEN_ID = "SBX-OPENED-1"

    def __init__(
        self,
        mode: str | None = None,
        account_id: str | None = None,
        open_id: str | None = None,
    ) -> None:
        self._mode = mode or self.DEFAULT_MODE
        self._account_id = account_id or self.DEFAULT_ACCOUNT_ID
        self._open_id = open_id if open_id is not None else self.DEFAULT_OPEN_ID
        self.sandbox_calls: list[str] = []

    @property
    def sandbox(self) -> "_FakeSandbox":
        return _FakeSandbox(self)

    def _fake_get_accounts(self) -> list:
        if self._mode == self._Mode.EXISTING:
            return [_StubAccount(
                account_id=self._account_id, opened_date="2026-01-01",
            )]
        return []

    def _fake_open(self) -> str:
        if self._mode == self._Mode.NO_OPEN:
            return ""
        return self._open_id


class _FakeSandbox:
    def __init__(self, client: "_FakeClientForRegistry") -> None:
        self._client = client

    def get_sandbox_accounts(self) -> "_StubAccountList":
        self._client.sandbox_calls.append("get_sandbox_accounts")
        return _StubAccountList(self._client._fake_get_accounts())

    def open_sandbox_account(self) -> "_StubAccount":
        self._client.sandbox_calls.append("open_sandbox_account")
        return _StubAccount(account_id=self._client._fake_open())


class _StubAccountList:
    def __init__(self, accounts: list) -> None:
        self.accounts = accounts


class _StubAccount:
    def __init__(self, account_id: str, opened_date: str = "2026-01-01") -> None:
        self.account_id = account_id
        self.opened_date = "2026-01-01"
