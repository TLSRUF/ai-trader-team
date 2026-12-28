# tools/

이 폴더는 LLM 서술과 분리된 **결정론적 계산/검증 스크립트**를 담습니다. 금액·비율·밸류에이션처럼 정확도가 중요한 계산은 여기 스크립트로 수행하고, 에이전트는 결과를 인용만 합니다.

## 규칙

- 외부 의존성 최소화 (가능하면 표준 라이브러리만 사용)
  - **예외**: 실시간/과거 "시세 조회"는 표준 라이브러리로 할 수 없는 일이라, `market_data.py` 한 파일에만 `yfinance`(무료, API 키 불필요)를 허용한다. 계산 계층(`trading_rigor.py`)은 계속 의존성 없이 유지한다 — `requirements.txt` 참고.
- 부동소수점 오차가 문제되는 계산은 `Decimal` 등 정확한 타입 사용
- CLI로 직접 실행 가능해야 함 (에이전트가 Bash로 호출)
- 각 스크립트는 입력/출력 형식을 문서 상단 docstring에 명시

## 현재 구현된 도구

| 파일 | 설명 |
|---|---|
| [`trading_rigor.py`](trading_rigor.py) | 시세/지표 교차검증, 리스크 기반 포지션 사이징(고정 비율/켈리 기준), 리스크·리워드 비율, 실현 손익(R-멀티플), 두 시계열 간 상관계수, 포트폴리오 전체 리스크(히트) 계산. `Decimal` 기반, 외부 의존성 없음, CLI(`argparse`)로 직접 실행 가능 |
| [`market_data.py`](market_data.py) | `yfinance`로 실시간 현재가·과거 일별 종가를 조회. 계산은 하지 않고 조회한 값을 Decimal 문자열로 반환만 함 — 이후 계산은 `trading_rigor.py`를 거친다 |
| [`positions_ledger.py`](positions_ledger.py) | `reports/positions.md` 표를 파싱해 행 딕셔너리 리스트로 반환하는 공용 유틸 (`trading_rigor.py`·`portfolio_dashboard.py`가 공유) |
| [`cli_utils.py`](cli_utils.py) | Windows 콘솔 UTF-8 인코딩 강제 등, 모든 CLI 스크립트가 공유하는 최소 유틸 (`trading_rigor.py`·`market_data.py`·`portfolio_dashboard.py`·`backtest.py`가 공유) |
| [`portfolio_dashboard.py`](portfolio_dashboard.py) | 보유 포지션 전체의 실시간 시세·미실현 손익·포트폴리오 히트를 한 번에 계산 (`market_data.py` + `trading_rigor.py` 조합, 순수 집계라 LLM 판단 없음) |
| [`backtest.py`](backtest.py) | 기계적 추세추종 전략(SMA 상향 돌파 진입 + 고정% 손절 + 고정 R:R 목표가)을 과거 데이터로 시뮬레이션. **주의**: AI Trader Team의 4-agent 정성적 판단을 재현하지 않는다 — 아래 설명 참고 |
| [`backtest_stats.py`](backtest_stats.py) | 백테스트 성과가 "우연이 아닌가"를 따지는 통계 모듈 — 거래 단위 Sharpe, Probabilistic·Deflated Sharpe Ratio(여러 조합 중 최고를 고른 효과 보정), 최소 거래 수. 표준 라이브러리만 사용하며 `backtest.py`가 결과의 `significance`·`significance_by_month`로 자동 호출한다 — 아래 "성과의 통계적 유의성" 참고 |
| [`mcp_server.py`](mcp_server.py) | 위 계산·조회 도구를 읽기 전용 MCP 서버(stdio)로 노출해 Cursor·Codex·Claude Desktop 같은 클라이언트에서도 쓰게 한다. 표준 라이브러리만 사용, 새 계산 로직 없음 — 아래 "MCP 서버" 절 참고 |

```bash
python tools/market_data.py quote --ticker AAPL
python tools/market_data.py history --ticker AAPL --start 2023-01-01 --end 2023-12-31
```

