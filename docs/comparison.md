# 비슷한 프로젝트와 비교

Claude Code용 투자/트레이딩 스킬·프레임워크는 이미 여러 개 있습니다. 이 문서는 그중 대표적인
것들과 이 저장소가 실제로 어떻게 다른지(그리고 어떻게 안 다른지) 정리합니다. 조사는 각
저장소의 공개 README·코드를 직접 읽고 작성했으며, 확인 못한 내부 구현은 "불명확"으로
남겨둡니다 — 확인 안 된 걸 우리가 더 낫다는 근거로 쓰지 않습니다.

## 요약 표

| 프로젝트 | 스타 | 플랫폼 | 핵심 설계 | 백테스트·검증 | 결정론적 계산 계층 | 실적 공개 |
|---|---|---|---|---|---|---|
| **AI Trader Team** (이 저장소) | 3 | Claude Code | 4관점(추세·매크로·리스크·수급) 병렬 논쟁, 절충 없이 Gray Zone 명시 + 수렴했을 때만 집계 역방향 검증 | ✅ 규칙 기반 근사 백테스트(walk-forward·파라미터 스윕), 연도별 수치와 통계적 유의성 점검(PSR·DSR)·튜닝 시행 수 장부 공개 | ✅ `Decimal` 기반 `tools/trading_rigor.py`·`tools/backtest.py`(통계 검정은 표준 라이브러리 float), 읽기 전용 MCP 서버 | ❌ (실거래 없음, 백테스트만) |
| [xbtlin/ai-berkshire](https://github.com/xbtlin/ai-berkshire) | 17,577 | Claude Code / Codex | 가치투자 4대가(버핏·멍거·돤융핑·리루) 관점 대립형 멀티에이전트 | 미구현 — README 자체에 "히스토리컬 백테스트: AI연구 vs 실제 주가"가 체크 안 된 로드맵 항목으로 남아있음 | ✅ `Decimal` 기반, `tools/financial_rigor.py` | ✅ 실계좌 스크린샷 공개 (2024 +69.29%, 2025 +66.38%, 자체 공개 수치) |
| [tradermonty/claude-trading-skills](https://github.com/tradermonty/claude-trading-skills) | 11,350 | Claude Code (Claude Skills) | 개인 투자자용 툴킷. 투자·재량 트레이딩과 퀀트·전략 연구 두 축. 워크플로우 매니페스트로 스킬을 조합 | ✅ 연구 파이프라인(`backtest-expert`·`manifoldbt-backtester`), 사후 감사(`trading-strategy-auditor`: 일별 시계열에서 지표 재계산·부트스트랩 구간·통제군 비교·시행 수를 알면 Deflated Sharpe), 시행·홀드아웃 접근 기록(`strategy-research-journal`). README·SKILL.md 기준, 실행해 보지 않음 | 스킬마다 `local_calculation` 표기, 감사 스킬이 시계열에서 지표 재계산. `Decimal` 사용 여부는 확인하지 못함 | ❌ (자동매매·시그널 서비스 아님을 명시) |
| [himself65/finance-skills](https://github.com/himself65/finance-skills) | 3,756 | Claude Code/Codex/Cursor 등 범용 | 밸류에이션·소셜리더 등 개별 스킬 라이브러리. 여러 관점이 논쟁하는 구조 아님 | 명시 없음 | 명시 없음 | ❌ |
| [quant-sentiment-ai/claude-equity-research](https://github.com/quant-sentiment-ai/claude-equity-research) | 783 | Claude Code (Plugin) | 단일 에이전트가 골드만삭스 스타일 buy/sell/hold 리포트 하나로 종합 | ❌ | ❌ | ❌ |
| [RKiding/Awesome-finance-skills](https://github.com/RKiding/Awesome-finance-skills) | 3,170 | Claude Code 등 | 뉴스·시그널·리포팅 등 스킬 모음집. 프레임워크보다 라이브러리에 가까움. 최근 푸시 2026-03-29 | 명시 없음 | 명시 없음 | ❌ |

(스타 수와 최근 푸시는 2026-12-29 기준. 시간이 지나면 바뀝니다. 이전 판의 2026-09-20 기준에서
`tradermonty/claude-trading-skills`는 2,865 → 11,350, `xbtlin/ai-berkshire`는 16,460 → 17,577로 늘었습니다.)

## 우리가 실제로 다른 지점

**1. 절충하지 않는 것 자체를 구조화했다.** `/trade-team`은 4개 관점(`agents/*.md`)의 점수·태그가
갈리면 그 즉시 **Gray Zone**으로 확정하고, 잠정 판정이 이미 수렴했을 때만 그 위에 "집계
역방향 검증"(4개 보고서의 반증을 합쳐 새로운 복합 리스크가 있는지 재확인)을 한 번 더
거칩니다. `xbtlin/ai-berkshire`도 "4대가 관점 대립"을 명시적으로 표방하지만, 공개된 README만으로는
최종적으로 하나의 매수/보류/매도 판단에 항상 수렴하는지, 우리처럼 "판정 자체를 갈라놓는" 결과를
허용하는지 확인할 수 없었습니다 — 이 부분은 단정하지 않습니다.

**2. 백테스트·검증은 더 이상 우리만의 영역이 아닙니다.** 2026-09-20 판에는 "백테스트를 실제로
구현·공개한 곳은 우리뿐"이라고 적었지만, 2026-12-29에 다시 확인해 보니 사실이 아니게 됐습니다.
`tradermonty/claude-trading-skills`가 백테스트 실행(`backtest-expert`·`manifoldbt-backtester`),
완료된 백테스트의 사후 감사(`trading-strategy-auditor` — 일별 시계열에서 지표를 다시 계산하고,
짝지은 정상 부트스트랩 구간·노출 통제군 비교·스트레스 구간을 보며, 시행 수를 알면 Deflated
Sharpe까지 계산), 시행과 홀드아웃 접근의 기록(`strategy-research-journal`)을 갖췄습니다.
**검증 항목의 폭은 그쪽이 우리보다 넓습니다** (README·SKILL.md를 읽은 결과이고 실제로 실행해
보지는 않았습니다).

우리가 가진 것은 이렇습니다. `tools/backtest.py`의 규칙 기반 근사 전략(이동평균 돌파 + 고정%
손절)과 그 위의 walk-forward·파라미터 스윕, `tools/backtest_stats.py`의 PSR·DSR과 월 단위 묶음
검정, 튜닝 시행 수 장부(`reports/tuning-log.md`)입니다. 통계·시뮬레이션은 표준 라이브러리만
쓰고(시세 조회만 yfinance), `run`의 출력에 유의성 판정이 바로 붙습니다. 그리고 2022–2025년
S&P500 대비 연도별 수치와 함께 **불리한 결과까지 `reports/`에 그대로 공개**합니다 — 튜닝에 쓰이지
않은 2022년은 우연과 구분되지 않았고, 월 단위 판정은 표본을 자르는 위치에 따라 갈렸습니다
(`reports/2026-12-18-backtest-significance.md`). 다만 이건 **LLM의 정성적 판단을 재현하지 않는**,
규칙화 가능한 부분만 뗀 백테스트라는 한계가 README·`docs/architecture.md`에 명시돼 있습니다 —
4-agent 판단 자체의 과거 성과를 보장하지 않습니다.

**3. 결정론적 계산 계층은 세 곳이 각자 방식으로 갖췄습니다.** 우리와 `ai-berkshire`는
`Decimal` 기반 계산 스크립트(우리는 `tools/trading_rigor.py`, 그쪽은 `tools/financial_rigor.py`)로
LLM이 암산하지 않게 설계했습니다. 이건 우연이 아니라, 이 저장소의 3계층(Skill/Agent/Tool) 설계
자체가 `ai-berkshire`를 벤치마킹해서 나온 결과입니다(`docs/architecture.md` 참고).
`tradermonty/claude-trading-skills`도 스킬마다 `local_calculation`을 표기하고 감사 스킬이
입력 시계열에서 지표를 다시 계산합니다(`Decimal` 사용 여부는 확인하지 못했습니다). 나머지
세 프로젝트는 README에서 이런 분리를 찾지 못했습니다(2026-12-29 키워드 검색 기준).

**4. 계산·조회 도구를 읽기 전용 MCP 서버로 노출합니다.** `tools/mcp_server.py`가 표준
라이브러리만으로 stdio MCP 서버를 구현해, 계산·조회·백테스트 15개 도구를 노출합니다(모두
`readOnlyHint`, 주문 실행·자금 이동 없음). 같은 계산을 Claude Code 밖의 MCP 클라이언트에서도
쓸 수 있습니다. 비교 대상 중 **자체 MCP 서버를 제공하는 곳은 확인하지 못했습니다** —
`tradermonty`는 서드파티 Alpaca MCP 서버 연동을 안내하고(코드 검색에서 자체 서버는 찾지 못함),
`himself65`는 Fintel의 공식 MCP 서버를 쓰는 데이터 스킬이 있고, `ai-berkshire`는 MCP 기반 데이터
접속이 로드맵의 미체크 항목입니다. 코드 검색은 색인 범위에 한계가 있어 "없다"는 단정이
아닙니다. 또 MCP 서버가 있다는 것은 범위나 품질이 낫다는 뜻이 아닙니다.

## 우리가 밀리는 지점 (숨기지 않습니다)

**`xbtlin/ai-berkshire`는 실계좌 스크린샷을 공개합니다.** 백테스트보다 훨씬 강한 신뢰
신호입니다. 우리는 이 길을 의도적으로 가지 않습니다 — `SECURITY.md`에 명시된 대로 이
프로젝트는 실거래 API 키를 다루지 않고 자금 이동·주문 실행 기능이 없습니다. 이건
트레이드오프이지 우리가 더 우월하다는 뜻이 아닙니다: 실계좌 실적은 (검증 가능하다면) 더
강력한 증거이고, 백테스트는 재현 가능하지만 실제 자금의 심리적·집행 리스크를 반영하지
못합니다.

**검증의 깊이는 `tradermonty`가 앞섭니다.** 그쪽 감사 스킬은 부트스트랩 신뢰구간과 노출을
맞춘 통제군과의 비교를, 저널 스킬은 홀드아웃을 몇 번 봤는지의 추적을 다룹니다. 우리는 PSR·DSR과
월 단위 묶음 검정까지이고, **시행 수 장부는 사람이 손으로 옮겨 적는 방식**입니다(도구가 장부에 쓰지
않는 것은 읽기 전용 원칙 때문이지만, 결과적으로 기록이 누락될 수 있습니다). 홀드아웃 접근을
추적하는 기능은 없습니다.

**규모도 다릅니다.** `xbtlin/ai-berkshire`(1.8만 스타), `tradermonty/claude-trading-skills`
(1.1만), `himself65/finance-skills`(3.8천), `RKiding/Awesome-finance-skills`(3.2천) 모두 이
저장소(3스타)보다 훨씬 크고 오래 검증된 프로젝트입니다. 이 문서는 "우리가 더 크다"는
주장이 아니라 "설계가 어떻게 다른가"에 대한 것입니다.

## 참고하지 않은 것

[NoFxAiOS/nofx](https://github.com/NoFxAiOS/nofx)(1.3만 스타)는 표에서 뺐습니다 — Claude
Code 스킬이 아니라 실거래소 9곳에 실제 API 키로 자동매매 주문을 내는 독립 트레이딩
터미널이라, 비교 대상이 아니라 범주 자체가 다릅니다. `SECURITY.md`가 명시한 이 프로젝트의
범위(실거래 없음)와 정반대이기 때문에 기능을 참고하지 않았고, README 프레젠테이션(배너·데모
이미지) 스타일만 별도로 참고했습니다.

## 방법론

**2026-09-20 (최초 작성)**: 각 프로젝트의 GitHub API 메타데이터(스타·최신 커밋)와 공개 README를
직접 읽고 작성했습니다.

**2026-12-29 (갱신)**: 스타 수와 최근 푸시를 다시 조회했고, 5개 저장소의 README에서 백테스트·
MCP·결정론적 계산·다중검정 관련 키워드를 다시 검색했습니다. 변화가 확인된
`tradermonty/claude-trading-skills`는 README의 스킬 목록과 `trading-strategy-auditor`·
`strategy-research-journal`의 SKILL.md까지 읽었습니다. **표의 나머지 서술(핵심 설계·실적 공개 등)은
9월 조사를 그대로 두었고 이번에 다시 확인하지 않았습니다.**

비공개 코드나 실제 사용 경험은 반영하지 못했습니다. 다른 저장소의 스킬을 실행해 본 것은
아닙니다. 오류나 오래된 정보를 발견하면 [이슈](https://github.com/TLSRUF/ai-trader-team/issues)로
알려주세요.
