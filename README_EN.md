<p align="center"><img src="docs/assets/banner.svg" alt="AI Trader Team" width="100%"/></p>

# AI Trader Team

[![Test](https://github.com/TLSRUF/ai-trader-team/actions/workflows/test.yml/badge.svg?branch=dev)](https://github.com/TLSRUF/ai-trader-team/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](requirements.txt)
[![Skills](https://img.shields.io/badge/skills-5-informational.svg)](skills/)
[![Agents](https://img.shields.io/badge/agents-4-informational.svg)](agents/)

<p align="center">
  <a href="README.md">한국어</a> ·
  English ·
  <a href="docs/i18n/zh-CN/README.md">中文</a>
</p>

A framework for giving one person a professional-grade investment research team, built on AI agents. It's organized into three layers: slash commands (skills) → parallel sub-agents (perspective-based personas) → deterministic verification tools.

> ⚠️ For educational and research purposes only. This is not investment advice — the final judgment and responsibility are always the user's own.

## Preview

Running `/trade-team` spawns 4 perspective agents that argue in parallel, and the lead synthesizes them without averaging anything away:

<p align="center"><img src="docs/assets/terminal-demo.svg" alt="/trade-team example run — Gray Zone verdict" width="640"/></p>

*(Example data, excerpted from [reports/examples/trade-team-example.md](reports/examples/trade-team-example.md). Not for actual investment decisions.)* Want to see the interaction itself, visually? Check the **[how-it-works page](https://tlsruf.github.io/ai-trader-team/)** (한국어/English/中文).

## Who this is for

- **Swing traders** — quickly filter candidates with `/screen`, then get a 4-perspective (trend / macro / risk / flow) cross-check with `/trade-team` before entry.
- **Long-term holders** — periodically re-verify whether the original thesis behind an open position still holds with `/position-review`.
- **Strategy validators** — instead of relying on qualitative judgment, confirm whether a rule-based strategy is overfit using `tools/backtest.py`'s walk-forward validation.
- **Claude Code users** — already comfortable with Claude Code workflows and looking for a reference design that combines skills, sub-agents, and deterministic tools.

## Architecture

```
Skill Layer   (skills/)   ← per-scenario entry points
     ↓                        ↑
Agent Layer   (agents/)   ← parallel perspective sub-agents
     ↓                        ↑
Tool Layer    (tools/)    ← precise calculation · data verification
     ↓                        ↑
Report Layer  (reports/)  ← ledgers/artifacts, state re-read by the next run
```

See [docs/architecture.md](docs/architecture.md) for a detailed breakdown of each layer.

> `reports/` isn't a write-only log — it's a **ledger that never leaves a judgment without its evidence.** Every report keeps all 4 perspectives' scores, evidence, and counter-arguments intact, and the next run reads that state back in.

## Installation

```bash
git clone https://github.com/TLSRUF/ai-trader-team.git
cd ai-trader-team
pip install -r requirements.txt   # required for live/historical quotes (market_data.py)
./scripts/install-claude-commands.sh
```

Opening this repository in Claude Code makes the `/screen`, `/trade-team`, `/position-review`, `/portfolio`, and `/post-mortem` slash commands available immediately.

```
/screen AAA BBB CCC     # cheap first-pass screening to narrow down candidates
/screen                 # with no arguments, screens the entire reports/watchlist.md
/trade-team AAA         # deep 4-agent analysis, only for tickers that passed screening
/position-review AAA    # periodically re-check whether the original thesis still holds after entry
/portfolio               # real-time dashboard of quotes and unrealized P&L across all open positions
/post-mortem AAA         # review realized P&L (R-multiple) and judgment attribution after exit
```

**Recommended flow**: filter candidates with `/screen` → deep-dive the ones that passed with `/trade-team` to decide on entry → after entry, periodically check for thesis drift with `/position-review` and track real-time P&L with `/portfolio` → after exit, review with `/post-mortem`. Open positions and watchlist tickers are kept as ledgers in `reports/positions.md` and `reports/watchlist.md` respectively, and are automatically read back in on the next run.

### Using the tools from other MCP clients

The calculation and lookup tools in `tools/` (position sizing, Kelly, R-multiples, portfolio heat, quote lookup, etc.) are also exposed as a read-only MCP server (`tools/mcp_server.py`), so MCP clients such as Cursor, Codex, and Claude Desktop can use the same deterministic calculations. It is built on the standard library only and has no order-execution or file-writing capability.

```bash
claude mcp add ai-trader-team -- python /absolute/path/to/ai-trader-team/tools/mcp_server.py
```

See [tools/README.md](tools/README.md#mcp-서버-mcp_serverpy) (Korean) for settings for other clients and the list of exposed tools. The server opens up the Tool layer only — workflows such as the 4-perspective `/trade-team` still require Claude Code.

## Backtesting (`tools/backtest.py`)

Separate from the 4-agent qualitative judgment (the skills above), this tool validates a mechanical trend-following strategy — built purely from the deterministic rules this project already has — against historical data. **It does not reproduce an LLM's qualitative judgment** — the news and context available at each point in time can't be replayed. Instead, it's used to check how robust an approximate strategy ("SMA breakout + fixed % stop + fixed R:R target") is across asset classes and time periods.

```bash
# Simple run — with friction cost (commission + slippage approximation) applied
python tools/backtest.py run --tickers '["AAPL","MSFT","NVDA"]' \
    --start 2023-01-01 --end 2026-08-01 --friction-pct 0.1

# With a concurrent-position capital constraint (portfolio heat limit)
python tools/backtest.py run --tickers '["AAPL","MSFT","NVDA"]' \
    --start 2023-01-01 --end 2026-08-01 --max-heat-pct 6

# Walk-forward validation — select parameters only on the in-sample window,
# then apply them blind to the next, never-seen window to check for overfitting
python tools/backtest.py walk-forward --tickers '["AAPL","MSFT","NVDA"]' \
    --start 2022-01-01 --end 2026-08-01 --window-months 12 --step-months 6
```

For actual validation results, see `reports/2026-08-23-backtest-comparison.md` (parameter tuning on large-cap US equities) and `reports/2026-08-23-backtest-crypto-extension.md` (crypto extension — concluding that the same strategy does not generalize across asset classes).

### Yearly performance vs. S&P 500

Results for a 10-ticker universe (AAPL, MSFT, NVDA, GOOGL, AMZN, META, TSLA, JPM, UNH, XOM),
tuned default parameters, with a 0.1% friction cost applied. Please also read the methodology and
limitations in `reports/2026-08-26-performance-vs-sp500.md` — these are backtested historical
results and do not guarantee future returns.

| Year | AI Trader Team (tuned backtest) | S&P 500 (buy & hold) |
|---|---|---|
| 2022 | **-10.67%** | -19.95% |
| 2023 | **+96.86%** | +24.73% |
| 2024 | **+94.94%** | +24.01% |
| 2025 | **+54.92%** | +16.65% |
| 2026 (through 12/28)† | **+2.2%** | +7.86% |

† 2026 is a year not used for parameter tuning (a holdout) and the figure is before year-end. Running
the same year continuing from the previous year's open positions gives +12.6%, ahead of the index, so
the sign versus the index depends on how it is computed. Either way it was indistinguishable from
chance (`reports/2026-12-29-holdout-2026.md`, written in Korean).

In the 2022 bear market the strategy's drawdown was about half the index's, and in the three years
used for tuning (2023–2025) it clearly outperforms the S&P 500. **But that edge did not reproduce in
2026, a year not used for tuning.** See `reports/2026-08-26-performance-vs-sp500.md` for full
methodology, data sources, and limitations.

**We also tested whether these results could be luck** (`reports/2026-12-18-backtest-significance.md`,
written in Korean). The 2023–2025 profits are not explained by chance even if the parameters were
picked from thousands of combinations (a test that treats trades as independent). Grouping trades by
month to account for same-month co-movement keeps that conclusion up to roughly a hundred combinations,
but assuming thousands, the verdict depends on where the sample is cut. The table above runs each year
separately — starting flat on January 1 and closing any open position at the last close of December —
so a continuous run over the same three years gives different numbers. But **neither of the two years
not used for tuning (2022 and 2026) shows statistical evidence of a positive expectancy per trade.**
2022 only shows "lost less than the index", and the 95% confidence interval of the 2026 mean R excludes
the average of the earlier three years. The claim that the strategy works outside the tuning period, or
in bear and sideways markets, is weakly supported. Across all 17 S&P 500 bear markets since 1987 the
default strategy lost money in 13 of them on the 10 stocks, and simple filters such as the index's
200-day average did not fix that (`reports/2026-12-29-bear-markets.md`, written in Korean).

## Sample output

`/trade-team` runs four perspective sub-agents in parallel and synthesizes them into a single report, like this (excerpted from [reports/examples/trade-team-example.md](reports/examples/trade-team-example.md) — this is example data, not real; do not use it for actual investment decisions):

| Perspective | Tag | Score | Key rationale |
|---|---|---|---|
| Trend | Bull | 4/5 | Bullish alignment across multiple timeframes, breakout confirmed with volume |
| Macro | Neutral | 3/5 | Liquidity environment is favorable, but sector rotation direction conflicts |
| Risk | Bear | 2/5 | Large historical drawdowns in similar past regimes; already holding a highly correlated position |
| Flow | Bull | 4/5 | Confirmed net buying flow and unusual volume; options positioning is neutral |

> **One-line conclusion**: 3 of 4 perspectives (trend, macro, flow) are positive, but the risk manager objects on the basis of a loss scenario — a genuine **Gray Zone** requiring a judgment call on whether to size down or wait for the risk signal to clear.

This kind of disagreement (Gray Zone) is by design, not a bug — the four agents are answering different questions ("will the price go up?" vs. "can this account's context absorb a loss?"), so a natural split in conclusions is expected. The final call always stays with the user. Real output examples for the other skills are all available in [reports/examples/](reports/examples/).

## Folder structure

| Folder | Role |
|---|---|
| `skills/` | Slash command definitions (canonical source) |
| `agents/` | Perspective-based agent persona definitions |
| `tools/` | Deterministic calculation/verification scripts |
| `reports/` | Run output reports, open-position/watchlist ledgers |
| `scripts/` | Install · sync scripts |
| `docs/` | Design documents |
| `tests/` | Tests for `tools/` and `scripts/` scripts |

## Contributing

All work follows **issue → topic branch → PR**. See [CONTRIBUTING.md](CONTRIBUTING.md) (Korean) for the full ruleset.

## License

[MIT](LICENSE)

## How this compares to similar projects

There are already several Claude Code investment-skill projects. For an honest comparison —
including where this one falls short — see [docs/comparison.md](docs/comparison.md) (Korean).

## Credits

The three-layer architecture was benchmarked against [xbtlin/ai-berkshire](https://github.com/xbtlin/ai-berkshire).