`quote`는 현재가(또는 가장 최근 종가)를, `history`는 기간별 일별 종가(배당·분할 조정됨)를 조회합니다. `pip install -r requirements.txt`로 `yfinance`를 먼저 설치해야 합니다. 존재하지 않는 티커·네트워크 실패 시 트레이스백 대신 `오류: ...` 메시지와 종료 코드 1을 반환합니다.

```bash
python tools/portfolio_dashboard.py
python tools/portfolio_dashboard.py --positions-file reports/positions.md
```

`portfolio_dashboard.py`는 `reports/positions.md`의 "보유중" 행 전체에 대해 실시간 시세를 조회하고 미실현 손익(R-멀티플)·포트폴리오 히트를 계산해 JSON으로 반환합니다. 한 티커의 시세 조회가 실패해도(네트워크 문제, 상장폐지 등) 전체가 멈추지 않고 그 티커만 `errors`에 기록한 뒤 나머지를 계속 처리합니다. `/portfolio` 스킬이 이 스크립트 하나만 호출해서 결과를 표로 옮깁니다.

```bash
python tools/trading_rigor.py cross-validate --field price --values '{"소스A": 101.2, "소스B": 101.5}'
python tools/trading_rigor.py position-size --account 10000 --risk-pct 1 --entry 100 --stop 95
python tools/trading_rigor.py kelly --win-rate 55 --avg-win 200 --avg-loss 100
python tools/trading_rigor.py risk-reward --entry 100 --stop 95 --target 115
python tools/trading_rigor.py realized-pnl --entry 100 --stop 95 --target 115 --exit 110
python tools/trading_rigor.py unrealized-pnl --entry 100 --stop 95 --target 115 --current 108
python tools/trading_rigor.py correlation --series-a '[1, 2, 3, 4, 5]' --series-b '[2, 3, 5, 4, 6]'
python tools/trading_rigor.py portfolio-heat --risk-pcts '[1, 1.5, 2]' --max-heat-pct 6
python tools/trading_rigor.py portfolio-heat --positions-file reports/positions.md --max-heat-pct 6
```

`kelly`는 승률(%)과 손익비(평균 승리/평균 손실)로 켈리 기준 최적 베팅 비율을 계산합니다. 전액 켈리(`full_kelly_pct`)는 파산 위험이 커서 실전에서 그대로 쓰지 않는 것이 일반적이므로, 흔히 쓰이는 half-Kelly·quarter-Kelly도 함께 반환합니다. 비율이 0 이하면(통계적 우위 없음) 경고와 함께 종료 코드 1을 반환합니다. `position-size`가 사용자가 정한 고정 리스크 비율로 사이징한다면, `kelly`는 과거 성과(예: `/post-mortem`으로 쌓인 승/패 기록)로부터 비율을 역산합니다.

`realized-pnl`은 청산된 포지션의 실제 청산가를 계획했던 리스크(1R = |진입가-손절가|) 대비 R-멀티플로 환산합니다. 가격 등락률이 아니라 "계획한 리스크 대비 실제 성과"로 승패(win/loss/breakeven)를 일관되게 비교할 때 사용하며, 청산 후 회고를 위한 기반 계산입니다. `unrealized-pnl`은 계산 로직이 완전히 동일하되 **아직 청산되지 않은** 포지션에 쓰는 버전입니다(현재가를 넘김) — `/portfolio` 대시보드가 사용합니다. 청산을 암시하는 "win/loss" 대신 `status`가 profit/loss/breakeven으로 나옵니다.

`correlation`은 피어슨 상관계수(-1~1)와 함께 낮음(<0.3)/중간(0.3~0.7)/높음(≥0.7) 등급을 절대값 기준으로 반환합니다. 리스크 관리자가 "기존 보유 포지션과의 분산 효과"를 감이 아니라 수치로 판정할 때 사용합니다.

`portfolio-heat`는 보유 포지션 각각의 계좌 대비 리스크%를 합산해, 모든 포지션이 동시에 손절될 경우 계좌가 잃는 비율(포트폴리오 히트)을 계산합니다. `--risk-pcts`로 직접 JSON 배열을 넘기거나(둘 중 하나 필수), `--positions-file reports/positions.md`로 원장을 넘기면 "상태"가 "보유중"인 행의 계좌리스크%를 자동으로 읽어들입니다 — 후자를 쓰면 값을 매번 손으로 다시 입력할 필요가 없습니다. 한도(기본 6%)를 초과하면 경고와 함께 종료 코드 1을 반환합니다.

