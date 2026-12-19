#!/usr/bin/env python3
"""backtest_stats.py — 백테스트 성과가 "우연이 아닌가"를 따지는 통계적 유의성 도구.

`backtest.py`가 내는 총수익률만으로는 그 수익이 실력인지 운인지 알 수 없다. 특히 여러 파라미터
조합 중 가장 좋은 것을 골랐다면(다중검정 문제), 아무 엣지가 없는 전략들 사이에서도 최고 성과는
꽤 좋아 보인다. 이 모듈은 그 효과를 계산해서 보여 준다.

- **Probabilistic Sharpe Ratio (PSR)** — 관측된 Sharpe가 표본 크기·왜도·첨도를 감안했을 때
  진짜 Sharpe가 벤치마크(기본 0)보다 클 확률. (Bailey & López de Prado, 2012,
  "The Sharpe Ratio Efficient Frontier", Journal of Risk 15(2))
- **Deflated Sharpe Ratio (DSR)** — 같은 확률이되, 벤치마크를 "엣지가 전혀 없는 전략 N개 중
  최고 Sharpe의 기대값"으로 올려서 N개를 시도한 사실을 반영. (Bailey & López de Prado, 2014,
  "The Deflated Sharpe Ratio", Journal of Portfolio Management 40(5))
- **최소 트랙레코드 길이** — 95% 신뢰로 "엣지 있음"이라 말하려면 필요한 거래 수.

표준 라이브러리만 사용한다 (`statistics.NormalDist`, `math`). 금액 계산이 아니라 통계량이라
`Decimal`이 아닌 float로 계산하고, 출력은 문자열로 반올림한다.

⚠️ 해석상 한계 (결과의 `notes`에도 항상 실린다):
- 입력은 **거래 단위 R-멀티플**이다. 여기서 말하는 Sharpe는 `평균 R / R의 표준편차`(거래 한 건당)이며
  연환산 Sharpe와 비교할 수 없다.
- 거래들이 서로 독립이라고 가정한다. 동시 보유·같은 장세에서 나온 거래는 상관돼 있어 실제 유효
  표본은 더 작을 수 있다 — 즉 아래 확률은 낙관적일 수 있다. 이를 덜어내려면 `assess_clustered`로
  거래를 시기별(예: 청산 월)로 묶어 묶음 평균 R을 한 관측으로 다시 검정한다. 표본이 묶음 수로 줄어
  더 보수적이다. `backtest.py`는 이 결과를 `significance_by_month`로 함께 내놓는다.
- `n_trials`는 서로 독립인 시행을 가정한 근사다. 파라미터 변형처럼 서로 상관된 시행에서는 실제
  유효 시행 수가 더 적으므로 보정이 보수적(과하게 깎는 쪽)이다.
- 통계적 유의성은 전략이 앞으로도 통한다는 보증이 아니다 (국면 변화·체결 비용·미래 참조 편향은 보지 못한다).

CLI 사용 예:
    python tools/backtest_stats.py assess --r-multiples '[1.5, -1, 3, -1, -1, 3, 0.4, -1, 3, 2.1]'

    # 파라미터를 16개 조합 탐색해서 고른 결과라면
    python tools/backtest_stats.py assess --r-multiples '[...]' --n-trials 16

    # 거래별 묶음 라벨(청산 월 등)을 같이 주면 묶음 단위 검정(clustered)도 함께 낸다
    python tools/backtest_stats.py assess --r-multiples '[1, -1, 2, 3, -1, 2]' \\
        --groups '["2024-01", "2024-01", "2024-02", "2024-02", "2024-03", "2024-03"]'
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from decimal import DecimalException
from typing import NamedTuple

from cli_utils import force_utf8_stdio
from trading_rigor import exact

EULER_MASCHERONI = 0.5772156649015329

# 표본이 이보다 작으면 왜도·첨도·분산 추정 자체가 불안정해 통계량을 내지 않는다.
MIN_TRADES = 5
# 판정 기준. PSR/DSR은 "진짜 Sharpe가 벤치마크보다 클 확률"(단측 신뢰수준)이다.
SIGNIFICANT_PROB = 0.95
PROMISING_PROB = 0.80
# 거래가 이보다 적으면 확률이 높게 나와도 "유의"까지는 올리지 않는다.
ENOUGH_TRADES = 30

_VERDICT_LABELS = {
    "no_evidence": "우연과 구분되지 않음",
    "promising": "가능성은 있으나 불충분",
    "significant": "우연일 가능성이 낮음",
}


def _normal() -> statistics.NormalDist:
    return statistics.NormalDist()


def validate_n_trials(n_trials) -> int:
    """`n_trials`가 1 이상의 정수인지 확인한다 (불리언 거부). 호출자가 시세 조회 전에 미리 걸러내는 용도로도 쓴다."""
    if isinstance(n_trials, bool) or not isinstance(n_trials, int) or n_trials < 1:
        raise ValueError("n_trials는 1 이상의 정수여야 합니다.")
    return n_trials


def validate_extra_trials(extra_trials) -> int:
    """`extra_trials`(Sharpe 기록이 없는 이전 시행 수)가 0 이상의 정수인지 확인한다 (불리언 거부)."""
    if isinstance(extra_trials, bool) or not isinstance(extra_trials, int) or extra_trials < 0:
        raise ValueError("extra_trials는 0 이상의 정수여야 합니다.")
    return extra_trials


def sample_moments(values: list[float]) -> dict:
    """평균, 표준편차(n-1), 왜도, 첨도(정규분포=3)를 계산한다.

    표준편차는 불편추정(n-1)이고, 왜도·첨도는 표본 적률 `m3/m2^1.5`, `m4/m2^2`(편향 있는 표본
    추정, scipy 기본값과 같다)다. 모든 값이 같아 분산이 0이면 `ValueError`.
    """
    n = len(values)
    if n < 2:
        raise ValueError("적률을 계산하려면 최소 2개의 값이 필요합니다.")
    mean = math.fsum(values) / n
    # "모든 값이 같다"는 분산(m2)이 아니라 값의 퍼짐으로 판정한다. 같은 값 5개(예: 전부 1.99R)도 부동소수점
    # 평균이 그 값과 미세하게 달라 m2가 0 대신 1e-32 같은 찌꺼기로 남고, 그러면 Sharpe가 1e15 같은 쓰레기
    # 값이 된다. 백테스트에서는 전 거래가 목표가에 닿는 경우처럼 R이 똑같이 나오는 일이 흔하다.
    if max(values) - min(values) <= 1e-12 * max(1.0, abs(mean)):
        raise ValueError("모든 값이 같아 분산이 0이라 통계량을 계산할 수 없습니다.")
    m2 = sum((v - mean) ** 2 for v in values) / n
    if m2 <= 0:  # pragma: no cover - 위 퍼짐 검사를 통과했다면 일어나지 않는 이중 안전장치
        raise ValueError("모든 값이 같아 분산이 0이라 통계량을 계산할 수 없습니다.")
    m3 = sum((v - mean) ** 3 for v in values) / n
    m4 = sum((v - mean) ** 4 for v in values) / n
    return {
        "n": n,
        "mean": mean,
        "std": math.sqrt(m2 * n / (n - 1)),
        "skew": m3 / m2**1.5,
        "kurtosis": m4 / m2**2,
    }


def trade_sharpe(values: list[float]) -> float:
    """거래 단위 Sharpe(`평균 / 표준편차`). 계산할 수 없으면(거래 부족·분산 0) 0.0 — 엣지 없음으로 본다."""
    try:
        moments = sample_moments(values)
    except ValueError:
        return 0.0
    return moments["mean"] / moments["std"]


def _variance_factor(sr: float, skew: float, kurtosis: float) -> float:
    """Sharpe 추정량 분산의 비정규 보정항 `1 - γ3·SR + (γ4-1)/4·SR²`."""
    factor = 1 - skew * sr + (kurtosis - 1) / 4 * sr**2
    if factor <= 0:
        raise ValueError("왜도·첨도 조합이 비정상적이라 Sharpe 분산을 추정할 수 없습니다.")
    return factor


def probabilistic_sharpe_ratio(sr: float, n_obs: int, skew: float = 0.0, kurtosis: float = 3.0, sr_benchmark: float = 0.0) -> float:
    """진짜 Sharpe가 `sr_benchmark`보다 클 확률 (Bailey & López de Prado, 2012).

    PSR = Φ( (SR - SR*) · √(T-1) / √(1 - γ3·SR + (γ4-1)/4·SR²) )

    Args:
        sr: 표본 Sharpe(관측 주기 그대로, 연환산 아님).
        n_obs: 관측 수 T.
        skew, kurtosis: 수익률의 왜도·첨도(정규분포는 0, 3).
        sr_benchmark: 비교 기준 Sharpe SR*. 기본 0("엣지가 있는가").
    """
    if n_obs < 2:
        raise ValueError("관측 수는 2 이상이어야 합니다.")
    z = (sr - sr_benchmark) * math.sqrt(n_obs - 1) / math.sqrt(_variance_factor(sr, skew, kurtosis))
    return _normal().cdf(z)


def expected_max_sharpe(n_trials: int, sr_std: float) -> float:
    """아무 엣지가 없는 전략 `n_trials`개 중 최고 Sharpe의 기대값 (Bailey & López de Prado, 2014).

    E[max] ≈ σ_SR · ( (1-γ)·Φ⁻¹(1 - 1/N) + γ·Φ⁻¹(1 - 1/(N·e)) )   (γ: 오일러-마스케로니 상수)

    `n_trials=1`이면 0이다 (고를 것이 없으니 부풀림이 없다). `sr_std`는 시행들 Sharpe 추정치의
    표준편차다.
    """
    validate_n_trials(n_trials)
    if sr_std < 0:
        raise ValueError("sr_std는 음수일 수 없습니다.")
    if n_trials == 1:
        return 0.0
    nd = _normal()
    return sr_std * ((1 - EULER_MASCHERONI) * nd.inv_cdf(1 - 1 / n_trials) + EULER_MASCHERONI * nd.inv_cdf(1 - 1 / (n_trials * math.e)))


def deflated_sharpe_ratio(sr: float, n_obs: int, skew: float, kurtosis: float, n_trials: int, sr_std: float) -> float:
    """다중검정을 반영한 PSR — 벤치마크를 `expected_max_sharpe(n_trials, sr_std)`로 올린다 (2014).

    `n_trials=1`이면 `probabilistic_sharpe_ratio(..., sr_benchmark=0)`과 같다.
    """
    return probabilistic_sharpe_ratio(sr, n_obs, skew, kurtosis, expected_max_sharpe(n_trials, sr_std))


def min_track_record_length(sr: float, skew: float = 0.0, kurtosis: float = 3.0, sr_benchmark: float = 0.0, confidence: float = SIGNIFICANT_PROB) -> int | None:
    """PSR이 `confidence`에 도달하기 위해 필요한 최소 관측 수(거래 수). Sharpe가 벤치마크 이하면 None.

    MinTRL = 1 + (1 - γ3·SR + (γ4-1)/4·SR²) · (Φ⁻¹(confidence) / (SR - SR*))²
    """
    if not 0 < confidence < 1:
        raise ValueError("confidence는 0과 1 사이여야 합니다.")
    if sr <= sr_benchmark:
        return None
    z = _normal().inv_cdf(confidence)
    return math.ceil(1 + _variance_factor(sr, skew, kurtosis) * (z / (sr - sr_benchmark)) ** 2)


class _Unit(NamedTuple):
    """판정 문구에 쓰는 관측 단위 — 거래 단위 검정과 묶음 단위 검정이 같은 코어를 공유한다."""

    subject: str  # "거래가" / "묶음이"
    count: str  # "건" / "개"
    all_same: str  # "모든 거래의 R이" / "모든 묶음의 평균 R이"
    min_key: str  # 출력 키: 필요한 최소 관측 수


_TRADE_UNIT = _Unit("거래가", "건", "모든 거래의 R이", "min_trades_for_95pct")
_GROUP_UNIT = _Unit("묶음이", "개", "모든 묶음의 평균 R이", "min_groups_for_95pct")


def _fmt(value: float, digits: int = 4) -> str:
    return f"{value:.{digits}f}"


def _require_array(values, label: str, what: str):
    """순서가 있는 배열만 받는다. 문자열·딕셔너리·집합은 순회는 되지만 값이 아니라 키를 돌거나 순서가 없어서, 조용히 잘못된 입력을 받지 않게 막는다."""
    if isinstance(values, (str, bytes, dict, set, frozenset)) or not hasattr(values, "__iter__"):
        raise ValueError(f"{label}는 {what} 배열이어야 합니다.")
    return values


def _to_floats(values, label: str) -> list[float]:
    _require_array(values, label, "숫자")
    out: list[float] = []
    for v in values:
        d = exact(v)  # 숫자가 아니면 명확한 ValueError
        if not d.is_finite():
            raise ValueError(f"{label}에 NaN/Infinity가 있습니다.")
        out.append(float(d))
    return out


def assess_r_multiples(r_multiples, n_trials: int = 1, trial_sharpes=None, extra_trials: int = 0) -> dict:
    """거래별 R-멀티플로 "이 성과가 우연이 아닌가"를 판정한다.

    Args:
        r_multiples: 거래별 R-멀티플 배열 (예: `backtest.py`의 `trades[].r_multiple`).
        n_trials: 이 결과를 고르기까지 시도한(탐색한) 독립 전략/파라미터 조합 수. 1이면 "파라미터를
            이 데이터를 보기 전에 정했다"는 가정이다.
        trial_sharpes: 시행들 각각의 거래 단위 Sharpe 배열 — 주면 `n_trials`는 그 길이로 정해지고,
            시행 간 Sharpe 산포를 이 값에서 직접 추정한다(walk-forward의 그리드 탐색처럼 실제 시행
            결과를 알 때). 생략하면 "모든 시행이 엣지 0"인 귀무가설 하에서의 표준오차 `1/√(T-1)`을
            산포로 가정한다.
        extra_trials: `trial_sharpes`와 함께만 쓴다. 이번에 Sharpe를 기록한 시행 외에, 같은 데이터로 이미
            탐색했지만 Sharpe가 남아 있지 않은 이전 시행 수(누적 탐색). 시행 수는 `len(trial_sharpes) +
            extra_trials`가 되고, 이전 시행도 이번 그리드와 같은 산포를 가진다고 가정한다.

    Returns:
        거래가 `MIN_TRADES` 미만이거나 분산이 0이면 `status: "insufficient_data"`. 그 외에는
        `status: "ok"`와 함께 mean_r, sharpe_per_trade, t_stat, 왜도·첨도, 벤치마크 Sharpe,
        psr_vs_zero, deflated_probability(DSR), min_trades_for_95pct, verdict, reasons, notes.
    """
    values = _to_floats(r_multiples, "r_multiples")
    if trial_sharpes is not None:
        sharpes = _to_floats(trial_sharpes, "trial_sharpes")
        if not sharpes:
            raise ValueError("trial_sharpes는 비어 있을 수 없습니다.")
        validate_extra_trials(extra_trials)
        n_trials = len(sharpes) + extra_trials
    else:
        sharpes = None
        if extra_trials != 0:
            raise ValueError("extra_trials는 trial_sharpes와 함께만 쓸 수 있습니다 (시행 수만 알면 n_trials에 합계를 넘기세요).")
        validate_n_trials(n_trials)

    notes = [
        "거래 단위 Sharpe입니다 (평균 R ÷ R의 표준편차) — 연환산 Sharpe와 비교할 수 없습니다.",
        "거래들이 서로 독립이라고 가정합니다. 동시 보유·같은 장세의 거래는 상관돼 있어 실제 유효 표본은 더 작을 수 있고, 그만큼 아래 확률은 낙관적입니다. "
        "독립 가정을 덜어낸 값은 assess_clustered(백테스트 결과의 significance_by_month)를 함께 보세요.",
    ]
    return _assess(values, n_trials, sharpes, _TRADE_UNIT, notes, extra_trials=extra_trials)


def _assess(
    values: list[float], n_trials: int, sharpes: list[float] | None, unit: _Unit, notes: list[str], extra_trials: int = 0
) -> dict:
    """검증된 관측값 배열을 판정하는 코어. `notes`에는 단위별 설명을 담아 오고, 시행 수 관련 설명은 여기서 덧붙인다."""
    if n_trials == 1:
        notes.append(
            "n_trials=1은 파라미터를 이 데이터를 보기 전에 정했다는 가정입니다. 파라미터를 탐색·튜닝했다면 시도한 조합 수를 n_trials로 넘기세요."
        )
    else:
        notes.append(
            "n_trials는 서로 독립인 시행을 가정한 근사입니다. 파라미터 변형처럼 상관된 시행에서는 유효 시행 수가 더 적어 보정이 보수적이며, "
            "Deflated Sharpe는 원래 엄격한 기준이라 진짜 엣지가 있어도 통과하기 어렵습니다 — 탈락이 '엣지 없음'의 증명은 아닙니다."
        )

    n = len(values)
    if n < MIN_TRADES:
        return {
            "status": "insufficient_data",
            "n_trades": n,
            "n_trials": n_trials,
            "reason": f"{unit.subject} {MIN_TRADES}{unit.count} 미만이라 통계량을 계산하지 않습니다.",
            "notes": notes,
        }
    try:
        m = sample_moments(values)
    except ValueError:
        return {
            "status": "insufficient_data",
            "n_trades": n,
            "n_trials": n_trials,
            "reason": f"{unit.all_same} 같아 분산이 0이라 통계량을 계산할 수 없습니다.",
            "notes": notes,
        }

    sr = m["mean"] / m["std"]
    if sharpes is not None and len(sharpes) < 2 and extra_trials > 0:
        # 실측 시행이 1개뿐이라 산포를 알 수 없다. 0으로 두면 이전 시행이 있어도 보정이 사라지므로 귀무가설 기준으로 대신한다.
        sr_std = 1 / math.sqrt(n - 1)
        sr_std_basis = f"귀무가설 하 표준오차 1/√(T-1) (가정) — Sharpe를 실측한 시행이 {len(sharpes)}개뿐이라 산포를 알 수 없음"
    elif sharpes is not None:
        sr_std = statistics.stdev(sharpes) if len(sharpes) >= 2 else 0.0
        sr_std_basis = "시행들의 Sharpe 표준편차 (실측)"
        if extra_trials > 0:
            sr_std_basis += f" — Sharpe 기록이 없는 이전 시행 {extra_trials}개도 같은 산포로 가정"
    else:
        sr_std = 1 / math.sqrt(n - 1)
        sr_std_basis = "귀무가설 하 표준오차 1/√(T-1) (가정)"

    benchmark = expected_max_sharpe(n_trials, sr_std)
    try:
        psr0 = probabilistic_sharpe_ratio(sr, n, m["skew"], m["kurtosis"])
        dsr = probabilistic_sharpe_ratio(sr, n, m["skew"], m["kurtosis"], benchmark)
        min_trades = min_track_record_length(sr, m["skew"], m["kurtosis"], benchmark)
    except ValueError:
        # 값이 거의 두 가지뿐인 분포 등에서 Sharpe 분산 추정식이 퇴화할 수 있다. 통계 블록 하나 때문에 백테스트
        # 전체가 죽지 않도록 "계산 불가"로 표시하고 이유를 남긴다.
        return {
            "status": "insufficient_data",
            "n_trades": n,
            "n_trials": n_trials,
            "reason": "거래 분포가 퇴화(거의 두 값뿐)해 Sharpe의 표준오차를 추정할 수 없습니다.",
            "notes": notes,
        }
    t_stat = m["mean"] / (m["std"] / math.sqrt(n))

    reasons: list[str] = []
    if sr <= 0:
        verdict = "no_evidence"
        reasons.append("평균 R이 0 이하입니다.")
    elif dsr < PROMISING_PROB:
        verdict = "no_evidence"
        reasons.append(f"우연이 아닐 확률이 {_fmt(dsr * 100, 1)}%로 {PROMISING_PROB * 100:.0f}%에 못 미칩니다.")
    elif dsr < SIGNIFICANT_PROB:
        verdict = "promising"
        reasons.append(f"우연이 아닐 확률 {_fmt(dsr * 100, 1)}%는 {SIGNIFICANT_PROB * 100:.0f}%에 못 미칩니다.")
    elif n < ENOUGH_TRADES:
        verdict = "promising"
        reasons.append(f"확률은 높지만 {unit.subject} {n}{unit.count}뿐이라(권장 {ENOUGH_TRADES}{unit.count} 이상) '유의'로 올리지 않습니다.")
    else:
        verdict = "significant"
        reasons.append(f"우연이 아닐 확률이 {_fmt(dsr * 100, 1)}%입니다.")
    if n_trials > 1 and psr0 >= SIGNIFICANT_PROB > dsr:
        reasons.append(f"{n_trials}개 시행 중 최고를 고른 효과를 빼면 보정 전({_fmt(psr0 * 100, 1)}%)보다 확률이 크게 떨어집니다.")

    return {
        "status": "ok",
        "n_trades": n,
        "mean_r": _fmt(m["mean"], 3),
        "std_r": _fmt(m["std"], 3),
        "sharpe_per_trade": _fmt(sr, 3),
        "t_stat": _fmt(t_stat, 2),
        "skewness": _fmt(m["skew"], 2),
        "kurtosis": _fmt(m["kurtosis"], 2),
        "n_trials": n_trials,
        "trial_sharpe_std_basis": sr_std_basis,
        "benchmark_sharpe": _fmt(benchmark, 3),
        "psr_vs_zero": _fmt(psr0),
        "deflated_probability": _fmt(dsr),
        unit.min_key: min_trades,
        "verdict": verdict,
        "verdict_label": _VERDICT_LABELS[verdict],
        "reasons": reasons,
        "notes": notes,
    }


def _clean_groups(groups, n_expected: int) -> list[str]:
    _require_array(groups, "groups", "라벨")
    labels: list[str] = []
    for i, g in enumerate(groups):
        if isinstance(g, bool) or g is None or isinstance(g, (list, dict)):
            raise ValueError(f"groups[{i}]는 문자열 또는 숫자 라벨이어야 합니다.")
        label = str(g).strip()
        if not label:
            raise ValueError(f"groups[{i}]가 비어 있습니다.")
        labels.append(label)
    if len(labels) != n_expected:
        raise ValueError(f"groups는 r_multiples와 길이가 같아야 합니다 (r_multiples {n_expected}개, groups {len(labels)}개).")
    return labels


def assess_clustered(r_multiples, groups, n_trials: int = 1, grouping: str = "묶음") -> dict:
    """거래를 시기별 묶음으로 묶어 묶음 평균 R을 한 관측으로 보고 판정한다 — 거래 독립 가정을 덜어낸 검정.

    같은 달에 여러 종목이 함께 오른 거래들은 독립이 아니라서 `assess_r_multiples`의 확률은 낙관적일 수
    있다. 묶음 평균을 한 관측으로 보면 묶음 안의 상관이 흡수되는 대신 표본이 묶음 수로 줄고(보수적),
    묶음 간 독립만 가정한다. 묶음 평균은 묶음별 거래 수로 가중하지 않는다.

    Args:
        r_multiples: 거래별 R-멀티플.
        groups: 거래마다 하나씩, 같은 길이의 묶음 라벨 (예: 청산 월 `"2024-03"`).
        n_trials: `assess_r_multiples`와 같다.
        grouping: 묶음 기준 이름 (결과·설명에만 쓰인다).

    Returns:
        `assess_r_multiples`와 같은 구조이되, 판정 대상이 묶음 평균이다: `n_trades`는 전체 거래 수,
        `n_groups`는 묶음 수, `mean_r`·`sharpe_per_trade` 등은 묶음 평균 R 기준이고, 필요한 최소 관측
        수는 `min_groups_for_95pct`다. 묶음이 `MIN_TRADES` 미만이면 `status: "insufficient_data"`.
    """
    values = _to_floats(r_multiples, "r_multiples")
    labels = _clean_groups(groups, len(values))
    validate_n_trials(n_trials)

    by_group: dict[str, list[float]] = {}
    for label, value in zip(labels, values, strict=True):
        by_group.setdefault(label, []).append(value)
    keys = sorted(by_group)
    group_means = [math.fsum(by_group[k]) / len(by_group[k]) for k in keys]

    notes = [
        "묶음 단위 Sharpe입니다 (묶음 평균 R의 평균 ÷ 표준편차) — 거래 단위·연환산 Sharpe와 비교할 수 없습니다.",
        f"거래를 '{grouping}'별로 묶어 묶음 평균 R을 한 관측으로 봅니다. 같은 시기에 함께 움직인 거래의 상관을 흡수해 거래 단위 검정보다 보수적이지만, "
        "표본이 묶음 수로 줄고 묶음 간 독립(시기 간 자기상관 없음)은 여전히 가정하며, 묶음 평균은 묶음별 거래 수로 가중하지 않습니다.",
    ]
    result = _assess(group_means, n_trials, None, _GROUP_UNIT, notes)
    result["grouping"] = grouping
    result["n_groups"] = len(keys)
    result["n_trades"] = len(values)
    return result


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    force_utf8_stdio()

    parser = argparse.ArgumentParser(prog="backtest_stats.py", description="백테스트 성과의 통계적 유의성(PSR/DSR) 검정 도구")
    sub = parser.add_subparsers(dest="command", required=True)

    p_assess = sub.add_parser("assess", help="거래별 R-멀티플로 성과가 우연이 아닌지 판정한다")
    p_assess.add_argument("--r-multiples", required=True, type=str, help="JSON 숫자 배열, 예: '[1.5, -1, 3, -1, 0.4]'")
    p_assess.add_argument("--n-trials", type=int, default=1, help="이 결과를 고르기까지 탐색한 파라미터 조합/전략 수, 기본 1")
    p_assess.add_argument(
        "--groups",
        type=str,
        default=None,
        help="거래별 묶음 라벨 JSON 배열(--r-multiples와 같은 길이, 예: 청산 월 '[\"2024-01\", ...]'). 주면 묶음 단위 검정을 `clustered`로 함께 낸다",
    )

    args = parser.parse_args(argv)

    try:
        if args.command == "assess":
            r_multiples = json.loads(args.r_multiples)
            result = assess_r_multiples(r_multiples, n_trials=args.n_trials)
            if args.groups is not None:
                result["clustered"] = assess_clustered(r_multiples, json.loads(args.groups), n_trials=args.n_trials)
        else:  # pragma: no cover - argparse가 이미 검증함
            parser.error(f"알 수 없는 커맨드: {args.command}")
            return 2
    except (ValueError, json.JSONDecodeError, DecimalException) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1

    _print_json(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
