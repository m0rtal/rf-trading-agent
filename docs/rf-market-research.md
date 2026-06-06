# Research: Russian Market Equivalents for Vibe-Trading Components

**Task:** t_c02607f0  
**Date:** 2026-06-06  
**Assignee:** kb_expert  
**Sources:** 25+ primary sources (Tinkoff Invest API docs, MOEX ISS docs, GitHub repos, PyPI packages, Hermes docs, Habr articles)

---

## Executive Summary / Key Findings

1. **Data layer is fully replaceable.** Tinkoff Invest API (gRPC/REST) + MOEX ISS API cover real-time and historical data. DuckDB caching has proven patterns via `dyfinance`-style columnar storage.
2. **Backtesting has two viable engines.** `backtrader-moexalgo` provides native MOEX Algopack integration for event-driven backtests; `vectorbt` enables large-scale parameter sweeps on MOEX data via pandas/NumPy.
3. **Strategy Factory can run on Ollama locally.** Code-LLaMA/Mistral-class models (7B-13B q4/q8) fit consumer GPUs. Code execution MUST be sandboxed — `llm-sandbox` (Docker/Podman/K8s) is the off-the-shelf solution.
4. **Broker abstraction is robust.** Tinkoff provides sandbox, paper, and live contours with identical gRPC contracts. Fail-closed requires client-side circuit breakers and order-state reconciliation.
5. **Ticker mapping is non-trivial.** `uid` is now Tinkoff’s primary identifier; `figi` is deprecated. `class_code` denotes MOEX trading board. A normalization layer is required for MCP/tool exposure.
6. **Alpha Zoo data is limited to ~20-30 reliable RF factors.** Full 50-80 factor coverage requires synthesizing MOEX ISS data (OHLCV, turnover) with custom calculations; dividend/split corporate actions have known ISS lag issues.
7. **Swarm: Hermes Kanban is production-viable for orchestration.** It provides durable SQLite-based task queues, automatic retry, and human-in-the-loop blocking. LangGraph is richer for in-process reasoning graphs; Kanban is better for cross-session, cross-machine durability.
8. **Security requires shadow accounting.** Tinkoff API has dynamic rate limits (100-300 req/min per service) and grade-based stream limits. Regulatory constraints from CBR are evolving; algorithmic trading is permitted but must be declared. Broker trade logs via `OperationsService` provide the canonical source for reconciliation.

---

## 1. Data Layer

### Tinkoff Invest SDK
- **Official Python SDK:** `tinkoff-investments` (PyPI) and `invest-python` (GitHub). Uses gRPC with protobuf contracts.
- **Key capabilities:** streaming market data (candles, orderbooks, trades), unary historical requests (`getHistory`), portfolio/operations queries, order placement/cancelation.
- **Protocols:** gRPC (preferred) and REST. Unary and streaming (bidirectional) supported.
- **Data coverage:** All instruments available in Tinkoff Invest app: MOEX shares, bonds, ETFs, currencies, futures. Options trading via API is **not available** per Tinkoff FAQ.
- **Token access:** Free for Tinkoff Invest clients. Separate sandbox token available for testing.

### MOEX ISS API
- **Endpoint:** `https://iss.moex.com/iss/reference/`
- **Python libraries:**
  - `apimoex` (WLM1ke) — synchronous, pandas-native. Latest v1.5.0 (2026-06-05).
  - `aiomoex` — async version.
- **Data types:** Reference info (tickers, boards), historical candles (OHLCV), daily quotes, turnover, dividend calendars.
- **Corporate actions:** Splits and dividends available but with **significant lag** (months for dividends). Projects like `moex-momentum` use manual overrides and external scrapers (`dohod.ru`) to fill gaps.
- **Free:** All ISS data is free for non-commercial use. No API key required.

### DuckDB Caching
- **Rationale:** DuckDB is columnar, single-file, zero-config, and has native pandas/Polars/Arrow integration. Ideal for analytical queries over multi-ticker OHLCV histories.
- **Proven pattern:** `dyfinance` (GitHub: Qooh0/dyfinance) implements a yfinance-compatible API backed by DuckDB, showing 6-15× faster multi-ticker batch reads than SQLite.
- **Schema suggestion:**
  - `ohlcv(ticker, figi/uid, interval, ts, open, high, low, close, volume)`
  - `instruments(uid, figi, ticker, class_code, isin, sector, board)`
  - `corporate_actions(uid, date, type, value, source)`
- **Implementation:** Use `duckdb.sql()` or `duckdb.connect()` in Python. Polars DataFrames ingest zero-copy.

---

## 2. Backtest Layer