교차검증에서 편차 경고가 하나라도 있으면 종료 코드 1을 반환합니다 (스크립트에서 감지하기 쉽도록).

```bash
python tools/backtest.py run --ticker AAPL --start 2024-01-01 --end 2025-01-01
python tools/backtest.py run --tickers '["AAPL", "MSFT", "NVDA"]' \
    --start 2024-01-01 --end 2025-01-01 --friction-pct 0.1

# 파라미터를 여러 조합 탐색해서 골랐다면 시도한 수를 알려 주세요 (다중검정 보정, 아래 참고)
python tools/backtest.py run --tickers '["AAPL", "MSFT", "NVDA"]' \
    --start 2024-01-01 --end 2025-01-01 --friction-pct 0.1 --n-trials 100

# 거래별 R-멀티플만으로 유의성 판정
python tools/backtest_stats.py assess --r-multiples '[3, -1, -1, 2.5, -1, 3, -1, -1, 2, 1.5]' --n-trials 16

# 거래별 묶음 라벨(청산 월 등)을 주면 독립 가정을 덜어낸 묶음 단위 검정(clustered)도 함께 낸다
python tools/backtest_stats.py assess --r-multiples '[3, -1, -1, 2.5, -1, 3]' \
    --groups '["2024-01", "2024-01", "2024-02", "2024-02", "2024-03", "2024-03"]'

# 파라미터 스윕 — 조합 전체를 돌려 순위를 매기고 시행 수를 기록, 1위의 유의성(DSR)까지 계산
python tools/backtest.py sweep --tickers '["AAPL", "MSFT", "NVDA"]' \
    --start 2023-01-01 --end 2025-12-31 --friction-pct 0.1 \
    --grid-ranges '{"sma_window": ["10", "20", "30"], "stop_pct": ["3", "5"]}' --prior-trials 0

# 동시 보유 포지션 자본 제약 (포트폴리오 히트 한도)
python tools/backtest.py run --tickers '["AAPL", "MSFT", "NVDA"]' \
    --start 2024-01-01 --end 2025-01-01 --max-heat-pct 6

# 포워드 테스트 시작일 지정 — 시세는 --start부터 받아 이동평균 준비에만 쓰고,
# 신규 진입은 --entry-start(포함) 이후 종가에서만 한다 (그날 빈손으로 출발)
python tools/backtest.py run --tickers '["AAPL", "MSFT", "NVDA"]' \
    --start 2026-10-01 --end 2027-01-01 --entry-start 2026-12-30 --friction-pct 0.1

# 워크포워드 검증 — in-sample 구간에서만 파라미터를 고르고 그 결과를
# 한 번도 보지 않은 다음 out-of-sample 구간에 적용해 과최적화 여부를 확인
python tools/backtest.py walk-forward --tickers '["AAPL", "MSFT", "NVDA"]' \
    --start 2022-01-01 --end 2026-08-01 --window-months 12 --step-months 6
```

`backtest.py`는 이동평균(기본 10일) 상향 돌파를 진입 신호로, 고정 손절%(기본 3%)와 고정 목표 R-멀티플(기본 3R)을 청산 규칙으로 쓰는 기계적 전략을 시뮬레이션합니다. 여러 티커를 바스켓으로 넘기면 모든 거래를 청산일 순으로 합쳐 거래당 계좌 리스크%(기본 1%)만큼 복리로 누적한 총수익률을 계산합니다. 기본 파라미터는 2023~2025년·10/20종목 두 유니버스에서 교차 검증된 튜닝값입니다 (`reports/2026-08-23-backtest-comparison.md` 참고). `--friction-pct`로 수수료·슬리피지 근사치를 반영하면 더 보수적인 결과를 얻을 수 있습니다 (기본 0=무마찰).

