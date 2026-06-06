# HKUDS/Vibe-Trading Repository Internals — Deep Research Notes

**Repository:** [HKUDS/Vibe-Trading](https://github.com/HKUDS/Vibe-Trading)  
**License:** MIT | Stars: 10.9k+ | Forks: 2.1k+ | Version: v0.1.9 (2026-06-01)  
**Research Date:** 2026-06-06  
**Profile:** kb_expert | Task: t_bc48328f

---

## Table of Contents
1. [Repository Overview](#1-repository-overview)
2. [Data Layer](#2-data-layer)
3. [Backtest Engine](#3-backtest-engine)
4. [Strategy Factory](#4-strategy-factory)
5. [Broker Connectors](#5-broker-connectors)
6. [MCP Server](#6-mcp-server)
7. [Alpha Zoo](#7-alpha-zoo)
8. [Swarm](#8-swarm)
9. [Security & Risk](#9-security--risk)
10. [Contradictions / Gaps](#10-contradictions--gaps)
11. [Sources](#11-sources)

---

## 1. Repository Overview

Vibe-Trading is an open-source multi-agent AI workspace for quantitative finance, developed by the Hong Kong University Data Science Laboratory (HKUDS). It turns natural-language finance questions into runnable analysis — connecting prompts to market-data loaders, strategy generation, backtest engines, reports, exports, and persistent research memory.

**Package:** `pip install vibe-trading-ai`  
**Commands:** `vibe-trading` (CLI/TUI), `vibe-trading serve` (FastAPI), `vibe-trading-mcp` (MCP server)  
**Languages:** Python 89.3%, TypeScript 7.8%

**Four Install Paths:**
- A. Docker (zero local setup, 2 min)
- B. Local install (development, full CLI, 5 min)
- C. MCP plugin (plug into existing agent, 3 min)
- D. ClawHub (one command, no cloning, 1 min)

---

## 2. Data Layer

### 2.1 Data Sources (7 sources)
| Source | Market | Auth | File |
|--------|--------|------|------|
| **yfinance** | HK/US equities | Free, no key | `agent/backtest/loaders/yfinance_loader.py` |
| **OKX** | Crypto | Free, no key | `agent/backtest/loaders/okx.py` |
| **CCXT** | 100+ crypto exchanges | Free, no key | `agent/backtest/loaders/ccxt_loader.py` |
| **AKShare** | A-shares, US, HK, futures, forex | Free, no key | `agent/backtest/loaders/akshare_loader.py` |
| **Tushare** | China A-shares | Requires `TUSHARE_TOKEN` | `agent/backtest/loaders/tushare.py` |
| **Mootdx** | A-shares via 通达信 TCP | Free, no token, no IP throttle | `agent/backtest/loaders/mootdx_loader.py` |
| **Futu** | HK & A-share equities | Broker login (optional) | `agent/backtest/loaders/futu.py` |

### 2.2 Auto-Fallback Chains
- The registry auto-detects the best source by symbol format.
- A-share fallback chain: `[tushare, mootdx, akshare]` — tushare wins if token present; mootdx wins on TCP egress; akshare is broadest fallback.
- Symbol format auto-detection: `000001.SZ` → a_share; `AAPL.US` → us_equity; `BTC-USDT` → crypto; `EUR/USD` → forex.

### 2.3 Caching
- **Opt-in local cache:** `VIBE_TRADING_DATA_CACHE` env var enables caching of settled historical bars under `~/.vibe-trading/cache` (user home, never the repo).
- **Staleness guard:** Never caches a range ending today.
- **Purpose:** Skip network/rate limits for repeated and long-horizon / cross-market backtests.

### 2.4 Mootdx Skill
- Speaks native **通达信 (TDX) binary protocol over TCP**.
- Bypasses HTTP scrapers (e.g., akshare → East Money) that fail under load.
- **No auth, no IP rate-limit, no captcha.**
- Key methods: `get_k_data()` (daily OHLCV with date range), `bars()` (intraday, latest N rows), `quotes()` (real-time L1 snapshot).
- Symbol format: pure 6-digit (`000001`) or suffixed (`000001.SZ`). Auto-detects exchange from prefix: `60x/68x` → SH, `00x/30x/002/003` → SZ, `4x/8x` → BJ.
- Limitations: 北交所 (BJ) raises `KeyError` in `get_k_data`; pagination up to 25 pages (~10y daily / ~3mo 1m); returns data in 前复权 by default.

### 2.5 Data Loader Registry
- **File:** `agent/backtest/loaders/registry.py`
- **File:** `agent/backtest/loaders/base.py` (abstract base)
- The registry maps source names to loader classes. `get_loader(source)` resolves the appropriate loader.

---

## 3. Backtest Engine

### 3.1 Engine Architecture
**File:** `agent/backtest/engines/base.py` (719 lines, 25.9 KB) — Abstract base engine for bar-by-bar backtesting.

The shared `run_backtest()` pipeline handles:
1. Data loading
2. Signal generation
3. Target-weight pre-computation (with optional optimizer)
4. Bar-by-bar execution with market-rule enforcement
5. Metrics computation
6. Validation (optional)
7. Artifacts generation

### 3.2 The 7 Market-Specific Engines + Composite
| Engine | Market | File |
|--------|--------|------|
| **ChinaAEngine** | A-shares (T+1, price limits, lot size) | `agent/backtest/engines/china_a.py` |
| **ChinaFuturesEngine** | China futures (CFFEX, SHFE, DCE, ZCE, INE, GFEX) | `agent/backtest/engines/china_futures.py` |
| **GlobalFuturesEngine** | Global futures (CME, CBOT, NYMEX, COMEX, ICE, EUREX) | `agent/backtest/engines/global_futures.py` |
| **ForexEngine** | FX pairs | `agent/backtest/engines/forex.py` |
| **CryptoEngine** | Crypto perpetuals/funding | `agent/backtest/engines/crypto.py` |
| **GlobalEquityEngine** | US/HK equities | `agent/backtest/engines/global_equity.py` |
| **OptionsPortfolioEngine** | Options portfolios | `agent/backtest/engines/options_portfolio.py` |
| **CompositeEngine** | Mixed-market portfolios | `agent/backtest/engines/composite.py` |

### 3.3 CompositeEngine
**File:** `agent/backtest/engines/composite.py` (217 lines)
- Manages a **shared capital pool** across multiple market engines.
- Sub-engines are used as stateless "rule books" for market-specific calculations (commission, slippage, lot rounding).
- **All state (capital, positions, trades) lives in CompositeEngine.**
- Market detection via regex patterns: `^\d{6}\.(SZ|SH|BJ)$` → a_share; `^[A-Z]+\.US$` → us_equity; `^[A-Z]+-USDT$` → crypto; `^[A-Z]{3}/[A-Z]{3}$` → forex; etc.
- **T+1 interceptor for A-shares:** Blocks same-day selling centrally because sub-engines have no access to the shared position book.
- Crypto dedup state for funding fees (`_funding_applied`, `_funding_daily_done`).
- Forex dedup state for swap dates (`_last_swap_dates`).

### 3.4 Abstract Interface (BaseEngine)
Subclasses override:
- `can_execute(symbol, direction, bar)` — direction: 1 (long), -1 (short), 0 (close)
- `round_size(raw_size, price)` — lot-size rounding
- `calc_commission(size, price, direction, is_open)` — commission calculation
- `apply_slippage(price, direction)` — slippage model
- `on_bar(symbol, bar, timestamp)` — optional hook for funding fees, liquidation checks

### 3.5 Signal Alignment & Pre-Processing
- **`_align()`** builds aligned date index, close matrix, target-position matrix, return matrix.
- Signal shifted by 1 bar (next-bar-open semantics), then normalized so `sum(abs(weights)) <= 1.0`.
- Cross-market ffill limit: 10 bars if codes span multiple markets (e.g., Chinese New Year halts), else 5.
- NaN pruning drops symbols with entirely missing price data.
- Optional optimizer: dynamically imports from `backtest.optimizers.{name}`.
- Fundamental enrichment via `TushareFundamentalProvider` (config key: `fundamental_fields`).

### 3.6 Metrics
**File:** `agent/backtest/metrics.py` (241 lines)

**Annualization helpers:**
- `_TRADING_DAYS`: tushare/yfinance/akshare = 252; okx/ccxt = 365.
- `_BARS_PER_DAY`: Per-interval bars per day varies by source (e.g., 1m: tushare=240, okx=1440, yfinance=390).

**Trade-level statistics (`win_rate_and_stats`):**
- `win_rate`, `profit_loss_ratio`, `profit_factor`, `max_consecutive_loss`, `avg_holding_bars`
- `by_symbol_stats()` — per-symbol breakdown
- `by_exit_reason_stats()` — per-exit-reason breakdown

**Full portfolio metrics (`calc_metrics`):**
- Total Return, Annualized Return, Volatility, Sharpe, Max Drawdown, Calmar, Sortino
- Benchmark Return, Excess Return, Information Ratio (when benchmark provided)
- Auto-detects `bars_per_year` via calendar-day method for cross-market support.

### 3.7 Validation
**File:** `agent/backtest/validation.py` (399 lines)
Three independent statistical validation tools:

1. **Monte Carlo Permutation Test**
   - Null hypothesis: observed Sharpe / max-drawdown is no better than random ordering of same trades.
   - Minimum 3 trades required. Default 1000 simulations.
   - Returns: `actual_sharpe`, `actual_max_dd`, `p_value_sharpe`, `p_value_max_dd`, percentiles.

2. **Bootstrap Sharpe CI**
   - Resamples daily returns with replacement to estimate stability of risk-adjusted return.
   - Minimum 5 return observations. Default 1000 bootstrap samples, 95% confidence.
   - Returns: `observed_sharpe`, `ci_lower`, `ci_upper`, `median_sharpe`, `prob_positive`.

3. **Walk-Forward Analysis**
   - Splits backtest into sequential non-overlapping windows (default 5).
   - Checks consistency over time.
   - Returns: per-window stats (`return`, `sharpe`, `max_dd`, `trades`, `win_rate`), `profitable_windows`, `consistency_rate`.

---

## 4. Strategy Factory

### 4.1 Natural-Language to Strategy Pipeline
The Strategy Factory converts natural-language prompts into executable trading strategies:

1. **Skill Discovery:** `list_skills()` → discover patterns
2. **Load Skill:** `load_skill("strategy-generate")` → creation guide
3. **Code Generation:** Agent writes `config.json` + `code/signal_engine.py`
4. **Validation:** `backtest/validation.py` validates the run directory before import
5. **Execution:** `backtest()` → returns Sharpe, return, drawdown, artifacts

### 4.2 Signal Engine Contract
- Strategy logic lives in a generated Python file (`code/signal_engine.py`).
- The backtest runner imports and sandboxes it.
- `signal_engine.generate(data_map)` must return `Dict[str, pd.Series]`.
- Invalid types cause `sys.exit(1)` with JSON error.

### 4.3 AST Validation & Sandbox Execution
- **AST Purity Gate:** Generated strategy code is validated via AST analysis to ensure it only uses allowed operations.
- **300-row Lookahead Sentinel Test:** Detects future-peeking (lookahead bias) by running the strategy on a truncated dataset.
- **`pytest-socket` Network Kill-Switch:** Prevents generated strategies from making network calls during backtest execution.
- **Safety guards for Alpha Zoo:** Same AST purity gate + lookahead sentinel + network kill-switch applied to all 452 pre-built alphas.

### 4.4 Strategy Export
- Generated strategies can be exported to:
  - **TradingView Pine Script v6**
  - **通达信 (TDX) formula**
  - **MetaTrader 5 (MQL5)**
- CLI: `vibe-trading --pine <run_id>`

### 4.5 Fundamental Enrichment
- Config key: `fundamental_fields` (dict mapping table names → field lists).
- Uses `TushareFundamentalProvider` to enrich price frames before signal generation.
- Fails hard with `RuntimeError` if enrichment requested but Tushare fails.

---

## 5. Broker Connectors

### 5.1 Connector-First Architecture (v0.1.9)
The trading layer uses a **connector-first profile architecture**. Every tool accepts an optional `connection` profile ID. If omitted, falls back to the selected profile stored in `~/.vibe-trading/trading-connections.json`.

**File:** `agent/src/tools/trading_connector_tool.py` (392 lines)

### 5.2 Supported Brokers (10 Total)
| Broker | Transport | Paper | Live | Notes |
|--------|-----------|-------|------|-------|
| **IBKR** | Local TWS/IB Gateway | 7497 (TWS), 4002 (Gateway) | 7496 (TWS read-only), 4001 (Gateway read-only) | Read-only only |
| **Robinhood** | MCP OAuth | Bounded | Bounded | Agentic Trading behind OAuth |
| **Tiger** | Direct SDK | Yes | Yes | Mandate-gated |
| **Longbridge** | Direct SDK | Yes | Read-only only | No runtime paper/live discriminator |
| **Alpaca** | Direct SDK | Yes | Yes | Mandate-gated |
| **OKX** | Direct SDK | Yes | Yes | Mandate-gated |
| **Binance** | Direct SDK | Yes | Yes | Mandate-gated |
| **Futu** | Direct SDK | Yes | Yes | Mandate-gated |
| **Dhan** | Direct SDK | Paper + read-only | Hard-refuse non-paper | India NSE/BSE equities + F&O |
| **Shoonya** | Direct SDK | Paper + read-only | Hard-refuse non-paper | India NSE/BSE equities + F&O |

### 5.3 Safety Model (Fail-Closed)
Five connectors (Tiger, Alpaca, OKX, Binance, Futu) support bounded, mandate-gated live order placement behind:
1. **User-committed mandate** — symbol universe / order size / exposure / leverage / daily cap
2. **Filesystem kill switch** — instant halt, independent of LLM cooperation
3. **Fail-closed pre-trade gate** — 9 checks in fixed sequence (see §9)
4. **Full audit ledger** — immutable, append-only compliance record
5. **Daily order counter** — UTC calendar day, atomic write

**Commands:** `vibe-trading connector list/use/check/account/positions/orders/quote/history`

### 5.4 Trading Tools Catalog
**Read-only tools** (`is_readonly=True`, `repeatable=True`):
- `trading_check` — verify profile configured/reachable
- `trading_account` — read account summary
- `trading_positions` — read current positions
- `trading_orders` — read open orders
- `trading_quote` — snapshot quote (requires `symbol`)
- `trading_history` — historical bars (dual API: IBKR `duration`/`bar_size`; SDK connectors `period`/`limit`)

**Mutating tools** (`repeatable=False`):
- `trading_place_order` — place order (paper → sandbox; live → mandate gate)
- `trading_cancel_order` — cancel order

**Profile management:**
- `trading_connections` — list all profiles
- `trading_select_connection` — activate profile

### 5.5 Pre-Trade Mandate Gate (SDK Connectors)
**File:** `agent/src/live/sdk_order_gate.py` (353 lines)

**6-Step Gate Ceremony (Fail-Closed):**
1. `load_mandate` — no valid mandate / unknown schema version → DENY
2. Expiry — past `consent.expires_at` → DENY (routes to re-auth)
3. `halt_flag_set` — kill switch tripped → DENY, no broker call
4. Notional normalization — quantity order priced; DENY when unpriceable
5. Read positions + balance via connector's own READ functions
6. `check_mandate` — ALLOW → `connector.place_order` / DENY (structural) / PAUSE_FOR_REAUTH (quantitative)

**Decision outcomes:**
- **ALLOW:** Calls `place_order`, catches all exceptions. Success → `increment_daily_count`, audit `kind="order_placed"`.
- **BLOCKED:** Refusal envelope with `decision="deny"`, audit `kind="order_rejected"`.
- **BREACH:** Quantitative → PAUSE; structural (universe/instrument) → DENY.

---

## 6. MCP Server

### 6.1 Server File & Bootstrap
**File:** `agent/mcp_server.py` (1525 lines, 53.1 KB)
- Uses `FastMCP` from `fastmcp` library: `mcp = FastMCP("Vibe-Trading")`
- Lazy-loaded singletons: `_skills_loader`, `_registry`, `_goal_store`

### 6.2 Transport Modes
- **stdio** (default): `python mcp_server.py`
- **SSE** (for web clients): `python mcp_server.py --transport sse`

### 6.3 Client Compatibility
- OpenClaw, Claude Desktop, Cursor, and any MCP-compatible client.
- **Zero API key required** for HK/US/crypto research markets (yfinance, OKX, AKShare are free).
- Trading connector tools are profile-scoped and require the selected connector's own local app or OAuth setup.

### 6.4 Security Gates
- **Shell tools disabled by default** for network MCP. Enabled only if `VIBE_TRADING_ENABLE_SHELL_TOOLS` env var is set to `1`/`true`/`yes`/`on`.
- **Live trading blocked at goal layer:** `if risk_tier is RiskTier.LIVE_TRADING_OR_EXECUTION: raise ValueError(...)`

### 6.5 MCP Tools Inventory (36 tools total as of v0.1.9)

**Skill & Goal Management (Auditable Research Protocol):**
- `list_skills()` — JSON array of all loaded finance skills
- `load_skill(name)` — full documentation for a named skill
- `start_research_goal(...)` — creates auditable goal with MVP finance protocol checklist
- `get_research_goal(session_id)` — current goal snapshot
- `add_goal_evidence(...)` — appends traceable evidence with sha256 artifact hashes
- `update_research_goal_status(...)` — moves goal through lifecycle

**Quantitative Research Tools:**
- `backtest(run_dir)` — expects `run_dir/config.json` + `run_dir/code/signal_engine.py`
- `factor_analysis(codes, factor_name, start_date, end_date, ...)` — Spearman rank IC, IR, quintile spreads
- `analyze_options(spot, strike, expiry_days, ...)` — Black-Scholes + Greeks (Delta, Gamma, Theta, Vega)
- `pattern_recognition(...)` — chart pattern detection
- `get_market_data(...)` — OHLCV from supported sources

**Shadow Account Tools:**
- `analyze_trade_journal` — profile behavior from broker CSV export
- `extract_shadow_strategy` — distill 3-5 if-then rules
- `run_shadow_backtest` — backtest rules across markets
- `render_shadow_report` — HTML/PDF report

**Alpha Zoo Tools:**
- `alpha_bench` / `alpha_list` / `alpha_show`

**Swarm Tools:**
- `list_swarm_presets()` — browse 29 presets
- `run_swarm(...)` — execute multi-agent team

**Document & File Tools:**
- `web_search`, `read_url`, `read_document`, `read_file`, `write_file`

**Trading Connector Tools:**
- `trading_place_order`, `trading_cancel_order` (profile-scoped, mandate-gated)

### 6.6 External MCP Tool Integration
- Ordinary external MCP tools appear automatically in every `vibe-trading run` / `vibe-trading chat` call.
- Injected after local tools under stable names: `mcp_<server>_<tool>`.

---

## 7. Alpha Zoo

### 7.1 Overview
**452 pre-built quantitative alphas** across four bundled collections ("zoos"). One-line CLI to benchmark any zoo on any universe.

**File:** `agent/src/factors/zoo/` — contains 4 subdirectories: `qlib158/`, `alpha101/`, `gtja191/`, `academic/`
**File:** `agent/src/factors/bench_runner.py` (227 lines) — IC statistics computation
**File:** `agent/src/factors/registry.py` — factor registration

### 7.2 The Four Zoos
| Zoo | Count | Source | License |
|-----|-------|--------|---------|
| **qlib158** | 154 | Microsoft Qlib `Alpha158` | Apache-2.0 |
| **alpha101** | 101 | Kakushadze (2015), "101 Formulaic Alphas" (arXiv:1601.00991) | Mathematical content |
| **gtja191** | 191 | Guotai Junan (2014), short-horizon A-share factors | Research report formulas |
| **academic** | 6 | Fama-French 5 + Carhart momentum | Public academic literature |

### 7.3 Alpha Metadata
Each alpha includes `__alpha_meta__` dict with:
- LaTeX formula
- Theme tag
- Universe
- Warmup period
- Required columns

### 7.4 Safety Guards
- **AST Purity Gate:** Validates that alpha code only uses allowed operations.
- **300-row Lookahead Sentinel Test:** Detects future-peeking.
- **`pytest-socket` Network Kill-Switch:** Prevents network calls during factor computation.
- **DCO Sign-off Workflow:** For community contributions.

### 7.5 Benchmarking
**CLI:**
```bash
vibe-trading alpha bench --zoo gtja191 --universe csi300 --period 2018-2025 --top 20
vibe-trading alpha list --zoo gtja191 --theme reversal --limit 10
vibe-trading alpha show gtja191_171
```

**Categorization Thresholds (from `bench_runner.py`):**
- **alive:** `ic_mean > 0.02` and `ic_positive_ratio >= 0.55` and `|t| > 2`
- **reversed:** `ic_mean < -0.02` and `|t| > 2`
- **dead:** everything else

**Metrics computed:** `ic_mean`, `ic_std`, `ir` (IC mean / IC std), `ic_positive_ratio`, t-statistic.

**Web UI:** `/alpha-zoo` page with Browse, Detail, Bench views. SSE-streamed progress during bench runs.

### 7.6 Factor Registration
- Factors are registered via the `Registry` class (`agent/src/factors/registry.py`).
- `reg.list(zoo=zoo)` returns alpha IDs for a given zoo.
- `reg.compute(aid, panel)` computes factor values for a given alpha ID and data panel.
- `get_default_registry()` provides the default registry with all 452 alphas pre-loaded.

---

## 8. Swarm

### 8.1 Overview
**29 pre-built multi-agent team presets** that simulate real institutional workflows. Each preset is a YAML-defined DAG of specialized agents.

**File:** `agent/src/swarm/presets/` — 29 YAML files
**File:** `agent/src/swarm/models.py` — Pydantic data models for swarm system

### 8.2 Preset Inventory (Categorized)

**Research & Analysis Teams:**
- `commodity_research_team.yaml`
- `credit_research_team.yaml`
- `crypto_research_lab.yaml`
- `earnings_research_desk.yaml`
- `equity_research_team.yaml`
- `fundamental_research_team.yaml`
- `pairs_research_lab.yaml`
- `sector_rotation_team.yaml`

**Trading & Execution Desks:**
- `convertible_bond_team.yaml`
- `crypto_trading_desk.yaml`
- `derivatives_strategy_desk.yaml`
- `etf_allocation_desk.yaml`
- `global_equities_desk.yaml`
- `macro_rates_fx_desk.yaml`
- `quant_strategy_desk.yaml`
- `statistical_arbitrage_desk.yaml`

**Strategy, Quant & Intelligence:**
- `event_driven_task_force.yaml`
- `factor_research_committee.yaml`
- `macro_strategy_forum.yaml`
- `ml_quant_lab.yaml`
- `sentiment_intelligence_team.yaml`
- `social_alpha_team.yaml`
- `technical_analysis_panel.yaml`

**Governance, Risk & Allocation:**
- `fund_selection_panel.yaml`
- `global_allocation_committee.yaml`
- `investment_committee.yaml`
- `portfolio_review_board.yaml`
- `risk_committee.yaml`

**Geopolitical & Alternative Data:**
- `geopolitical_war_room.yaml`

### 8.3 Example: Investment Committee
**File:** `agent/src/swarm/presets/investment_committee.yaml`

4-agent swarm simulating buy-side fund investment process:
1. **Bull Advocate** — builds bullish case with technicals, fundamentals, sentiment
2. **Bear Advocate** — surfaces risk, challenges consensus
3. **Chief Risk Officer** — reviews and sizes position
4. **Portfolio Manager** — issues final executable decision

Parameters: `max_iterations=50`, `timeout_seconds=1800`, `max_retries=1`

### 8.4 Swarm Data Models
**File:** `agent/src/swarm/models.py`

**Status Enums:**
- `TaskStatus`: `pending -> blocked -> in_progress -> completed | failed | cancelled`
- `RunStatus`: `pending -> running -> completed | failed | cancelled`
- `WorkerStatus`: `completed`, `failed`, `timeout`, `token_limit`, `incomplete`

**Core Models:**
- `SwarmAgentSpec` — role definition parsed from YAML: `id`, `role`, `system_prompt`, `tools[]`, `skills[]`, `max_iterations`, `timeout_seconds`, `model_name`, `max_retries`
- `SwarmTask` — DAG node: `id`, `agent_id`, `prompt_template`, `depends_on[]`, `blocked_by[]`, `input_from{}`, `status`, `summary`, `artifacts[]`
- `SwarmEvent` — event log entry: `type`, `agent_id`, `task_id`, `data`, `timestamp`
- `SwarmRun` — aggregate root: `id`, `preset_name`, `status`, `user_vars`, `agents[]`, `tasks[]`, `final_report`, `total_input_tokens`, `total_output_tokens`, `provider`

### 8.5 Agent Messaging
- **File-based agent message inbox** (mailbox system).
- Each agent has an independent directory under `run_dir/inboxes/{agent_id}/`.
- Messages stored as JSON files with timestamps in filename for ordering.

### 8.6 Execution
- CLI: `vibe-trading --swarm-run <preset> '<json_vars>'`
- TUI: `/swarm run <preset> [vars_json]`
- Streaming progress via SSE.
- `retry_run` to relaunch failed/stale runs (added in v0.1.9).

---

## 9. Security & Risk

### 9.1 Kill Switch (Filesystem Layer)
**File:** `agent/src/live/halt.py` (280 lines)

- **Filesystem-layer kill switch** for live trading — independent of LLM cooperation.
- Enforced before every live order tool invocation.
- Works even if agent loop is wedged, model is looping, or SSE bus is down.

**Sentinel Files:**
| Scope | Path |
|-------|------|
| Global | `<runtime_root>/live/HALT` |
| Per-broker | `<runtime_root>/live/<broker>/HALT` |

- **Fail-closed:** File's existence is the halt. Unreadable/malformed contents still treated as tripped.
- **Atomic write:** Temp file + `os.replace` to prevent partial writes.
- **Privilege separation:** `trip_halt()` is agent-accessible; `clear_halt()` is surface action only (never an agent tool).
- **Preemptive action hook:** `register_halt_action()` — runner observes sentinel and invokes flatten/cancel (separate from `trip_halt` to keep sentinel writer pure).

### 9.2 Pre-Trade Mandate Enforcement
**File:** `agent/src/live/enforcement.py` — Pure decision function
**File:** `agent/src/live/order_guard.py` — Enforcement gate

**9 Checks (in fixed order, fail-closed):**
1. Exclude-list (`universe` breach → DENY)
2. Instrument-type allowance (`instrument` breach → DENY)
3. Asset-class allowance (`universe` breach → DENY)
4. Single-order notional (`quantitative` breach → PAUSE)
5. Post-trade total exposure (`quantitative` breach → PAUSE)
6. Gross leverage (`quantitative` breach → PAUSE)
7. Daily order count (`quantitative` breach → PAUSE)
8. Funding ceiling (`quantitative` breach → PAUSE)
9. Universe floors — market-cap / liquidity (`universe` breach → DENY)

**Breach taxonomy:**
- Structural (`universe`/`instrument`) → hard DENY (agent may never edit mandate)
- Quantitative → PAUSE_FOR_REAUTH

### 9.3 Daily Order Counter
**File:** `agent/src/live/daily_count.py` (54 lines)
- Per-broker daily order counter (UTC calendar day, atomic write).
- Advisory defense-in-depth — broker enforces the real ceiling.
- Fail-open on count read failure (reads as 0), but never on the order itself.
- File: `<broker_dir>/trade_counter.json` with `{"date": "YYYY-MM-DD", "count": N}`

### 9.4 Audit Ledger
**File:** `agent/src/live/audit.py`
- Immutable, append-only compliance ledger for all live trading actions.
- Path: `<runtime_root>/live/audit.jsonl`
- Directory mode: `0700`. File opened in append mode to prevent truncation.
- Survives run-directory cleanup.
- Every record scrubbed via `redact_payload()` before writing (removes OAuth tokens, account numbers, PII).
- **Accountability chain:** `mandate_snapshot_ref` + `consent_record_ref` trace every live order back to the exact user click that authorized the mandate.

**Action types:** `order_placed`, `order_cancelled`, `order_rejected`, `mandate_committed`, `breach`, `halt_tripped`, `halt_cleared`
**Outcomes:** `accepted`, `filled`, `rejected`, `error`, `blocked`

### 9.5 Symbol Whitelist / Universe Control
- Mandate defines `allowed_instruments`, `asset_classes`, `exclude_symbols`.
- Empty `allowed_instruments` == deny all (fail-closed).
- Universe floors for market-cap / liquidity (optional; fail-closed on missing data).

### 9.6 Mandate Schema
- User-committed mandate specifies: symbol universe, order size limits, max exposure, max leverage, daily trade cap, account funding ceiling.
- Schema version checked at gate — unknown version → DENY.
- Expiry: past `consent.expires_at` → DENY, routes to re-auth.

### 9.7 Redaction
**File:** `agent/src/tools/redaction.py` (implied)
- All broker request/response payloads scrubbed before any sink (ledger, trace, SSE bus).
- Sensitive values replaced with `[redacted]`.

---

## 10. Contradictions / Gaps

1. **Swarm messaging source uncertainty:** The `mailbox.py` file was referenced in search results but returned 404 when extracted. The exact implementation of inter-agent messaging may have moved or been renamed. The `models.py` confirms file-based inboxes but we could not inspect the actual file.

2. **MCP tool count discrepancy:** Early v0.1.8 docs mention "17 MCP tools"; v0.1.9 release notes state "36 MCP tools total". The growth is documented but the exact list of all 36 is not fully enumerated in extracted sources.

3. **Strategy Factory AST details:** We confirmed AST purity gate and 300-row lookahead sentinel exist, but the exact implementation files (`ast_validator.py` or similar) were not directly extracted.

4. **Factor registration deep details:** The `registry.py` file was referenced but not fully extracted. We know `reg.list()` and `reg.compute()` but not the full registration API.

5. **Shadow Account parsing formats:** The README mentions parsing 同花顺, 东方财富, 富途, generic CSV — but the exact parser modules were not directly extracted.

---

## 11. Sources

| # | Source | Date Accessed |
|---|--------|---------------|
| 1 | [HKUDS/Vibe-Trading GitHub README](https://github.com/HKUDS/Vibe-Trading/blob/main/README.md) | 2026-06-06 |
| 2 | [HKUDS/Vibe-Trading GitHub Repo](https://github.com/HKUDS/Vibe-Trading) | 2026-06-06 |
| 3 | [agent/mcp_server.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/mcp_server.py) | 2026-06-06 |
| 4 | [agent/backtest/engines/composite.py](https://github.com/forkgitss/HKUDS-Vibe-Trading/blob/main/agent/backtest/engines/composite.py) | 2026-06-06 |
| 5 | [agent/backtest/engines/base.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/backtest/engines/base.py) | 2026-06-06 |
| 6 | [agent/backtest/metrics.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/backtest/metrics.py) | 2026-06-06 |
| 7 | [agent/backtest/validation.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/backtest/validation.py) | 2026-06-06 |
| 8 | [agent/src/live/sdk_order_gate.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/live/sdk_order_gate.py) | 2026-06-06 |
| 9 | [agent/src/tools/trading_connector_tool.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/tools/trading_connector_tool.py) | 2026-06-06 |
| 10 | [agent/src/swarm/models.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/swarm/models.py) | 2026-06-06 |
| 11 | [agent/src/swarm/presets/ directory](https://github.com/HKUDS/Vibe-Trading/tree/main/agent/src/swarm/presets) | 2026-06-06 |
| 12 | [agent/src/swarm/presets/investment_committee.yaml](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/swarm/presets/investment_committee.yaml) | 2026-06-06 |
| 13 | [agent/src/factors/bench_runner.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/factors/bench_runner.py) | 2026-06-06 |
| 14 | [agent/src/factors/zoo/ directory](https://github.com/HKUDS/Vibe-Trading/tree/main/agent/src/factors/zoo) | 2026-06-06 |
| 15 | [vibetrading.wiki/alpha-library/](https://vibetrading.wiki/alpha-library/) | 2026-06-06 |
| 16 | [agent/src/live/halt.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/live/halt.py) | 2026-06-06 |
| 17 | [agent/src/live/enforcement.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/live/enforcement.py) | 2026-06-06 |
| 18 | [agent/src/live/daily_count.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/live/daily_count.py) | 2026-06-06 |
| 19 | [agent/src/live/audit.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/live/audit.py) | 2026-06-06 |
| 20 | [agent/src/tools/shadow_account_tool.py](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/tools/shadow_account_tool.py) | 2026-06-06 |
| 21 | [agent/src/skills/mootdx/SKILL.md](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/src/skills/mootdx/SKILL.md) | 2026-06-06 |
| 22 | [langlabs.io/HKUDS/Vibe-Trading](https://langlabs.io/HKUDS/Vibe-Trading) | 2026-06-06 |
| 23 | [pypi.org/project/vibe-trading-ai/](https://pypi.org/project/vibe-trading-ai/) | 2026-06-06 |
| 24 | [theresanaiforthat.com/company/hkuds/repository/Vibe-Trading/](https://theresanaiforthat.com/company/hkuds/repository/Vibe-Trading/) | 2026-06-06 |
| 25 | [vibetrading.wiki/alpha-library/content/qlib158/index.html](https://vibetrading.wiki/alpha-library/content/qlib158/index.html) | 2026-06-06 |
| 26 | [vibetrading.wiki/alpha-library/content/alpha101/index.html](https://vibetrading.wiki/alpha-library/content/alpha101/index.html) | 2026-06-06 |
| 27 | [vibetrading.wiki/alpha-library/content/gtja191/index.html](https://vibetrading.wiki/alpha-library/content/gtja191/index.html) | 2026-06-06 |
| 28 | [vibetrading.wiki/alpha-library/content/academic/index.html](https://vibetrading.wiki/alpha-library/content/academic/index.html) | 2026-06-06 |
| 29 | [agent/SKILL.md](https://github.com/HKUDS/Vibe-Trading/blob/main/agent/SKILL.md) | 2026-06-06 |
| 30 | [aissential.tech/articles/ca387226-48b6-4dd4-b00b-25d0d1461e65](https://aissential.tech/articles/ca387226-48b6-4dd4-b00b-25d0d1461e65) | 2026-06-06 |
| 31 | [skillsmp.com/skills/hkuds-vibe-trading-agent-skill-md](https://skillsmp.com/skills/hkuds-vibe-trading-agent-skill-md) | 2026-06-06 |
| 32 | [popaiexplorer.com/en/projects/HKUDS/Vibe-Trading](https://www.popaiexplorer.com/en/projects/HKUDS/Vibe-Trading) | 2026-06-06 |
| 33 | [guobi.ai/howto/2026-05-02/960-hkuds-vibe-trading-natural-language-quant-agent](https://www.guobi.ai/howto/2026-05-02/960-hkuds-vibe-trading-natural-language-quant-agent) | 2026-06-06 |
| 34 | [altools.ai/16190.html](https://altools.ai/16190.html) | 2026-06-06 |
| 35 | [driftseas.com/article/hkuds-vibe-trading-github-showcase-1778336059636](https://driftseas.com/article/hkuds-vibe-trading-github-showcase-1778336059636) | 2026-06-06 |
| 36 | [reputagent.com/ecosystem/hkuds-vibe-trading](https://reputagent.com/ecosystem/hkuds-vibe-trading) | 2026-06-06 |