### Option A: backtrader + MOEX
- **`backtrader-moexalgo`** (PyPI) — native MOEX Algopack integration for backtrader.
- Supports backtesting on historical MOEX data and live trading via brokers with QUIK terminals (Alor, Finam).
- Event-driven architecture: mimics real market execution with order types, slippage, commissions.
- **Best for:** Strategies that will transition to live trading; multi-timeframe, multi-asset setups.

### Option B: vectorbt
- Pure vectorized backtesting on pandas/NumPy, accelerated by Numba/Rust.
- Can test thousands of parameter combinations in seconds.
- Works directly with DataFrames from `apimoex` or Tinkoff `getHistory`.
- **Best for:** Rapid research, parameter sweeps, alpha discovery.
- **Trade-off:** Less detailed execution modeling (idealized fills). Manual slippage/commission coding required.

### Option C: Custom pandas
- For simple factor-based strategies, a pure pandas implementation may suffice.
- Use `bt` (backtesting.py) as a lighter alternative to backtrader — improved API, Numba-accelerated.

### Metrics Libraries
- `pyfolio` / `quantstats` for standard metrics (Sharpe, Sortino, max drawdown, Calmar).
- `empyrical` for risk-adjusted returns.
- Custom RF metrics: MOEX Index (IMOEX / MCFTRR) as benchmark.

---

## 3. Strategy Factory (LLM Code Generation)

### Ollama Local Deployment
- **Tool:** `ollama` CLI — open-source, simplifies local LLM serving.
- **Recommended models for code generation:**
  - **CodeLlama** (7B-13B q4/q8) — optimized for programming.
  - **Mistral** (7B q4) — general-purpose, fast.
  - **Qwen2.5-Coder** (7B-14B) — strong on Python.
- **Hardware requirements:**
  - 4-6 GB VRAM → 7B q4
  - 8-12 GB VRAM → 7B q8 or 13B q4
  - 16-32 GB VRAM → 13B fp16, 30B q4
- **Cloud fallback:** Runpod, Vast.ai, or local server-class GPU for larger models.

### Code Generation Sandboxing
- **Critical requirement:** LLM-generated code must never run unsupervised in the host environment.
- **Solution:** `llm-sandbox` (PyPI, GitHub: vndee/llm-sandbox)
  - Containerized execution: Docker (default), Kubernetes, Podman.
  - Resource limits: CPU, memory, execution time.
  - Network isolation optional.
  - Multi-language: Python, JS, Java, C++, Go, R.
  - Artifact extraction: captures plots/visualizations.
  - MCP server support for agent integration.
- **Integration pattern:**
  1. LLM generates strategy code.
  2. Code is injected into `SandboxSession(lang="python")`.
  3. Session runs with mocked data / small sample.
  4. Outputs (plots, metrics, stdout) are extracted.
  5. If safe and valid, code is promoted to backtest stage.

---

## 4. Broker Layer

### Tinkoff Invest API — Trading Services
- **OrdersService:** `PostOrder`, `CancelOrder`, `GetOrderState`, `GetOrders`, `ReplaceOrder`.
- **StopOrdersService:** Stop-loss, take-profit, stop-limit orders.
- **TradesStream:** Real-time execution stream (WebSocket/gRPC).
- **Order types:** Market, Limit, Stop, Stop-Limit.
- **Idempotency:** `order_id` field (UID format, max 36 chars) prevents duplicate orders on retry.

### Sandbox vs Paper vs Live
- **Sandbox:**
  - Endpoint: `sandbox-invest-public-api.tinkoff.ru:443`
  - Methods prefixed with `Sandbox` (e.g., `postSandboxOrder`).
  - Unlimited virtual funds via `sandboxPayIn`.
  - Order history retained for **7 days only**.
  - Identical request/response types to production.
- **Paper / Live:**
  - Endpoint: `invest-public-api.tinkoff.ru:443`
  - Same API surface; risk is the only difference.
  - No separate "paper" mode — sandbox is the paper equivalent.

### Order Gate Patterns
- **Pre-trade checks:**
  - `GetMaxLots` — calculate available lots before order.
  - `GetWithdrawLimits` — ensure sufficient funds.
  - `GetOrderState` — verify no duplicate pending orders.
- **Fail-closed mechanisms:**
  - If API returns `UNAVAILABLE` or `RESOURCE_EXHAUSTED`, halt new orders.
  - Circuit breaker: track error rate; open circuit after N consecutive failures.
  - Daily PnL / drawdown kill switch: shadow-accounting layer enforces max loss.

---

## 5. MCP (Model Context Protocol) / Ticker Conventions