`--entry-start YYYY-MM-DD`는 `run`에서 그 날짜(포함) 이후의 종가에서만 신규 진입하게 합니다. `--start`부터의 시세는 이동평균 준비에만 쓰므로, `--start`를 시작일에 맞췄을 때 첫 `sma_window+1`거래일이 진입 불가가 되는 문제 없이 시작일에 빈손으로 출발한 결과를 얻습니다 — 포워드 테스트용입니다. `--start` 이상 `--end` 미만이어야 하고, 아니면 시세를 받기 전에 오류를 냅니다. 라이브러리로는 `simulate_trend_strategy(..., entry_allowed=콜러블)`이 같은 일을 일반화한 훅입니다(`(인덱스, 날짜) -> bool`, 진입 신호가 났을 때만 호출되며 False면 그 신호를 건너뜁니다. 건너뛰면 이후 신호가 달라지므로 거래 목록을 사후에 거르는 것과 결과가 다릅니다). MCP `backtest_run`과 `walk-forward`·`sweep`에는 노출하지 않았습니다.

`--max-heat-pct`를 `run`/`walk-forward` 양쪽에 넘기면 `trading_rigor.py portfolio-heat`와 같은 개념으로 동시 보유 포지션의 자본 제약을 반영합니다 — 신규 진입 시점에 이미 열려 있는 포지션들의 리스크% 합이 한도를 넘으면 그 신호를 스킵합니다(`skipped_for_heat_limit`로 몇 건이 스킵됐는지 반환). 종목 수가 적어 동시 신호가 애초에 겹치지 않으면 한도를 걸어도 결과가 바뀌지 않을 수 있습니다.

`walk-forward` 서브커맨드는 전체 기간에 파라미터를 맞춘 뒤 같은 기간으로 검증하는 과최적화(hindsight)를 피하기 위한 롤링 검증입니다. `--window-months`(in-sample, 기본 12) 구간에서 파라미터 그리드서치로 `total_return_pct`가 가장 높은 조합을 고르고, 그 파라미터를 한 번도 보지 않은 다음 `--step-months`(out-of-sample·롤링 스텝, 기본 6) 구간에 그대로 적용한 뒤 한 스텝씩 밀어가며 반복합니다. 기본 탐색 그리드(16개 조합, `sma_window` 10/20 × `stop_pct` 3/5 × `target_r` 2/3 × `max_hold_days` 60/120)는 `--param-grid`로 JSON 배열을 직접 넘겨 자산군별로 바꿀 수 있습니다(각 원소는 `sma_window`/`stop_pct`/`target_r_multiple`/`max_hold_days` 키를 정확히 가진 객체). 크립토 등 다른 자산군에 그대로 적용했을 때의 실제 검증 사례는 `reports/2026-08-23-backtest-crypto-extension.md`를 참고하세요 — 같은 전략이 자산군을 넘어 일반화되지 않는다는 결론입니다.

**성과의 통계적 유의성** — `run`의 출력에는 `significance`와 `significance_by_month` 블록이 붙고, `walk-forward`에는 윈도우별 `in_sample_selection_check`와 전체 out-of-sample의 `significance`·`significance_by_month`가 붙습니다(기존 출력 키는 그대로이고 키만 추가됩니다). 총수익률이 높아도 "여러 조합 중 운 좋은 것을 골랐다"로 설명될 수 있어서, 거래별 R-멀티플로 다음을 계산합니다.

- **Probabilistic Sharpe Ratio(PSR)** — 진짜 Sharpe가 0보다 클 확률. 표본 크기와 수익 분포의 왜도·첨도(손실이 가끔 크게 나는 정도)를 반영합니다.
- **Deflated Sharpe Ratio(DSR)** — `n_trials`개를 시도해 최고를 골랐다면 엣지가 없어도 나올 법한 Sharpe(기대 최대 Sharpe)를 넘는지 따진 확률. `--n-trials`(MCP는 `n_trials`)에 이 파라미터를 고르기까지 **탐색한 조합 수**를 넘기세요. 기본 1은 "파라미터를 이 데이터를 보기 전에 정했다"는 가정이라, 튜닝했다면 그대로 두면 결과가 낙관적입니다.
- **종합 판정** — `no_evidence`(우연과 구분되지 않음) / `promising`(가능성은 있으나 불충분: 확률 80~95% 또는 거래 30건 미만) / `significant`(95% 이상). 거래가 5건 미만이거나 모든 R이 같으면 `insufficient_data`로 계산하지 않습니다.

