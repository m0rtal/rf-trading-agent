# Архитектура RF-Trading-Agent

> Глубокий разбор `HKUDS/Vibe-Trading` → адаптированная архитектура для рынка РФ (Мосбиржа + Тинькофф).
> Дата: 2026-06-06 | Источники: research_t_bc48328f.md + research_t_c02607f0.md

---

## 1. Executive Summary

### Что берём из Vibe-Trading

| Паттерн | Где применить |
|---------|---------------|
| **MCP Server envelope** (`list_skills`, `start_research_goal`, `backtest`, `broker_connect`) | Нативная интеграция с Hermes — подключаем как stdio/SSE MCP |
| **Goal store** (auditable research goals с `add_goal_evidence`) | Сохранять research context в Honcho + SQLite task_comments |
| **Report builder** (jinja2 → HTML/PDF) | Универсальный — рынок не важен |
| **AST validation + sandbox** (`RestrictedPython`) | Для LLM codegen стратегий — критично для безопасности |
| **Factor analysis** (Spearman IC/IR) | Математика та же, переносим на РФ-тикеры |
| **Fail-closed gate** (mandate + kill-switch) | Копируем паттерн для `TinkoffGateway` |
| **Shadow Account** (парсинг журнала сделок → bias diagnostics) | Адаптируем под выгрузку Тинькофф |

### Что выбрасываем

| Компонент | Почему |
|-----------|--------|
| **Data loaders** (`yfinance`, `okx`, `ccxt`, `akshare`, `tushare`, `mootdx`, `futu`) | Нет российского рынка |
| **Broker connectors** (IBKR, Robinhood, Alpaca, Binance, Futu, Tiger...) | Нет Тинькофф, нет Мосбиржи |
| **LangGraph Swarm** (29 preset teams) | Заменяем на Hermes kanban — durable, persistent, human-in-the-loop |
| **Alpha Zoo** (qlib158, alpha101, gtja191, academic) | Факторы для A-shares/US — не применимы к Мосбирже |
| **React frontend** (порт 5899) | Избыточно для MVP — заменяем на Streamlit или API-only |
| **37 зависимостей + LangChain + LangGraph** | Тяжёлый стек, заменяем на lightweight |

### 8 ключевых архитектурных решений

1. **Data:** `tinkoff-investments` SDK (основной) + MOEX ISS API (fallback для истории) + DuckDB (кэш)
2. **Backtest:** Кастомный pandas-движок для MVP → миграция на `vectorbt` для скорости
3. **Strategy Factory:** Ollama (`qwen2.5:32b` на `.110`) + AST-валидатор + `RestrictedPython`
4. **Broker:** `TinkoffGateway` с sandbox/paper/live слоями и fail-closed gates
5. **Swarm:** Hermes kanban (auto-decomposer → DAG → review loop) вместо LangGraph
6. **Memory:** Honcho (уже поднят) для persistent research context
7. **MCP:** FastMCP bridge с РФ-specific tools (`backtest_rf`, `get_portfolio_tinkoff`)
8. **Security:** Kill-switch (filesystem) + mandate gates + daily cap + symbol whitelist

---

## 2. Архитектура (текстовая диаграмма)