### Identifiers
- **`uid`** — Tinkoff’s current primary identifier (preferred over FIGI).
- **`figi`** — 12-char global ID; deprecated in Tinkoff but still present.
- **`ticker`** — Short symbol (e.g., `SBER`, `GAZP`). Not unique across boards.
- **`class_code`** — MOEX trading board/section (e.g., `TQBR` for ordinary shares, `TQTF` for ETFs).
- **`isin`** — International standard; available via InstrumentsService.
- **Resolution:** Use `FindInstrument` or `GetInstrumentBy` with `id_type = INSTRUMENT_ID_TYPE_POSITION_UID`.

### MCP Tool Design
- Expose normalized functions:
  - `resolve_ticker(ticker, class_code=None) → uid, figi, board`
  - `get_ohlcv(uid, interval, start, end) → DataFrame`
  - `get_liquidity(uid) → turnover, spread, flag`
  - `place_order(uid, direction, quantity, order_type, price=None) → order_id`
  - `get_portfolio(account_id) → positions, cash, pnl`
- All internal tools should accept `uid` and map to Tinkoff/MOEX APIs transparently.

---

## 6. Alpha Zoo (RF-Specific Factors)

### Data Availability Assessment
- **High-quality, readily available data:**
  - Daily OHLCV for all MOEX liquid equities (via MOEX ISS / Tinkoff `getHistory`).
  - Turnover, volume, number of trades.
  - Index data: MOEX Russia Index (IMOEX), total return index (MCFTRR).
- **Partial / lagged data:**
  - Dividends: available via ISS but with months of lag. Requires manual curation or external scrapers.
  - Splits/bonus issues: available via ISS + manual overrides.
  - Fundamental data (P/E, P/B, EPS): not directly available via ISS. Requires external data vendors (Smart-Lab, dohod.ru, or paid feeds).

### Proposed RF Factor Set (50-80 factors)
Based on available MOEX data, the following factor categories are feasible:

| Category | Example Factors | Data Source | Feasibility |
|----------|----------------|-------------|-------------|
| **Momentum** | 1M/3M/6M/12M returns (skip 1M), 12M vol-adjusted momentum, path-dependent momentum | ISS OHLCV | ✅ High |
| **Mean Reversion** | 5D/10D/20D return reversal, RSI, Bollinger %B, distance from SMA | ISS OHLCV | ✅ High |
| **Liquidity** | Turnover / mkt cap, Amihud illiquidity, volume spike, bid-ask spread proxy | ISS turnover + Tinkoff orderbook | ✅ Medium-High |
| **Carry** | Dividend yield (lagged), bond-equity carry spread | External dividends + ISS prices | ⚠️ Medium (div lag) |
| **Quality** | ROE, earnings stability, accruals | External fundamentals | ❌ Low (no free API) |
| **Value** | P/E, P/B, EV/EBITDA | External / manual | ⚠️ Medium |
| **Volatility** | Realized vol (20D/60D), GARCH(1,1), Parkinson, Yang-Zhang | ISS OHLCV | ✅ High |
| **Technical** | MACD, Stochastic, ATR, ADX, Ichimoku | ISS OHLCV | ✅ High |
| **Microstructure** | Order imbalance, trade sign, VPIN | Tinkoff streaming | ⚠️ Medium (stream limits) |

**Realistic factor count:** ~30-40 factors can be built purely from free MOEX/Tinkoff data. Reaching 50-80 requires supplementing with:
- Hand-curated fundamental data (Smart-Lab scraping).
- Bond market data (MOEX bonds board).
- FX/currency data (CBR rates).

**Known limitation:** ISS corporate action data is incomplete and lagged. Any factor using total returns must implement a manual dividend/split override pipeline (as `moex-momentum` does).

---

## 7. Swarm (Orchestration)

### Hermes Kanban-Native Swarm
- **Architecture:** SQLite-backed task board with dispatcher loop (60s tick). Tasks transition through `triage → todo → ready → running → blocked → done → archived`.
- **Key features:**
  - **Durable:** Survives restarts, crashes, context window limits.
  - **Named workers:** Each task assigned to a specific profile (`kb_expert`, `coder`, `reviewer`).
  - **Dependency DAG:** Parent-child links auto-promote children when parents complete.
  - **Human-in-the-loop:** `kanban_block` + `kanban_unblock` enables human review at any stage.
  - **Auto-retry:** Crashed/timed-out tasks are reclaimed and re-queued.
- **Swarm pattern:** An orchestrator profile decomposes a goal into child tasks, creates them on the board, and completes. Downstream workers pick up ready tasks automatically.
- **Trade-off:** Higher latency (60s dispatch tick) than in-process delegation. Better for long-running, multi-stage pipelines.

