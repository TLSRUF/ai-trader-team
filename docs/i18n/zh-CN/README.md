<p align="center"><img src="../../assets/banner.svg" alt="AI Trader Team" width="100%"/></p>

# AI Trader Team

[![Test](https://github.com/TLSRUF/ai-trader-team/actions/workflows/test.yml/badge.svg?branch=dev)](https://github.com/TLSRUF/ai-trader-team/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](../../../LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](../../../requirements.txt)
[![Skills](https://img.shields.io/badge/skills-5-informational.svg)](../../../skills/)
[![Agents](https://img.shields.io/badge/agents-4-informational.svg)](../../../agents/)

<p align="center">
  <a href="../../../README.md">한국어</a> ·
  <a href="../../../README_EN.md">English</a> ·
  中文
</p>

一个让个人也能拥有专业级投资研究团队的框架，基于 AI 智能体构建。由斜杠命令（Skill）→ 并行子智能体（不同视角的人格）→ 确定性验证工具，三层结构组成。

> ⚠️ 仅供教育与研究用途，不构成投资建议。最终判断与责任始终由用户自行承担。

## 预览

运行 `/trade-team` 时，4 个视角的智能体会并行展开辩论，团队负责人不做折中，直接综合结论：

<p align="center"><img src="../../assets/terminal-demo.svg" alt="/trade-team 运行示例 — Gray Zone 判定" width="640"/></p>

*(示例数据 —— 摘自 [reports/examples/trade-team-example.md](../../../reports/examples/trade-team-example.md)，请勿用于实际投资决策。)* 想直接看交互过程本身？请查看 **[运作原理页面](https://tlsruf.github.io/ai-trader-team/)**（한국어/English/中文）。

## 适合谁使用

- **波段交易者** —— 用 `/screen` 快速筛选候选标的，再用 `/trade-team` 在进场前获得 4 视角（趋势·宏观·风险·资金面）交叉验证
- **长期持有者** —— 用 `/position-review` 定期复查持仓最初的进场依据是否依然成立
- **策略验证者** —— 不依赖主观判断，而是用 `tools/backtest.py` 的 walk-forward 验证来确认规则化策略是否过拟合
- **Claude Code 用户** —— 已经熟悉 Claude Code 工作流，想参考一个结合 Skill / 子智能体 / 确定性工具的框架设计

## 架构

```
Skill Layer   (skills/)   ← 按场景划分的入口
     ↓                        ↑
Agent Layer   (agents/)   ← 按视角划分的并行子智能体
     ↓                        ↑
Tool Layer    (tools/)    ← 精确计算 · 数据校验
     ↓                        ↑
Report Layer  (reports/)  ← 台账/产出物，状态被下一次执行重新读取
```

更详细的分层说明请参阅 [docs/architecture.md](../../architecture.md)。

> `reports/` 不是只写入的日志，而是**不让任何判断脱离依据的台账** —— 每份报告都完整保留 4 个视角的评分、依据与反证，下一次执行会重新读取这些状态。

## 安装

```bash
git clone https://github.com/TLSRUF/ai-trader-team.git
cd ai-trader-team
pip install -r requirements.txt   # 实时/历史行情查询（market_data.py）需要
./scripts/install-claude-commands.sh
```

在 Claude Code 中打开本仓库后，即可直接使用 `/screen`、`/trade-team`、`/position-review`、`/portfolio`、`/post-mortem` 斜杠命令。

```
/screen AAA BBB CCC     # 用低成本筛选先过滤候选
/screen                 # 不带参数时，筛选 reports/watchlist.md 全部内容
/trade-team AAA         # 仅对通过筛选的标的进行 4-agent 深度分析
/position-review AAA    # 进场后定期复查最初的论点是否依然成立
/portfolio              # 全部持仓的实时行情·未实现盈亏仪表盘
/post-mortem AAA        # 平仓后复盘已实现盈亏（R 倍数）与判断归因
```

**推荐流程**：先用 `/screen` 筛选候选 → 仅对通过筛选的标的用 `/trade-team` 深度分析并做出进场判断 → 进场后用 `/position-review` 定期检查论点漂移，并用 `/portfolio` 查看实时盈亏 → 平仓后用 `/post-mortem` 复盘。持仓与关注列表分别记录在 `reports/positions.md`、`reports/watchlist.md` 的台账中，下次执行时会自动读取。

### 在其他 MCP 客户端中使用

`tools/` 中的计算与查询工具（仓位计算、凯利公式、R 倍数、组合风险敞口、行情查询等）也以只读 MCP 服务器（`tools/mcp_server.py`）的形式提供，Cursor、Codex、Claude Desktop 等 MCP 客户端也能使用同样的确定性计算。仅依赖标准库实现，没有下单或写文件的功能。

```bash
claude mcp add ai-trader-team -- python /绝对路径/ai-trader-team/tools/mcp_server.py
```

其他客户端的配置与所提供的工具列表见 [tools/README.md](../../../tools/README.md#mcp-서버-mcp_serverpy)（韩文）。该服务器只开放 Tool 层 —— `/trade-team` 这类四视角工作流仍需要 Claude Code。

## 回测（`tools/backtest.py`）

与上述 4-agent 定性判断（各 Skill）分开，这是把本项目已有的确定性规则单独抽出来、用历史数据验证的工具。**它不重现 LLM 的定性判断** —— 因为每个时间点的新闻与背景无法还原到过去。它验证的是「均线上穿突破 + 固定比例止损 + 固定盈亏比目标价」这一近似策略，在不同资产类别、不同周期下的稳健性。

```bash
# 简单运行 —— 计入摩擦成本（手续费+滑点近似）
python tools/backtest.py run --tickers '["AAPL","MSFT","NVDA"]' \
    --start 2023-01-01 --end 2026-08-01 --friction-pct 0.1

# 计入同时持仓的资金约束（组合风险敞口上限）
python tools/backtest.py run --tickers '["AAPL","MSFT","NVDA"]' \
    --start 2023-01-01 --end 2026-08-01 --max-heat-pct 6

# Walk-forward 验证 —— 仅在样本内区间选参数，
# 应用到从未见过的下一区间，确认是否过拟合
python tools/backtest.py walk-forward --tickers '["AAPL","MSFT","NVDA"]' \
    --start 2022-01-01 --end 2026-08-01 --window-months 12 --step-months 6
```

实际验证结果请参阅 `reports/2026-08-23-backtest-comparison.md`（美股大盘股参数调优）与
`reports/2026-08-23-backtest-crypto-extension.md`（加密货币扩展验证 —— 结论是同一策略
无法跨资产类别泛化）。

### 年度表现（对比 S&P500）

10 支标的（AAPL·MSFT·NVDA·GOOGL·AMZN·META·TSLA·JPM·UNH·XOM）构成的样本池，使用调优后的
默认参数，计入 0.1% 摩擦成本的结果。方法论与局限性请务必一并阅读
`reports/2026-08-26-performance-vs-sp500.md` —— 这是历史回测表现，不保证未来收益。

| 年份 | AI Trader Team（调优回测） | S&P500（买入并持有） |
|---|---|---|
| 2022 | **-10.67%** | -19.95% |
| 2023 | **+96.86%** | +24.73% |
| 2024 | **+94.94%** | +24.01% |
| 2025 | **+54.92%** | +16.65% |
| 2026（截至 12/28）† | **+2.2%** | +7.86% |

† 2026 年是未用于参数调优的年份（样本外），且为年末之前的数值。若从上一年的未平仓头寸连续回测同一年，
结果为 +12.6%，反而领先指数，即相对指数的方向取决于计算方式。无论哪种方式，都与偶然无法区分
（`reports/2026-12-29-holdout-2026.md`，韩文）。

在 2022 年的熊市中，回撤只有指数跌幅的一半左右；用于调优的 2023–2025 年 3 个年度均大幅跑赢 S&P500。
**但在未用于调优的 2026 年，这一优势没有重现。**
详细方法论、数据来源与局限性请参阅 `reports/2026-08-26-performance-vs-sp500.md`。

**我们还检验了这些业绩是否只是运气**（`reports/2026-12-18-backtest-significance.md`，韩文）。
即使假设参数是从数千种组合中挑出的，2023–2025 年的收益也无法用偶然来解释（该检验假设各笔交易相互独立）。
若考虑同月交易同涨同跌而按月分组，约一百种组合以内该结论基本成立，但假设为数千种时，结论取决于样本的切分位置。
上表按年份分别回测——每年 1 月 1 日空仓开始，年末未平仓的头寸按最后收盘价平掉——因此对同样三年连续回测，数值会不同。
但**未用于调优的两个年份（2022 年和 2026 年）都没有统计证据表明每笔交易的期望值为正**：2022 年只能说明“比指数亏得少”，
2026 年平均 R 的 95% 置信区间不包含前三年的平均值。因此“在调优区间之外、在熊市或震荡市中也有效”的结论依据较弱。
回测 1987 年以来标普 500 的全部 17 次熊市，默认策略在 10 只股票上有 13 次亏损，
而指数 200 日均线之类的简单过滤条件并不能修正这一点（`reports/2026-12-29-bear-markets.md`，韩文）。

## 示例输出

`/trade-team` 会并行运行 4 个视角的子智能体，并像下面这样综合成一份报告（以下是从
[reports/examples/trade-team-example.md](../../../reports/examples/trade-team-example.md)
摘录的示例数据 —— 请勿用于实际投资决策）：

| 视角 | 标签 | 评分 | 关键依据 |
|---|---|---|---|
| 趋势 | Bull | 4/5 | 多周期均线呈多头排列，放量突破确认 |
| 宏观 | Neutral | 3/5 | 流动性环境偏友好，但板块轮动方向存在矛盾 |
| 风险 | Bear | 2/5 | 近期类似行情下最大回撤较大，且已持有高相关性仓位 |
| 资金面 | Bull | 4/5 | 净买入资金与异常成交量确认，期权持仓中性 |

> **一句话结论**：4 个视角中有 3 个（趋势·宏观·资金面）偏正面，但风险经理基于亏损情景提出反对，判定为 **Gray Zone** —— 需要判断是缩小仓位介入，还是等风险信号解除后再说。

这种意见分歧（Gray Zone）不是缺陷，而是设计初衷 —— 4 个 agent 回答的是不同的问题（价格会涨吗？vs 在这个账户背景下能承受这笔亏损吗？），分歧是自然结果，最终判断始终留给用户。其余 Skill 的实际输出示例可在 [reports/examples/](../../../reports/examples/) 中全部查看。

## 目录结构

| 目录 | 作用 |
|---|---|
| `skills/` | 斜杠命令定义（canonical source） |
| `agents/` | 按视角划分的 agent 人格定义 |
| `tools/` | 确定性计算/校验脚本 |
| `reports/` | 执行结果报告、持仓/关注列表台账 |
| `scripts/` | 安装·同步脚本 |
| `docs/` | 设计文档 |
| `tests/` | `tools/`、`scripts/` 脚本的测试 |

## 贡献

所有工作始终遵循 **Issue → 主题分支 → PR** 的顺序。详细规则请参阅 [CONTRIBUTING.md](../../../CONTRIBUTING.md)。

## 许可证

[MIT](../../../LICENSE)

## 与同类项目的比较

Claude Code 上已经有好几个投资类 Skill 项目。诚实的对比（包括我们不如对方的地方）请参阅
[docs/comparison.md](../../comparison.md)（韩文）。

## 参考

三层架构参考了 [xbtlin/ai-berkshire](https://github.com/xbtlin/ai-berkshire) 的设计。