```
┌─────────────────────────────────────────────────────────────────────┐
│  Hermes Agent (MCP client) ←──stdio/SSE──→ rf-trading-mcp          │
│  └── kanban dashboard (127.0.0.1:9119)                              │
├─────────────────────────────────────────────────────────────────────┤
│  MCP Server (FastMCP, порт 8899)                                    │
│  ├── /research   — запуск анализа, backtest, factor bench          │
│  ├── /broker     — Tinkoff gateway (sandbox → paper → live)       │
│  ├── /alpha      — РФ Alpha Zoo (50–80 факторов)                   │
│  └── /swarm      — kanban task orchestration                       │
├─────────────────────────────────────────────────────────────────────┤
│  Core Services (Docker на .107)                                     │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐             │
│  │ data-ingest  │  │ backtest     │  │ strategy     │             │
│  │ Tinkoff SDK  │  │ pandas/      │  │ factory      │             │
│  │ MOEX ISS     │  │ vectorbt     │  │ Ollama       │             │
│  │ DuckDB cache │  │ metrics.py   │  │ AST sandbox  │             │
│  └──────────────┘  └──────────────┘  └──────────────┘             │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐             │
│  │ broker-gw    │  │ research-mem │  │ report-build │             │
│  │ TinkoffGateway│  │ Honcho       │  │ jinja2→PDF   │             │
│  │ kill-switch   │  │ peer context │  │ weasyprint   │             │
│  └──────────────┘  └──────────────┘  └──────────────┘             │
├─────────────────────────────────────────────────────────────────────┤
│  LLM Inference (.110 Ollama)  — http://192.168.1.110:11434           │
│  Models: qwen2.5:32b (codegen), gemma4:e4b (fast)                  │
└─────────────────────────────────────────────────────────────────────┘
```

---

## 3. Component Mapping Table (12 строк)

| # | Vibe-Trading компонент | РФ-замена | Файл/пакет | Почему именно это |
|---|------------------------|-----------|------------|-------------------|
| 1 | `yfinance` loader | `tinkoff-investments` SDK | `pip install tinkoff-investments` | Официальный SDK Тинькофф. Свечи, стаканы, портфель. Есть sandbox |
| 2 | `akshare` / `tushare` fallback | MOEX ISS API | `requests` → `https://iss.moex.com` | Дневные свечи без rate limit. Не жжёт токены Тинькофф |
| 3 | `~/.vibe-trading/cache` | DuckDB + Parquet | `pip install duckdb` | In-process OLAP. 10-100× быстрее pandas на тяжёлых датасетах |
| 4 | 7 backtest engines | Кастом pandas → vectorbt | `pip install vectorbt` | Векторизован, numba под капотом. API чище Backtrader |
| 5 | LangGraph strategy codegen | Ollama + `RestrictedPython` | `ollama` + `pip install RestrictedPython` | Локальный LLM на `.110`. AST-проверка + sandbox escape |
| 6 | 10 broker connectors | `TinkoffGateway` | Самописный (`broker/tinkoff.py`) | Нет Тинькофф в Vibe-Trading — писать с нуля |
| 7 | Mandate gate + kill-switch | Файловый `kill_switch.json` + `mandate.json` | `broker/gates.py` | Копируем паттерн Vibe-Trading: fail-closed по умолчанию |
| 8 | MCP Server (36 tools) | FastMCP (15-20 tools) | `fastmcp` | Убираем live trading tools. Добавляем РФ-specific |
| 9 | Alpha Zoo (452 alphas) | РФ Zoo (~50-80 факторов) | `alpha/rf_zoo.py` | momentum_rf, mean_reversion_rf, liquidity_rf, carry_rf |
| 10 | LangGraph Swarm (29 teams) | Hermes kanban auto-decomposer | `kanban` + `orchestrator` | Durable queue, persistent, human-in-the-loop gate |
| 11 | Shadow Account (同花顺/富途) | Тинькофф OperationsService | `shadow/tinkoff_parser.py` | Выгрузка сделок через API → bias diagnostics |
| 12 | React frontend (порт 5899) | Streamlit / API-only | `pip install streamlit` | Легче, проще, не тянем 37 зависимостей React |

---

## 4. Roadmap

### Phase MVP (недели 1–2) — Дата-лодер + базовый бэктест

**Цель:** Получить свечи из Тинькофф, сохранить в DuckDB, прогнать простую стратегию.

| Задача | Исполнитель | Критерий приёмки |
|--------|-------------|------------------|
| `TinkoffDataLoader` — свечи, стаканы, инструменты | `developer` | `get_candles(figi, from, to)` → `pd.DataFrame[OHLCV]` |
| DuckDB кэш + инкрементальная докачка | `developer` | Первый запуск качает историю, потом только delta |
| Базовый pandas backtest (buy-and-hold, EMA crossover) | `developer` | `run_backtest(df, strategy) → metrics` |
| MCP tool `backtest_strategy` | `developer` | Hermes вызывает через MCP, получает отчёт |
| `qa` review → `orchestrator` → merge | `qa` + `orchestrator` | PR прошёл review, тесты зелёные |