### LangGraph
- **Architecture:** In-process graph-based state machine. Nodes = agents/tools, edges = routing logic.
- **Key features:**
  - **Low latency:** Sub-second transitions between nodes.
  - **Rich state:** Thread-level persistence, checkpointing, human-in-the-loop via interrupts.
  - **Streaming:** Real-time token/streaming output from LLM nodes.
- **Trade-off:** State is in-process or requires external checkpoint DB (Redis/Postgres). Less natively multi-machine than Kanban.

### Recommendation for Vibe-Trading
| Use Case | Recommended |
|----------|-------------|
| Long-running research pipeline (data → backtest → review → deploy) | **Hermes Kanban** |
| Real-time strategy generation and execution within a single session | **LangGraph** |
| Hybrid: durable pipeline for research, LangGraph for in-session reasoning | **Both** |

---

## 8. Security

### Tinkoff API Limits (Dynamic)
- **Unary limits (requests/minute):**
  - Instruments: 200 gRPC / 100 REST
  - Accounts: 100 gRPC / 50 REST
  - Operations: 200 gRPC / 100 REST
  - Quotes: 300 gRPC / 150 REST
  - `getHistory` (REST only): 30 req/min
  - Orders (post): 300 gRPC / 150 REST
  - Stop orders: 50 gRPC / 25 REST
- **Stream limits (by grade):**
  - 5 grades based on 30-day order history and fill rate.
  - Grade 1: 2 quote streams, 1 order stream, 1 operations stream.
  - Grade 5: unlimited quote streams.
  - Grade recalculated daily after market close.
- **IP-level limit:** 1000 requests/minute per IP (hard ceiling).
- **Error metadata:** gRPC trailers include `x-ratelimit-remaining`, `x-ratelimit-reset`, `x-tracking-id` for intelligent backoff.

### Regulatory Constraints (CBR / Russia)
- **Algorithmic trading:** Permitted for individuals via licensed brokers (Tinkoff is licensed). No special HFT license required for typical retail algorithmic strategies.
- **Reporting:** No explicit pre-registration of trading algorithms for retail clients as of 2025-2026. Brokers may require acknowledgment of algorithmic trading intent.
- **Crypto/securities separation:** CBR maintains strict separation. Trading robots must operate within securities/futures markets only.
- **Anti-collusion:** 2023 amendments to Art. 14.32 of the Russian Code of Administrative Offences penalize automated programs for anti-competitive pricing. Ensure strategies do not manipulate market prices.
- **Tax:** Personal income tax (13% flat) on capital gains. Broker acts as tax agent and withholds automatically. Algorithmic trading does not change tax treatment.

### Shadow Accounting
- **Purpose:** Maintain an independent ledger of intended vs executed trades to detect broker errors, API anomalies, or strategy bugs.
- **Canonical source:** Tinkoff `OperationsService` provides:
  - `GetOperations` / `GetOperationsByCursor` — paginated trade history.
  - `GetPortfolio` — current positions and average prices.
  - `GetPositions` — detailed position breakdown.
- **Shadow accounting pipeline:**
  1. Strategy emits intended orders (with `order_id` idempotency key).
  2. Local shadow DB records intent: `shadow_orders(order_id, uid, direction, qty, price, timestamp, status)`.
  3. Poll `GetOrderState` and `TradesStream` to update actual execution.
  4. Daily reconciliation: compare shadow_orders vs broker operations. Flag mismatches.
- **Fail-closed trigger:** If reconciliation detects >N unmatched orders or >X rubles discrepancy, halt trading and alert human operator.

---

## Search Queries Used

### Russian
1. `Tinkoff Invest SDK API Python примеры MOEX данные`
2. `MOEX ISS API endpoints форматы данных equities`
3. `backtrader vectorbt MOEX российские акции backtesting`
4. `Tinkoff sandbox paper trading API лимиты регуляторика`
5. `Ollama локальное развертывание LLM генерация торговых стратегий Python sandbox`

### English
6. `MOEX equities backtesting python backtrader vectorbt Russian stocks example`
7. `Tinkoff Invest API sandbox paper trading mode how to use`
8. `Russian stock market momentum mean reversion liquidity carry factors alpha`
9. `Hermes kanban swarm multi-agent vs LangGraph orchestration`
10. `code generation sandboxing LLM trading strategies secure execution Python`

---

## Sources