해석할 때 알아둘 점: ① 거래 단위 Sharpe는 연환산 Sharpe와 **비교할 수 없습니다**. ② `significance`는 거래들이 서로 독립이라고 가정하므로, 같은 시기에 여러 종목이 함께 움직인 결과에는 확률이 낙관적입니다. `significance_by_month`는 거래를 **청산 월별로 묶어 월 평균 R을 한 관측으로** 다시 검정해 이 가정을 덜어낸 값입니다 — 표본이 월 수로 줄어 더 보수적이므로(월 묶음이 30개 미만이면 `significance`가 높아도 "유의"로 올리지 않음) **두 판정이 갈리면 보수적인 쪽을 보세요**. 묶음 평균은 월별 거래 수로 가중하지 않고, 월 간 독립은 여전히 가정합니다. 다른 기준(분기 등)으로 묶으려면 `assess_clustered`(Python) / `assess --groups`(CLI) / `assess_edge`의 `groups`(MCP)에 라벨을 넘기세요. ③ `n_trials`는 시행이 서로 독립이라는 근사라 파라미터 변형처럼 상관된 시행에는 보수적이고, DSR은 원래 엄격한 기준이라 탈락이 "엣지 없음"의 증명은 아닙니다. ④ `walk-forward`의 `in_sample_selection_check`는 그리드 전체의 Sharpe 산포로 구한 진단일 뿐 out-of-sample 성과의 예측치가 아닙니다. ⑤ **기간을 어디서 자르느냐에 결과가 달라집니다.** `run`·`sweep`은 주어진 기간을 포지션 없이 시작해(이동평균을 채우느라 첫 `sma_window+1`거래일은 진입 불가), 끝까지 열려 있던 포지션을 마지막 종가로 접습니다(거래의 `reason`이 `end_of_data`). `walk-forward`는 in-sample·out-of-sample 윈도우마다 이를 되풀이합니다. 같은 3년을 연도별로 끊을 때와 이어서 돌릴 때 총 R이 14R 차이 났고, 월 단위 판정은 시행 수가 수천이면 자르는 위치에 따라 "유의"에서 "우연과 구분되지 않음"까지 갈렸습니다. `--end`는 배타적이라(`--end 2026-01-01`이면 마지막 봉은 2025-12-31) 종료일 하루 차이로도 총수익률이 달라지니, 결과를 비교할 때는 기간과 종료일을 맞추세요. 실제 적용 결과와 한계는 `reports/2026-12-18-backtest-significance.md`를 참고하세요.

**파라미터 스윕과 시행 수 기록** — 튜닝은 조합 수만큼 "운 좋은 것을 고를 기회"를 늘리므로, 몇 개를 돌렸는지가 다중검정 보정의 핵심 입력인데 임시 스크립트로 돌리면 그 수가 남지 않습니다. `sweep`은 조합 전체(`--param-grid` 명시 목록 또는 `--grid-ranges` 축별 값의 곱, 생략하면 기본 16개)를 한 구간에서 돌려 순위(`total_return_pct` 기준)를 매기고 다음을 출력합니다.

- **`n_trials`와 `record`** — 이번 조합 수에 `--prior-trials`(같은 데이터로 이미 탐색한 수, 누적)를 더한 시행 수와, 그것을 장부에 옮겨 적을 한 줄. 장부는 [`reports/tuning-log.md`](../reports/tuning-log.md)입니다.
- **`best.significance`** — 1위 조합의 Deflated Sharpe. 시행들의 Sharpe 산포를 **실측**해서 "엣지 0인 전략을 이만큼 시도해도 나올 최고 Sharpe"(`benchmark_sharpe`)와 비교합니다. `best.significance_by_month`는 같은 시행 수로 계산한 월 단위 묶음 검정입니다.

주의: 같은 구간에서 고른 파라미터의 성과는 **in-sample**입니다. 선택에 쓰이지 않은 구간(`walk-forward`의 out-of-sample 등)에서 따로 검증하세요. `--grid-ranges`에서 생략한 축은 기본값 하나로 고정되고, 조합은 최대 2,000개(MCP는 64개)입니다. 시세는 티커당 한 번만 조회합니다.