**Риски:** Rate limits Тинькофф (~300 req/min). Решение: кэшировать всё в DuckDB.

### Phase v0.2 (недели 3–5) — Strategy Factory + LLM codegen

**Цель:** Пользователь пишет промпт → LLM генерирует стратегию → backtest → отчёт.

| Задача | Исполнитель | Критерий приёмки |
|--------|-------------|------------------|
| Prompt-to-code pipeline (Ollama `.110`) | `developer` | Промпт «EMA 20/50 для SBER» → валидный Python-класс |
| AST validation (whitelist импортов, запрет `os.system`) | `developer` | Любой сгенерированный код проходит AST-гейт |
| `RestrictedPython` sandbox | `developer` | Exec в изолированном namespace, нет доступа к ФС |
| Report builder (jinja2 → HTML) | `developer` | Отчёт содержит: сигнал, equity curve, метрики, сделки |
| `qa` review + security audit | `qa` | Нет sandbox escape, нет импортов вне whitelist |

**Риски:** Ollama на `.110` может быть занят Honcho deriver. Решение: приоритет через `ollama ps` + queue.

### Phase v0.3 (недели 6–8) — Broker gateway + security gates

**Цель:** Paper trading через Тинькофф sandbox. Human-in-the-loop перед live.

| Задача | Исполнитель | Критерий приёмки |
|--------|-------------|------------------|
| `TinkoffGateway` — sandbox/paper/live слои | `developer` | `place_order()` в sandbox не трогает реальные деньги |
| Kill-switch (`kill_switch.json`) | `developer` | Если файл существует → все ордера reject |
| Mandate gate (9-check validation) | `developer` | Live ордер проходит 9 проверок перед отправкой |
| Daily cap + symbol whitelist | `developer` | Превышение cap → reject, символ не в whitelist → reject |
| Shadow Account (парсинг сделок Тинькофф) | `developer` | Загрузка CSV → bias diagnostics (disposition, overtrading) |
| `qa` review + `orchestrator` unblock | `qa` + user | Review обязателен для broker-gateway |

**Риски:** Тинькофф Invest API v2 может измениться. Решение: абстрактный `BaseBroker` interface.

### Phase v1.0 (недели 9–12) — РФ Alpha Zoo + swarm + polish

**Цель:** Полноценный комбайн: 50-80 факторов, мульти-агентный анализ, production-ready.

| Задача | Исполнитель | Критерий приёмки |
|--------|-------------|------------------|
| РФ Alpha Zoo (50–80 факторов) | `developer` | `alpha bench --zoo rf_zoo --universe moex_top30` |
| IC/IR factor analysis | `developer` | Spearman correlation, Information Ratio per factor |
| Kanban swarm presets (analyst, risk, executor) | `orchestrator` | Создание связанных задач через `--parent` |
| Honcho memory integration | `developer` | `honcho_conclude` сохраняет предпочтения пользователя |
| CI/CD (GitHub Actions) + tests | `developer` | `pytest` + `ruff` + `mypy` на каждый PR |
| Documentation + deployment guide | `kb_expert` | README с Docker Compose для `.107` |

---

## 5. Интеграция с Hermes

### 5.1 Kanban Swarm (замена LangGraph)