| # | Source | URL | Accessed |
|---|--------|-----|----------|
| 1 | Tinkoff Invest API Docs (Python FAQ) | https://tinkoff.github.io/investAPI/faq_python/ | 2026-06-06 |
| 2 | Tinkoff Invest API Limits | https://tinkoff.github.io/investAPI/limits/ | 2026-06-06 |
| 3 | Tinkoff Invest API Instruments FAQ (FIGI, class_code) | https://tinkoff.github.io/investAPI/faq_instruments/ | 2026-06-06 |
| 4 | Tinkoff Invest API Orders Reference | https://tinkoff.github.io/investAPI/orders/ | 2026-06-06 |
| 5 | Tinkoff Invest API Getting Started | https://tinkoff.github.io/investAPI/ | 2026-06-06 |
| 6 | apimoex Documentation (MOEX ISS) | https://wlm1ke.github.io/apimoex/build/html/index.html | 2026-06-06 |
| 7 | MOEX ISS Reference | https://iss.moex.com/iss/reference/ | 2026-06-06 |
| 8 | backtrader-moexalgo PyPI | https://pypi.org/project/backtrader-moexalgo/ | 2026-06-06 |
| 9 | backtrader vs vectorbt Comparison | https://investingrobots.com/backtrader-vs-vectorbt/ | 2026-06-06 |
| 10 | vectorbt Documentation | https://vectorbt.dev/ | 2026-06-06 |
| 11 | Ollama Guide (Habr) | https://habr.com/ru/articles/951962/ | 2026-06-06 |
| 12 | llm-sandbox GitHub | https://github.com/vndee/llm-sandbox | 2026-06-06 |
| 13 | llm-sandbox PyPI | https://pypi.org/project/llm-sandbox/ | 2026-06-06 |
| 14 | Tinkoff Sandbox Service (DeepWiki) | https://deepwiki.com/vitalets/tinkoff-invest-api/4.6-sandbox-service | 2026-06-06 |
| 15 | Tinkoff Error Handling (DeepWiki) | https://deepwiki.com/vitalets/tinkoff-invest-api/8.2-error-handling | 2026-06-06 |
| 16 | dyfinance GitHub (DuckDB caching) | https://github.com/Qooh0/dyfinance | 2026-06-06 |
| 17 | Financial Time Series Workshop (DuckDB/Polars) | https://github.com/tobalo/financial-time-series-workshop | 2026-06-06 |
| 18 | moex-momentum GitHub (MOEX momentum strategy) | https://github.com/XCemaXX/moex-momentum | 2026-06-06 |
| 19 | Hermes Kanban Docs | https://hermes-agent.nousresearch.com/docs/user-guide/features/kanban | 2026-06-06 |
| 20 | Hermes Kanban Tutorial | https://hermes-agent.nousresearch.com/docs/user-guide/features/kanban-tutorial | 2026-06-06 |
| 21 | The Hermes Kanban Guide (magnus919) | https://magnus919.com/2026/05/the-hermes-kanban-a-complete-guide-to-multi-agent-task-orchestration/ | 2026-06-06 |
| 22 | CBR Algorithmic Collusion Paper | https://iorj.hse.ru/data/2024/12/10/1926019368/8 Girich_ENG.pdf | 2026-06-06 |
| 23 | CBR Annual Report 2024 | https://cbr.ru/Collection/Collection/File/55580/ar_2024_e.pdf | 2026-06-06 |
| 24 | MOEX Python Repositories (GitHub Topics) | https://github.com/topics/moex?l=python&o=desc&s=updated | 2026-06-06 |
| 25 | poptimizer (MOEX portfolio optimization) | https://github.com/WLM1ke/poptimizer | 2026-06-06 |

---

## Gaps & Open Questions

1. **Fundamental data:** No free, structured API for Russian equity fundamentals (P/E, P/B, ROE). Smart-Lab and dohod.ru require scraping. Paid vendors (Bloomberg, Refinitiv) are expensive.
2. **Dividend/split latency:** MOEX ISS lags by months. A production system needs a curated corporate-action pipeline with manual overrides.
3. **Real-time microstructure:** Streaming orderbook and tape data is available via Tinkoff, but stream grade limits (max 300 subscriptions per connection) constrain large universes.
4. **Regulatory clarity:** While retail algorithmic trading is permitted, evolving CBR guidance on HFT and market manipulation requires monitoring.
5. **GPU for Ollama:** Local 13B+ models require a discrete GPU. Cloud GPU rental (Runpod/Vast) is a viable alternative but introduces latency.
6. **Shadow accounting:** Tinkoff `OperationsService` provides canonical data, but paginated cursors require careful handling for high-frequency strategies.

---

*End of Research Notes*
