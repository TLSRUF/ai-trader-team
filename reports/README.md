# reports/

`/screen`, `/trade-team` 등 스킬을 실제로 실행해서 나온 리서치 산출물을 보관하는 폴더입니다.

## 규칙

- 실제 실행 결과만 이 폴더 루트에 저장한다. 파일명 규칙:
  - `/trade-team` → `<날짜>-<티커>-trade-team.md` (예: `2026-08-22-AAPL-trade-team.md`)
  - `/position-review` → `<날짜>-<티커>-position-review.md`
  - `/post-mortem` → `<날짜>-<티커>-post-mortem.md`
  - `/screen` → `<날짜>-screen.md` (여러 티커를 한 번에 다루므로 티커명 없이 날짜만)
  - 네 스킬 모두 같은 날 재실행 시 해당 파일을 덮어쓴다. `/trade-team`·`/position-review`·`/post-mortem`은 다른 날 재실행하면 별도 파일로 남겨 판단 이력을 보존한다.
- **튜닝·파라미터 스윕 리포트는 탐색한 시행 수를 적고 [`tuning-log.md`](tuning-log.md)를 갱신한다.** 시행 수를 모르면 다중검정 보정(Deflated Sharpe)이 추정에 좌우된다. `tools/backtest.py sweep`이 시행 수와 1위의 유의성을 출력해 준다.
- **가상/예시 문서는 반드시 `reports/examples/`에만 둔다.** 실제 리포트와 섞이지 않게 분리한다.
- 예시 문서는 실제 시장 데이터를 지어내지 않는다 — 가상 티커와 가상 수치만 사용하고, 문서 상단에 "예시 목적, 실제 데이터 아님"을 명시한다. 실제 종목에 대해 만든 값을 사실처럼 적으면 이 프로젝트의 핵심 원칙(모르는 것을 아는 것처럼 채우지 않는다)에 정면으로 위배된다.
- `positions.md`(보유 포지션 원장)는 실제 데이터만 기록한다. 진입 시 행을 추가하고, 청산 시 행을 삭제하지 않고 상태만 갱신한다 (규칙은 해당 파일 참고).
- `watchlist.md`(관심 종목 워치리스트)도 실제 데이터만 기록한다. `/screen`을 인자 없이 호출하면 이 표의 티커 전체가 대상이 된다 (규칙은 해당 파일 참고).

## 현재 내용

| 폴더/파일 | 설명 |
|---|---|
| [`positions.md`](positions.md) | 보유 포지션 원장 — `/position-review`가 최초 테제를, `/post-mortem`이 청산가를 조회할 때 1순위로 참고 |
| [`watchlist.md`](watchlist.md) | 관심 종목 워치리스트 — `/screen` 인자 생략 시 대상 티커 조회 |
| [`examples/screen-example.md`](examples/screen-example.md) | `/screen` 출력 포맷 예시 (가상 데이터) |
| [`examples/trade-team-example.md`](examples/trade-team-example.md) | `/trade-team` 출력 포맷 예시, Gray Zone 판정 포함 (가상 데이터) |
| [`examples/position-review-example.md`](examples/position-review-example.md) | `/position-review` 출력 포맷 예시, trade-team-example.md의 DEMO-A를 이어받은 드리프트 판정 (가상 데이터) |
| [`examples/post-mortem-example.md`](examples/post-mortem-example.md) | `/post-mortem` 출력 포맷 예시, position-review-example.md의 DEMO-A 축소 검토 이후 청산까지 이어지는 회고 (가상 데이터) |
| [`2026-08-23-backtest-comparison.md`](2026-08-23-backtest-comparison.md) | `tools/backtest.py`로 실행한 실제 백테스트 결과와 xbtlin/ai-berkshire 자기보고 수치 비교 (실제 데이터, 한계·주의사항 명시) |
| [`2026-08-23-backtest-crypto-extension.md`](2026-08-23-backtest-crypto-extension.md) | `tools/backtest.py` 크립토 자산군 확장 검증 (실제 데이터) — 같은 전략이 자산군을 넘어 일반화되지 않는다는 결론 |
| [`tuning-log.md`](tuning-log.md) | 백테스트 파라미터 튜닝의 데이터별 누적 시행 수 장부 — 다중검정 보정(`n_trials`)의 입력. `backtest.py sweep`의 `record` 줄을 옮겨 적는다 |
| [`2026-12-18-backtest-significance.md`](2026-12-18-backtest-significance.md) | 성과표가 우연이 아닌지 따진 결과(Probabilistic·Deflated Sharpe, 월 단위 묶음 검정 포함) — 2022년은 우연과 구분되지 않는다는 불리한 결과 포함 (실제 데이터) |
| [`2026-12-29-holdout-2026.md`](2026-12-29-holdout-2026.md) | 튜닝에 쓰이지 않은 2026년에 기본값을 고정해 돌린 홀드아웃 검증 — 우연과 구분되지 않았고 지수 대비 부호는 계산 방식에 따라 갈린다는 불리한 결과 포함 (실제 데이터, 연말 전 수치) |
| [`2026-12-29-bear-markets.md`](2026-12-29-bear-markets.md) | 2022년 이전 하락장 17곳 검토와 지수 레짐 필터 검증 — 기본 전략은 하락장에서 약하고, 단순 필터 3종은 사전에 정한 채택 규칙을 통과하지 못한 부정적 결과 포함 (실제 데이터) |
| [`forward-test.md`](forward-test.md) | 기본값을 고정하고 2026-12-30 종가부터 앞으로 쌓이는 데이터로만 판정하는 포워드 테스트 — 동결 사항·정식 평가 시점·판정 기준을 결과를 보기 전에 등록하고 점검 기록을 추가만 하는 파일 (종이 위의 검증, 실제 주문·포지션 없음) |
| [`2026-08-23-screen.md`](2026-08-23-screen.md) | `/screen` 실제 실행 결과 |
| [`2026-08-23-AVGO-trade-team.md`](2026-08-23-AVGO-trade-team.md) | `/trade-team AVGO` 실제 실행 결과 |
| [`2026-08-23-PLTR-trade-team.md`](2026-08-23-PLTR-trade-team.md) | `/trade-team PLTR` 실제 실행 결과 |
| [`2026-08-23-ASML-trade-team.md`](2026-08-23-ASML-trade-team.md) | `/trade-team ASML` 실제 실행 결과 |