```
Пользователь: «Проанализируй SBER EMA crossover»
    ↓
[kanban create --triage] → auto-decomposer
    ↓
┌─────────────────────────────────────────────┐
│ Todo                                          │
│ • task-1: Tech Analysis (assignee: analyst)   │
│ • task-2: Risk Check (assignee: risk)         │
│   parent=task-1                               │
│ • task-3: Execute (assignee: executor)        │
│   parent=task-2                               │
└─────────────────────────────────────────────┘
    ↓ task-1 complete
┌─────────────────────────────────────────────┐
│ Ready → In Progress: analyst                 │
│   Загружает свечи, генерирует сигнал         │
│   kanban_complete(summary=..., metadata)     │
└─────────────────────────────────────────────┘
    ↓ promote task-2
┌─────────────────────────────────────────────┐
│ Ready → In Progress: risk                    │
│   Проверяет позицию, корреляцию портфеля     │
│   kanban_complete(summary="approved")        │
└─────────────────────────────────────────────┘
    ↓ promote task-3
┌─────────────────────────────────────────────┐
│ Ready → In Progress: executor                  │
│   Готовит ордер                              │
│   kanban_block(reason="review-required:...")│
│ → Blocked (ждёт пользователя в dashboard)    │
└─────────────────────────────────────────────┘
```

**Human-in-the-loop gate:** Пользователь в dashboard или CLI делает `kanban_unblock task-3` → executor respawns → live order.

### 5.2 MCP Bridge

```python
from fastmcp import FastMCP

mcp = FastMCP("rf-trading-research")

@mcp.tool()
def backtest_strategy(prompt: str, ticker: str, period: str):
    """Сгенерировать и прогнать стратегию по промпту"""
    ...

@mcp.tool()
def get_portfolio_snapshot():
    """Текущий портфель из Тинькофф"""
    ...

@mcp.tool()
def run_alpha_bench(universe: str, zoo: str):
    """Бенчмарк факторного зоопарка (MOEX, SBER, GAZP и т.д.)"""
    ...

@mcp.tool()
def broker_place_order(figi: str, direction: str, quantity: int):
    """Paper/live ордер через Тинькофф (gate-controlled)"""
    ...
```

### 5.3 Honcho Memory

```yaml
# Сохраняем через honcho_conclude:
- "User prefers mean-reversion strategies on blue-chips"
- "Avoid Gazprom due to dividend gap volatility"
- "Risk limit: max 2% per trade, 10% daily drawdown"
- "Preferred backtest period: 2020-01-01 to today"
```

**Swarm агенты как Honcho peers:**
- `rf_analyst` — теханализ, генерация сигналов
- `rf_risk` — проверка exposure, корреляция
- `rf_executor` — исполнение ордеров (gate-controlled)

---

## 6. Docker Compose для .107

```yaml
version: "3.8"
services:
  rf-trading-api:
    build: .
    ports:
      - "127.0.0.1:8899:8899"
    environment:
      - OLLAMA_URL=http://192.168.1.110:11434
      - TINKOFF_TOKEN=${TINKOFF_TOKEN}
      - POSTGRES_URL=postgresql+asyncpg://user:pass@db:5432/trading
      - REDIS_URL=redis://redis:6379
    volumes:
      - ./data:/app/data        # DuckDB cache, runs
      - ./mandates:/app/mandates  # kill-switches, daily caps

  db:
    image: postgres:16
    volumes:
      - pgdata:/var/lib/postgresql/data

  redis:
    image: redis:7-alpine

volumes:
  pgdata:
```

---

## 7. Вывод

**Vibe-Trading** — мощный комбайн для US/HK/Crypto. Для РФ он бесполезен из коробки — нет ни данных, ни брокеров, ни факторов под Мосбиржу.

**RF-Trading-Agent** — новый репозиторий, который заимствует **архитектурные паттерны** Vibe-Trading (MCP, goal store, report builder, AST validation, fail-closed gates) и заменяет **все data/broker модули** на Тинькофф + MOEX.

**Ключевое отличие:** swarm через Hermes kanban вместо LangGraph. Это даёт durable queue, persistent context, human-in-the-loop gate для live trading, и автоматический review loop (dev → qa → fix → re-review → approve).

**Следующий шаг:** Создать kanban-эпик «MVP: TinkoffDataLoader + DuckDB + backtest» и назначить на `developer`.