> ⚠️ **`backtest.py`는 AI Trader Team의 4-agent 정성적 판단(`agents/*.md`)을 재현하지 않습니다.** 그 판단은 매번 LLM이 웹검색으로 그 시점의 최신 데이터를 확인하는 구조라, 과거 특정 시점의 시장/뉴스 상황을 재현해서 "그때 이 AI가 어떻게 판단했을지"를 기계적으로 재실행하는 건 불가능합니다(과거 데이터 재현 불가, 매 시점 LLM 재실행 비용도 비현실적). 대신 이 프로젝트가 갖춘 결정론적 규칙(`position-size`/`risk-reward`가 표현하는 방식)만 떼어낸 근사 전략입니다 — 결과를 해석할 때 이 한계를 항상 함께 고려하세요.


## MCP 서버 (`mcp_server.py`)

`mcp_server.py`는 위 계산·조회 도구를 [MCP(Model Context Protocol)](https://modelcontextprotocol.io) 서버로 노출합니다. Claude Code 밖의 클라이언트(Cursor, Codex, Claude Desktop 등)에서도 같은 결정론적 계산을 쓰게 하기 위한 얇은 어댑터입니다. 새 계산 로직은 없고 기존 함수를 그대로 호출하므로, 도구 결과 텍스트는 CLI 출력과 글자 단위로 같습니다.

- **읽기 전용**: 계산과 조회만 노출합니다. 주문·자금 이동·파일 쓰기 기능은 없고(`SECURITY.md`의 범위), 모든 도구에 `readOnlyHint: true`가 붙습니다. 노출 도구 목록은 `tests/test_mcp_server.py`가 고정해 두어, 새 도구를 추가하려면 테스트를 함께 고쳐야 합니다.
- **표준 라이브러리만 사용**: 공식 SDK(`mcp`)는 pydantic·starlette·uvicorn 등 10개 넘는 의존성을 끌고 와 이 폴더의 "외부 의존성 최소화" 규칙과 충돌하므로 stdio JSON-RPC를 직접 구현했습니다. 시세 조회(`quote`·`history`·`portfolio_dashboard`)에 필요한 `yfinance`만 기존과 같은 예외입니다.
- **두 세대 프로토콜 지원**: `initialize` 핸드셰이크를 쓰는 2025-11-25 이하 버전과, 핸드셰이크 없이 요청마다 `_meta`로 버전을 싣고 `server/discover`로 탐색하는 2026-07-28 버전을 모두 받습니다.

### 연결

`pip install -r requirements.txt`(시세 조회에만 필요)를 한 뒤, 클라이언트에 이 파일의 **절대 경로**를 등록합니다.

```bash
claude mcp add ai-trader-team -- python /절대/경로/ai-trader-team/tools/mcp_server.py
codex mcp add ai-trader-team -- python /절대/경로/ai-trader-team/tools/mcp_server.py
```

Claude Desktop·Cursor 등은 설정 JSON에 추가합니다 (Windows는 `C:/경로/...`처럼 슬래시를 쓰면 편합니다):

```json
{
  "mcpServers": {
    "ai-trader-team": {
      "command": "python",
      "args": ["/절대/경로/ai-trader-team/tools/mcp_server.py"]
    }
  }
}
```

연결 없이 직접 확인하려면 메시지를 파이프로 넘겨 봅니다 (서버는 stdin이 닫히면 종료합니다):

```bash
echo '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"position_size","arguments":{"account_size":"10000","risk_pct":"1","entry":"100","stop":"95"}}}' | python tools/mcp_server.py
```

### 노출 도구

| 도구 | 대응 CLI | 비고 |
|---|---|---|
| `cross_validate` | `trading_rigor.py cross-validate` | 출처 2개 이상, 중위수 대비 1% 초과 편차 경고 |
| `position_size` | `trading_rigor.py position-size` | |
| `kelly_criterion` | `trading_rigor.py kelly` | |
| `risk_reward` | `trading_rigor.py risk-reward` | |
| `realized_pnl` | `trading_rigor.py realized-pnl` | |
| `unrealized_pnl` | `trading_rigor.py unrealized-pnl` | |
| `correlation` | `trading_rigor.py correlation` | |
| `assess_edge` | `backtest_stats.py assess` | 거래별 R-멀티플의 통계적 유의성(PSR·DSR) 판정, `n_trials`에 탐색한 조합 수, `groups`로 묶음 라벨을 주면 묶음 단위 검정(`clustered`)도 반환 |
| `portfolio_heat` | `trading_rigor.py portfolio-heat` | `risk_pcts`(직접 입력) 또는 `positions_file`(원장) 중 정확히 하나 |
| `quote` | `market_data.py quote` | 인터넷 필요 |
| `history` | `market_data.py history` | 인터넷 필요 |
| `portfolio_dashboard` | `portfolio_dashboard.py` | 인터넷 필요, `positions_file` 생략 시 `reports/positions.md` |
| `backtest_run` | `backtest.py run` | 인터넷 필요, 티커 최대 30개, 거래 목록은 기본 생략 (아래 설명), `n_trials`로 탐색한 조합 수 전달 |
| `backtest_sweep` | `backtest.py sweep` | 인터넷 필요, 티커 최대 30개, `param_grid` 최대 64개 조합, `prior_trials`로 누적 시행 수 전달 |
| `backtest_walk_forward` | `backtest.py walk-forward` | 인터넷 필요, 티커 최대 30개, `param_grid` 최대 64개 조합 |

사용상 알아둘 점:

- **숫자 인자는 문자열을 권장합니다** (예: `"100.5"`). `Decimal`로 정확히 계산하려는 도구라 소수 정밀도를 지키기 위함이고, 숫자 리터럴도 받습니다. `NaN`/`Infinity`는 거부합니다.
- **`positions_file`은 저장소의 `reports/` 안 `.md` 파일만 허용합니다.** `..`·심볼릭 링크로 밖을 가리키는 경로는 거부하고, 상대 경로는 서버의 작업 디렉터리가 아니라 저장소 루트 기준으로 해석합니다.
- **경고는 오류가 아니라 결과의 `warnings`로 돌려줍니다.** CLI는 경고가 있으면 종료 코드 1을 내지만, MCP에는 종료 코드가 없으므로 `cross_validate`의 편차 경고나 `portfolio_heat`의 한도 초과도 정상 결과(`isError: false`)로 나옵니다. 모델이 `warnings`를 읽고 판단해야 합니다.
- **입력 검증 실패·계산 오류·시세 조회 실패는 `isError: true`로** 원인 메시지와 함께 돌려줘, 모델이 인자를 고쳐 다시 호출할 수 있게 합니다. 알 수 없는 도구 이름 같은 요청 구조 오류만 JSON-RPC 오류입니다. 오류 메시지에 들어간 저장소 절대 경로는 `<repo>`로 가립니다.
- **stdout은 프로토콜 전용입니다.** 도구 실행 중 라이브러리가 stdout에 출력해도 stderr로 돌립니다. 로그는 stderr에서 확인하세요.
- **백테스트 도구의 응답 크기·상한**: 계산은 가볍지만(합성 데이터로 30종목×10년 워크포워드가 약 9초) 티커마다 시세를 조회하므로 티커가 많으면 수십 초 걸릴 수 있고, 서버는 요청을 순차로 처리합니다. 그래서 티커는 30개, `param_grid`는 64개 조합까지만 받습니다. `backtest_run`의 거래 목록은 10종목×4년이 약 450건(약 76KB)이라 **기본으로 생략**하고 `trades_omitted`(생략한 건수)만 돌려줍니다. `include_trades=true`면 청산일 순 앞 200건을 담고, 더 있으면 `trades_truncated: true`입니다 (`n_trades`·승률·총수익률 등 요약은 항상 전체 거래 기준). CLI는 거래 목록을 항상 전부 출력하므로 이 점만 다릅니다.
- **백테스트 한계는 그대로입니다**: 4-agent 정성적 판단을 재현하지 않는 규칙 기반 근사 전략이고, 기본은 무마찰이라 `friction_pct`(예: `"0.1"`)와 함께 쓰는 것을 권합니다. 도구 설명에도 같은 경고가 들어 있습니다.
- 이 서버가 여는 것은 **Tool 계층뿐**입니다. `/trade-team` 같은 4관점 병렬 워크플로우는 Claude Code의 스킬·서브에이전트가 필요합니다.
