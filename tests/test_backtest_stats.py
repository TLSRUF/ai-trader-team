"""tools/backtest_stats.py 단위 테스트.

표준 라이브러리만 사용한다 (pytest로도 실행 가능).
실행: python -m unittest tests/test_backtest_stats.py

공식 구현은 세 겹으로 검증한다:
1. 손으로 계산한 값 (적률)과 독립적으로 다시 쓴 공식 (PSR)
2. 성질 (단조성, N=1이면 PSR과 같음, 라운드트립)
3. 몬테카를로 보정 — 시드를 고정한 시뮬레이션으로 "엣지가 없는 전략에서 오탐률이 이론대로인가",
   "여러 개 중 최고를 고르면 PSR만으로는 오탐이 폭증하고 DSR은 억제되는가", "진짜 엣지는 잡아내는가"를 확인한다.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import random
import statistics
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import backtest_stats as bs  # noqa: E402


class TestSampleMoments(unittest.TestCase):
    def test_symmetric_series_by_hand(self):
        m = bs.sample_moments([1, 2, 3, 4, 5])
        self.assertEqual(m["n"], 5)
        self.assertAlmostEqual(m["mean"], 3.0)
        self.assertAlmostEqual(m["std"], math.sqrt(2.5))  # 불편추정(n-1): 10/4
        self.assertAlmostEqual(m["skew"], 0.0)
        self.assertAlmostEqual(m["kurtosis"], 1.7)  # m4/m2^2 = 6.8/4

    def test_skewed_series_by_hand(self):
        # [0,0,0,0,10]: m2=16, m3=96, m4=832 → skew=96/64=1.5, kurtosis=832/256=3.25
        m = bs.sample_moments([0, 0, 0, 0, 10])
        self.assertAlmostEqual(m["mean"], 2.0)
        self.assertAlmostEqual(m["skew"], 1.5)
        self.assertAlmostEqual(m["kurtosis"], 3.25)

    def test_rejects_constant_and_tiny_input(self):
        with self.assertRaisesRegex(ValueError, "분산이 0"):
            bs.sample_moments([2, 2, 2])
        with self.assertRaisesRegex(ValueError, "최소 2개"):
            bs.sample_moments([])
        with self.assertRaisesRegex(ValueError, "최소 2개"):
            bs.sample_moments([1])

    def test_constant_values_that_are_not_exactly_representable_are_still_constant(self):
        # 회귀: 거래 5건이 모두 1.99R(전부 목표가 도달)인 워크포워드 윈도우에서, 부동소수점 평균이 1.99와
        # 미세하게 달라 분산이 0 대신 1e-32 찌꺼기로 남아 Sharpe가 8e15가 되고 분산 추정식이 깨졌다.
        for value in (1.99, 0.1, 2.3, -0.7, 1 / 3):
            for n in (3, 5, 7, 11):
                with self.subTest(value=value, n=n):
                    with self.assertRaisesRegex(ValueError, "분산이 0"):
                        bs.sample_moments([value] * n)
                    self.assertEqual(bs.trade_sharpe([value] * n), 0.0)
                    if n >= bs.MIN_TRADES:
                        a = bs.assess_r_multiples([value] * n)
                        self.assertEqual(a["status"], "insufficient_data")
                        self.assertIn("분산이 0", a["reason"])

    def test_tiny_but_real_variation_is_not_mistaken_for_constant(self):
        m = bs.sample_moments([1.0, 1.0, 1.0, 1.0, 1.001])
        self.assertGreater(m["std"], 0)

    def test_trade_sharpe(self):
        self.assertAlmostEqual(bs.trade_sharpe([1, 2, 3, 4, 5]), 3 / math.sqrt(2.5))
        self.assertEqual(bs.trade_sharpe([2, 2, 2]), 0.0)  # 분산 0 → 엣지 없음으로 본다
        self.assertEqual(bs.trade_sharpe([]), 0.0)
        self.assertLess(bs.trade_sharpe([-1, -2, -1.5, -0.5]), 0)


class TestProbabilisticSharpeRatio(unittest.TestCase):
    def test_matches_independently_written_formula_for_normal_returns(self):
        sr, n = 0.2, 100
        z = sr * math.sqrt(n - 1) / math.sqrt(1 + sr**2 / 2)  # 정규분포: skew 0, kurtosis 3 → 1 + SR²/2
        expected = 0.5 * (1 + math.erf(z / math.sqrt(2)))
        self.assertAlmostEqual(bs.probabilistic_sharpe_ratio(sr, n), expected, places=12)

    def test_is_one_half_when_sharpe_equals_benchmark(self):
        self.assertAlmostEqual(bs.probabilistic_sharpe_ratio(0.3, 50, 0.4, 5.0, sr_benchmark=0.3), 0.5)

    def test_increases_with_sample_size_and_sharpe(self):
        by_n = [bs.probabilistic_sharpe_ratio(0.15, n) for n in (10, 30, 100, 300)]
        self.assertEqual(by_n, sorted(by_n))
        by_sr = [bs.probabilistic_sharpe_ratio(sr, 60) for sr in (0.0, 0.1, 0.2, 0.4)]
        self.assertEqual(by_sr, sorted(by_sr))

    def test_negative_skew_and_fat_tails_lower_the_probability(self):
        base = bs.probabilistic_sharpe_ratio(0.3, 80, 0.0, 3.0)
        self.assertLess(bs.probabilistic_sharpe_ratio(0.3, 80, -1.0, 3.0), base)
        self.assertLess(bs.probabilistic_sharpe_ratio(0.3, 80, 0.0, 9.0), base)
        self.assertGreater(bs.probabilistic_sharpe_ratio(0.3, 80, 1.0, 3.0), base)

    def test_rejects_invalid_input(self):
        with self.assertRaises(ValueError):
            bs.probabilistic_sharpe_ratio(0.2, 1)
        with self.assertRaisesRegex(ValueError, "비정상적"):
            bs.probabilistic_sharpe_ratio(1.0, 50, skew=3.0, kurtosis=3.0)  # 1 - 3 + 0.5 < 0


class TestExpectedMaxSharpe(unittest.TestCase):
    def test_single_trial_has_no_inflation(self):
        self.assertEqual(bs.expected_max_sharpe(1, 0.5), 0.0)

    def test_two_trials_by_hand(self):
        nd = statistics.NormalDist()
        expected = bs.EULER_MASCHERONI * nd.inv_cdf(1 - 1 / (2 * math.e))  # Φ⁻¹(0.5)=0이라 첫 항이 사라진다
        self.assertAlmostEqual(bs.expected_max_sharpe(2, 1.0), expected)

    def test_scales_linearly_with_sr_std_and_grows_with_trials(self):
        self.assertAlmostEqual(bs.expected_max_sharpe(16, 0.3), 3 * bs.expected_max_sharpe(16, 0.1))
        values = [bs.expected_max_sharpe(n, 1.0) for n in (2, 5, 10, 50, 500)]
        self.assertEqual(values, sorted(values))
        self.assertEqual(bs.expected_max_sharpe(16, 0.0), 0.0)

    def test_close_to_simulated_expected_maximum(self):
        # 표준정규 N개 최대값의 기대값을 시뮬레이션과 비교한다 (근사식이라 수 % 오차는 정상).
        rng = random.Random(7)
        for n_trials in (10, 16):
            simulated = statistics.fmean(max(rng.gauss(0, 1) for _ in range(n_trials)) for _ in range(4000))
            self.assertAlmostEqual(bs.expected_max_sharpe(n_trials, 1.0), simulated, delta=0.07)

    def test_rejects_invalid_input(self):
        for bad in (0, -1, 1.5, True, "3", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bs.expected_max_sharpe(bad, 1.0)
        with self.assertRaises(ValueError):
            bs.expected_max_sharpe(5, -0.1)


class TestDeflatedSharpeRatio(unittest.TestCase):
    def test_equals_psr_for_a_single_trial(self):
        self.assertAlmostEqual(
            bs.deflated_sharpe_ratio(0.25, 80, -0.3, 4.0, 1, 0.1), bs.probabilistic_sharpe_ratio(0.25, 80, -0.3, 4.0)
        )

    def test_more_trials_lower_the_probability(self):
        values = [bs.deflated_sharpe_ratio(0.3, 100, 0.0, 3.0, n, 0.1) for n in (1, 4, 16, 100, 1000)]
        self.assertEqual(values, sorted(values, reverse=True))
        self.assertLess(values[-1], values[0])


class TestMonteCarloCalibration(unittest.TestCase):
    """시드를 고정한 시뮬레이션으로 공식이 실제로 의도대로 동작하는지 확인한다."""

    @staticmethod
    def _psr_of(values: list[float]) -> float:
        m = bs.sample_moments(values)
        return bs.probabilistic_sharpe_ratio(m["mean"] / m["std"], m["n"], m["skew"], m["kurtosis"])

    def test_single_strategy_without_edge_false_positive_rate_is_about_five_percent(self):
        rng = random.Random(11)
        sims, n = 2000, 60
        hits = sum(self._psr_of([rng.gauss(0, 1) for _ in range(n)]) > 0.95 for _ in range(sims))
        self.assertTrue(0.030 <= hits / sims <= 0.075, hits / sims)  # 이론값 5%

    def test_picking_the_best_of_many_inflates_psr_but_dsr_stays_controlled(self):
        rng = random.Random(23)
        k, n, sims = 16, 100, 400
        psr_hits = dsr_hits = 0
        for _ in range(sims):
            strategies = [[rng.gauss(0, 1) for _ in range(n)] for _ in range(k)]  # 전부 엣지 0
            sharpes = [bs.trade_sharpe(s) for s in strategies]
            best = strategies[max(range(k), key=sharpes.__getitem__)]
            psr_hits += self._psr_of(best) > 0.95
            dsr_hits += float(bs.assess_r_multiples(best, n_trials=k)["deflated_probability"]) > 0.95
        # 보정 없이 최고를 고르면 절반 안팎이 '유의'로 오판되고, DSR은 5% 이하로 억제된다.
        self.assertGreater(psr_hits / sims, 0.35)
        self.assertLessEqual(dsr_hits / sims, 0.05)

    def test_a_real_edge_survives_the_correction(self):
        # 15개는 엣지 0, 1개는 진짜 엣지(거래당 평균 0.3R, 표준편차 1R, 300거래). DSR이 너무 엄격해 못 잡아내면 안 된다.
        rng = random.Random(31)
        k, n, sims = 16, 300, 150
        caught = 0
        for _ in range(sims):
            strategies = [[rng.gauss(0, 1) for _ in range(n)] for _ in range(k - 1)] + [[rng.gauss(0.3, 1) for _ in range(n)]]
            sharpes = [bs.trade_sharpe(s) for s in strategies]
            best = strategies[max(range(k), key=sharpes.__getitem__)]
            caught += float(bs.assess_r_multiples(best, trial_sharpes=sharpes)["deflated_probability"]) > 0.95
        self.assertGreater(caught / sims, 0.80)


class TestMinTrackRecordLength(unittest.TestCase):
    def test_none_when_sharpe_does_not_beat_the_benchmark(self):
        self.assertIsNone(bs.min_track_record_length(0.0))
        self.assertIsNone(bs.min_track_record_length(-0.2))
        self.assertIsNone(bs.min_track_record_length(0.3, sr_benchmark=0.3))

    def test_round_trip_with_psr(self):
        for sr, skew, kurt, bench in ((0.2, 0.0, 3.0, 0.0), (0.35, -0.8, 6.0, 0.0), (0.5, 0.5, 4.0, 0.2), (0.12, 0.0, 3.0, 0.0)):
            with self.subTest(sr=sr, skew=skew, kurt=kurt, bench=bench):
                n = bs.min_track_record_length(sr, skew, kurt, bench)
                self.assertGreaterEqual(bs.probabilistic_sharpe_ratio(sr, n, skew, kurt, bench), 0.95)
                self.assertLess(bs.probabilistic_sharpe_ratio(sr, n - 1, skew, kurt, bench), 0.95)

    def test_smaller_edge_needs_more_trades(self):
        self.assertGreater(bs.min_track_record_length(0.1), bs.min_track_record_length(0.3))

    def test_rejects_invalid_confidence(self):
        for bad in (0, 1, -0.5, 1.5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bs.min_track_record_length(0.3, confidence=bad)


STRONG_EDGE = [3.0] * 40 + [-1.0] * 60  # 승률 40%, 손익비 3:1 → 거래당 평균 +0.6R


class TestAssessRScalar(unittest.TestCase):
    def test_strong_edge_is_significant_with_one_trial(self):
        a = bs.assess_r_multiples(STRONG_EDGE)
        self.assertEqual(a["status"], "ok")
        self.assertEqual((a["verdict"], a["verdict_label"]), ("significant", "우연일 가능성이 낮음"))
        self.assertEqual(a["n_trades"], 100)
        self.assertEqual(a["mean_r"], "0.600")
        self.assertGreater(float(a["psr_vs_zero"]), 0.99)
        self.assertEqual(a["deflated_probability"], a["psr_vs_zero"])  # n_trials=1이면 보정 없음
        self.assertEqual(a["benchmark_sharpe"], "0.000")

    def test_same_trades_are_no_evidence_after_a_large_search(self):
        # 같은 거래라도 500개 조합을 뒤져서 골랐다면 우연으로 설명된다 — 이 모듈의 존재 이유.
        one = bs.assess_r_multiples(STRONG_EDGE, n_trials=1)
        many = bs.assess_r_multiples(STRONG_EDGE, n_trials=500)
        self.assertEqual(one["psr_vs_zero"], many["psr_vs_zero"])  # 보정 전 확률은 같지만
        self.assertLess(float(many["deflated_probability"]), 0.8)  # 보정 후에는 크게 떨어지고
        self.assertEqual(many["verdict"], "no_evidence")  # 판정이 뒤집힌다
        self.assertGreater(float(many["benchmark_sharpe"]), 0.25)
        self.assertTrue(any("보정 전" in r for r in many["reasons"]))

    def test_small_sample_is_capped_at_promising(self):
        small = [1.0, 2.0, 0.5, 1.5, 1.2, 0.8, 1.1, 0.9, 1.4, 0.6] * 2  # 20건, 아주 일관된 이익
        a = bs.assess_r_multiples(small)
        self.assertGreater(float(a["deflated_probability"]), 0.99)
        self.assertEqual(a["verdict"], "promising")
        self.assertTrue(any("20건뿐" in r for r in a["reasons"]))
        self.assertEqual(bs.assess_r_multiples(small * 2)["verdict"], "significant")  # 40건이면 승격

    def test_middle_probability_is_promising(self):
        # 평균이 양수지만 표준오차에 비해 작은 경우 → 0.80~0.95 구간
        values = ([2.0, -1.0, -1.0, 2.0, -1.0, 1.0, -1.0, 1.5, -0.5, 1.0] * 4)[:36]  # 36건, 우연이 아닐 확률 약 92%
        a = bs.assess_r_multiples(values)
        p = float(a["deflated_probability"])
        self.assertTrue(bs.PROMISING_PROB <= p < bs.SIGNIFICANT_PROB, p)
        self.assertEqual(a["verdict"], "promising")

    def test_losing_or_flat_strategies_are_no_evidence(self):
        losing = bs.assess_r_multiples([-1.0, 3.0, -1.0, -1.0, -1.0, 2.0, -1.0, -1.0, -1.0, -1.0])
        self.assertEqual(losing["verdict"], "no_evidence")
        self.assertIn("평균 R이 0 이하", losing["reasons"][0])
        self.assertIsNone(losing["min_trades_for_95pct"])
        weak = bs.assess_r_multiples([1.0, -1.0, 1.0, -1.0, 1.0, -1.0, 1.0, -1.0, 1.0, -0.9])
        self.assertEqual(weak["verdict"], "no_evidence")
        self.assertIn("못 미칩니다", weak["reasons"][0])

    def test_min_trades_for_95pct_is_reported(self):
        a = bs.assess_r_multiples([1.0, -1.0, 2.0, -0.5, 1.5, -1.0, 0.5, 1.0, -0.8, 1.2, 0.7, -0.4])
        self.assertIsInstance(a["min_trades_for_95pct"], int)
        self.assertGreater(a["min_trades_for_95pct"], 0)

    def test_insufficient_data(self):
        few = bs.assess_r_multiples([1.0, -1.0, 2.0, 0.5])
        self.assertEqual((few["status"], few["n_trades"], few["n_trials"]), ("insufficient_data", 4, 1))
        self.assertEqual(bs.assess_r_multiples([1.0, 2.0], n_trials=7)["n_trials"], 7)
        self.assertEqual(bs.assess_r_multiples([1.0, 2.0], trial_sharpes=[0.1, 0.2, 0.3])["n_trials"], 3)
        self.assertIn("5건 미만", few["reason"])
        self.assertTrue(few["notes"])
        flat = bs.assess_r_multiples([1.0] * 10)
        self.assertEqual(flat["status"], "insufficient_data")
        self.assertIn("분산이 0", flat["reason"])
        self.assertEqual(bs.assess_r_multiples([])["status"], "insufficient_data")

    def test_degenerate_variance_estimate_degrades_to_insufficient_data_instead_of_crashing(self):
        # Sharpe 분산 추정식이 퇴화하는 분포라도 호출자(백테스트)가 예외로 죽으면 안 된다.
        with patch.object(bs, "_variance_factor", side_effect=ValueError("퇴화")):
            a = bs.assess_r_multiples(STRONG_EDGE)
        self.assertEqual((a["status"], a["n_trades"], a["n_trials"]), ("insufficient_data", 100, 1))
        self.assertIn("퇴화", a["reason"])

    def test_two_point_distribution_with_extreme_skew_does_not_crash(self):
        # 값이 두 가지뿐인 분포(손절 -1R / 목표 +kR)는 Pearson 부등식이 등호가 되는 경계다.
        for wins, losses, payoff in ((1, 19, 20.0), (19, 1, 0.05), (5, 5, 1.0), (2, 8, 4.0)):
            with self.subTest(wins=wins, losses=losses, payoff=payoff):
                a = bs.assess_r_multiples([payoff] * wins + [-1.0] * losses)
                self.assertIn(a["status"], ("ok", "insufficient_data"))

    def test_accepts_numeric_strings_and_ints(self):
        as_strings = bs.assess_r_multiples([str(v) for v in STRONG_EDGE])
        as_ints = bs.assess_r_multiples([int(v) for v in STRONG_EDGE])
        self.assertEqual(as_strings, bs.assess_r_multiples(STRONG_EDGE))
        self.assertEqual(as_ints, bs.assess_r_multiples(STRONG_EDGE))

    def test_notes_describe_the_assumptions(self):
        single = bs.assess_r_multiples(STRONG_EDGE)["notes"]
        self.assertTrue(any("연환산" in n for n in single))
        self.assertTrue(any("독립" in n for n in single))
        self.assertTrue(any("n_trials=1은" in n for n in single))
        many = bs.assess_r_multiples(STRONG_EDGE, n_trials=16)["notes"]
        self.assertTrue(any("보수적" in n for n in many))
        self.assertFalse(any("n_trials=1은" in n for n in many))

    def test_rejects_invalid_input(self):
        for bad in ("abc", ["1", "x"], [1, float("nan")], [1, "Infinity"], [True, 1, 2, 3, 4], None, 5, {"a": 1}):
            with self.subTest(bad=bad), self.assertRaises((ValueError, TypeError)):
                bs.assess_r_multiples(bad)
        for bad_n in (0, -3, 1.5, True, "2"):
            with self.subTest(bad_n=bad_n), self.assertRaises(ValueError):
                bs.assess_r_multiples(STRONG_EDGE, n_trials=bad_n)


class TestAssessWithTrialSharpes(unittest.TestCase):
    def test_trials_and_basis_come_from_the_sharpes(self):
        a = bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=[0.30, 0.10, -0.05, 0.22])
        self.assertEqual(a["n_trials"], 4)
        self.assertIn("실측", a["trial_sharpe_std_basis"])
        self.assertGreater(float(a["benchmark_sharpe"]), 0)

    def test_assumed_basis_without_sharpes(self):
        self.assertIn("가정", bs.assess_r_multiples(STRONG_EDGE, n_trials=4)["trial_sharpe_std_basis"])

    def test_identical_trials_mean_no_extra_deflation(self):
        a = bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=[0.3, 0.3, 0.3])
        self.assertEqual(a["benchmark_sharpe"], "0.000")
        self.assertEqual(a["deflated_probability"], a["psr_vs_zero"])

    def test_single_trial_sharpe_means_one_trial(self):
        a = bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=[0.3])
        self.assertEqual((a["n_trials"], a["benchmark_sharpe"]), (1, "0.000"))

    def test_wider_spread_across_trials_raises_the_bar(self):
        tight = bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=[0.28, 0.30, 0.29, 0.31])
        wide = bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=[0.30, -0.4, 0.5, -0.2])
        self.assertLess(float(wide["deflated_probability"]), float(tight["deflated_probability"]))

    def test_explicit_trial_sharpes_override_n_trials(self):
        a = bs.assess_r_multiples(STRONG_EDGE, n_trials=999, trial_sharpes=[0.3, 0.2])
        self.assertEqual(a["n_trials"], 2)

    def test_extra_trials_add_to_the_count_and_keep_the_measured_dispersion(self):
        sharpes = [0.30, 0.10, -0.05, 0.22]
        base = bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=sharpes)
        more = bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=sharpes, extra_trials=96)
        self.assertEqual((base["n_trials"], more["n_trials"]), (4, 100))
        # 손으로: 벤치마크 = E[max of 100 trials], 산포 = 실측 4개 시행의 표준편차
        self.assertEqual(more["benchmark_sharpe"], f"{bs.expected_max_sharpe(100, statistics.stdev(sharpes)):.3f}")
        self.assertGreater(float(more["benchmark_sharpe"]), float(base["benchmark_sharpe"]))
        self.assertLess(float(more["deflated_probability"]), float(base["deflated_probability"]))
        self.assertEqual(more["psr_vs_zero"], base["psr_vs_zero"])  # 보정 전 확률은 그대로
        self.assertIn("실측", more["trial_sharpe_std_basis"])
        self.assertIn("이전 시행 96개도 같은 산포로 가정", more["trial_sharpe_std_basis"])
        self.assertNotIn("이전 시행", base["trial_sharpe_std_basis"])

    def test_zero_extra_trials_changes_nothing(self):
        sharpes = [0.30, 0.10, -0.05, 0.22]
        self.assertEqual(
            bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=sharpes, extra_trials=0), bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=sharpes)
        )

    def test_extra_trials_with_a_single_measured_trial_fall_back_to_the_null_dispersion(self):
        # 실측 시행이 1개뿐이면 산포를 알 수 없다. 0으로 두면 이전 시행이 있어도 보정이 사라지므로 귀무가설 산포로 대신한다.
        a = bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=[0.3], extra_trials=49)
        self.assertEqual(a["n_trials"], 50)
        self.assertEqual(a["benchmark_sharpe"], f"{bs.expected_max_sharpe(50, 1 / math.sqrt(99)):.3f}")
        self.assertGreater(float(a["benchmark_sharpe"]), 0)
        self.assertIn("산포를 알 수 없음", a["trial_sharpe_std_basis"])
        self.assertEqual(bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=[0.3])["benchmark_sharpe"], "0.000")  # 이전 시행이 없으면 보정할 것이 없다

    def test_extra_trials_need_trial_sharpes_and_must_be_a_non_negative_integer(self):
        with self.assertRaisesRegex(ValueError, "trial_sharpes와 함께만"):
            bs.assess_r_multiples(STRONG_EDGE, n_trials=5, extra_trials=3)
        for bad in (-1, 1.5, True, "2", None):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "extra_trials는 0 이상의 정수"):
                bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=[0.1, 0.2], extra_trials=bad)
            with self.subTest(validate=bad), self.assertRaises(ValueError):
                bs.validate_extra_trials(bad)
        self.assertEqual(bs.validate_extra_trials(0), 0)
        self.assertEqual(bs.validate_extra_trials(7), 7)

    def test_extra_trials_apply_to_insufficient_data_counts_too(self):
        a = bs.assess_r_multiples([1.0, 2.0], trial_sharpes=[0.1, 0.2], extra_trials=8)
        self.assertEqual((a["status"], a["n_trials"]), ("insufficient_data", 10))

    def test_invalid_trial_sharpes(self):
        with self.assertRaisesRegex(ValueError, "비어 있을 수 없습니다"):
            bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=[])
        with self.assertRaises(ValueError):
            bs.assess_r_multiples(STRONG_EDGE, trial_sharpes=[0.1, "x"])


class TestAssessClustered(unittest.TestCase):
    """거래를 시기별로 묶어 독립 가정을 덜어낸 검정 (`assess_clustered`)."""

    PAIRS = [(1, "A"), (3, "A"), (2, "B"), (4, "B"), (0, "C"), (2, "C"), (-1, "D"), (1, "D"), (5, "E"), (3, "E"), (2, "F"), (2, "F")]

    def _split(self, pairs):
        return [p[0] for p in pairs], [p[1] for p in pairs]

    def test_group_means_are_the_observations(self):
        r, g = self._split(self.PAIRS)
        clustered = bs.assess_clustered(r, g)
        by_hand = bs.assess_r_multiples([2, 3, 1, 0, 4, 2])  # 묶음별 평균 R
        for key in ("mean_r", "std_r", "sharpe_per_trade", "t_stat", "skewness", "kurtosis", "psr_vs_zero", "deflated_probability", "verdict"):
            self.assertEqual(clustered[key], by_hand[key], key)
        self.assertEqual((clustered["n_groups"], clustered["n_trades"]), (6, 12))
        self.assertEqual(clustered["status"], "ok")

    def test_result_does_not_depend_on_trade_order(self):
        r, g = self._split(self.PAIRS)
        shuffled = list(self.PAIRS)
        random.Random(3).shuffle(shuffled)
        self.assertEqual(bs.assess_clustered(r, g), bs.assess_clustered(*self._split(shuffled)))

    def test_one_trade_per_group_equals_the_trade_level_assessment(self):
        values = [3.0, -1.0, -1.0, 2.5, -1.0, 3.0, -1.0, -1.0, 2.0, 1.5, -1.0, 3.0]
        clustered = bs.assess_clustered(values, [f"g{i}" for i in range(len(values))])
        plain = bs.assess_r_multiples(values)
        for key in ("mean_r", "sharpe_per_trade", "t_stat", "psr_vs_zero", "deflated_probability", "verdict"):
            self.assertEqual(clustered[key], plain[key], key)
        self.assertEqual(clustered["n_groups"], clustered["n_trades"])

    def test_labels_are_normalised_to_strings(self):
        r = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
        mixed = bs.assess_clustered(r, [1, " 1 ", "1", 2, "2", 3, "3 ", 4, 4, 5])
        plain = bs.assess_clustered(r, ["1", "1", "1", "2", "2", "3", "3", "4", "4", "5"])
        self.assertEqual(mixed, plain)
        self.assertEqual(mixed["n_groups"], 5)

    def test_few_groups_are_insufficient_and_use_group_wording(self):
        r = [1.0, -1.0, 2.0, 3.0, -1.0, 2.0, 1.0, -1.0, 2.0, -1.0]
        a = bs.assess_clustered(r, ["a", "a", "a", "b", "b", "b", "c", "c", "c", "c"], n_trials=7)
        self.assertEqual((a["status"], a["n_groups"], a["n_trades"], a["n_trials"]), ("insufficient_data", 3, 10, 7))
        self.assertIn("묶음이 5개 미만", a["reason"])
        flat = bs.assess_clustered([2.0] * 12, [f"g{i % 6}" for i in range(12)])
        self.assertEqual(flat["status"], "insufficient_data")
        self.assertIn("모든 묶음의 평균 R이 같아", flat["reason"])

    def test_group_count_replaces_trade_count_in_the_cap_and_min_length(self):
        base = [1.0, 2.0, 0.5, 1.5, 1.2, 0.8, 1.1, 0.9, 1.4, 0.6]
        few = bs.assess_clustered(base * 2, [f"g{i}" for i in range(20)])  # 20개 묶음, 아주 일관된 이익
        self.assertGreater(float(few["deflated_probability"]), 0.99)
        self.assertEqual(few["verdict"], "promising")
        self.assertTrue(any("묶음이 20개뿐" in r for r in few["reasons"]))
        many = bs.assess_clustered(base * 4, [f"g{i}" for i in range(40)])
        self.assertEqual(many["verdict"], "significant")
        self.assertIn("min_groups_for_95pct", many)
        self.assertNotIn("min_trades_for_95pct", many)
        self.assertIsInstance(many["min_groups_for_95pct"], int)

    def test_n_trials_deflates_the_clustered_probability(self):
        # 36개 묶음, 묶음 평균이 6주기로 반복되고 묶음 안 거래는 평균 ±1·±0.5 (묶음 단위 Sharpe 0.571).
        pattern = [1.4, 0.3, -0.6, 0.9, 0.5, -0.2]
        r = [pattern[m % 6] + d for m in range(36) for d in (1.0, -1.0, 0.5, -0.5)]
        g = [f"2024-{m:02d}" for m in range(36) for _ in range(4)]
        runs = {n: bs.assess_clustered(r, g, n_trials=n) for n in (1, 16, 500)}
        self.assertEqual(len({a["psr_vs_zero"] for a in runs.values()}), 1)  # 보정 전 확률은 같고
        probs = [float(runs[n]["deflated_probability"]) for n in (1, 16, 500)]
        self.assertEqual(probs, sorted(probs, reverse=True))  # 시행이 많을수록 낮아지며
        self.assertTrue(probs[0] > 0.99 and 0.80 <= probs[1] < 0.95 and probs[2] < 0.80, probs)
        self.assertEqual([runs[n]["verdict"] for n in (1, 16, 500)], ["significant", "promising", "no_evidence"])  # 판정이 단계적으로 내려간다
        self.assertEqual(runs[500]["n_trials"], 500)
        with self.assertRaises(ValueError):
            bs.assess_clustered(r, g, n_trials=0)

    def test_notes_name_the_grouping_and_its_limits(self):
        r, g = self._split(self.PAIRS)
        notes = " ".join(bs.assess_clustered(r, g, grouping="청산 월")["notes"])
        self.assertIn("'청산 월'", notes)
        self.assertIn("가중하지 않습니다", notes)
        self.assertIn("묶음 간 독립", notes)
        self.assertEqual(bs.assess_clustered(r, g, grouping="청산 월")["grouping"], "청산 월")
        self.assertIn("significance_by_month", " ".join(bs.assess_r_multiples(STRONG_EDGE)["notes"]))  # 거래 단위 쪽이 이쪽을 가리킨다

    def test_rejects_invalid_groups(self):
        r = [1.0, 2.0, 3.0, 4.0, 5.0]
        with self.assertRaisesRegex(ValueError, "길이가 같아야 합니다.*5개.*3개"):
            bs.assess_clustered(r, ["a", "b", "c"])
        for bad in ("abcde", None, 5, {"a": 1}, {"a", "b", "c", "d", "e"}, frozenset("abcde")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "groups는 라벨 배열"):
                bs.assess_clustered(r, bad)
        # 회귀: 딕셔너리·집합은 순회가 되지만 값이 아니라 키를 돌거나 순서가 없어 조용히 잘못 받아들여졌다 (r_multiples도 마찬가지).
        for bad in ({1: "a", 2: "b", 3: "c", 4: "d", 5: "e"}, {1.0, 2.0, 3.0, 4.0, 5.0}):
            with self.subTest(bad_r=bad), self.assertRaisesRegex(ValueError, "r_multiples는 숫자 배열"):
                bs.assess_clustered(bad, ["a"] * 5)
            with self.subTest(bad_r_plain=bad), self.assertRaisesRegex(ValueError, "r_multiples는 숫자 배열"):
                bs.assess_r_multiples(bad)
        rest = ["a", "b", "c", "d"]
        for bad_label in ([None, *rest], [True, *rest], [["x"], *rest], ["", *rest], ["  ", *rest]):
            with self.subTest(bad_label=bad_label), self.assertRaisesRegex(ValueError, r"groups\[0\]"):
                bs.assess_clustered(r, bad_label)
        with self.assertRaises(ValueError):
            bs.assess_clustered(["x", 1, 2, 3, 4], ["a"] * 5)  # r_multiples 검증도 그대로

    def test_correlated_trades_inflate_the_trade_level_test_but_not_the_clustered_one(self):
        # 월마다 공통 충격(sd 1)이 모든 거래에 얹히고 진짜 엣지는 0인 세계. 거래들을 독립으로 보면 표준오차를 약 2.35배
        # 과소평가해 이론상 PSR>0.95 오탐률이 명목 5%가 아니라 약 24%가 된다. 월 묶음으로 보면 5% 근처로 돌아온다.
        rng = random.Random(5)
        months, per_month, sims = 24, 10, 300
        trade_level_hits = clustered_hits = 0
        for _ in range(sims):
            r: list[float] = []
            g: list[str] = []
            for m in range(months):
                shock = rng.gauss(0, 1)
                for _ in range(per_month):
                    r.append(shock + rng.gauss(0, 1))
                    g.append(f"m{m:02d}")
            trade_level_hits += float(bs.assess_r_multiples(r)["psr_vs_zero"]) > 0.95
            clustered_hits += float(bs.assess_clustered(r, g)["psr_vs_zero"]) > 0.95
        self.assertGreater(trade_level_hits / sims, 0.15)  # 이론 0.24
        self.assertLessEqual(clustered_hits / sims, 0.10)  # 명목 0.05

    def test_a_real_edge_still_passes_the_clustered_test(self):
        # 대조: 모든 달에 걸쳐 일관된 엣지(월 평균 +0.3R, 월 충격 sd 0.3)는 묶음 검정도 통과한다 — 너무 엄격해 아무것도 못 잡는 게 아니다.
        rng = random.Random(9)
        caught, sims = 0, 120
        for _ in range(sims):
            r, g = [], []
            for m in range(36):
                shock = rng.gauss(0, 0.3)
                for _ in range(10):
                    r.append(0.3 + shock + rng.gauss(0, 1))
                    g.append(f"m{m:02d}")
            caught += float(bs.assess_clustered(r, g)["deflated_probability"]) > 0.95
        self.assertGreater(caught / sims, 0.80)


class TestCli(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bs.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_assess_prints_json(self):
        code, out, _ = self._run(["assess", "--r-multiples", json.dumps(STRONG_EDGE)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), bs.assess_r_multiples(STRONG_EDGE))

    def test_n_trials_option(self):
        code, out, _ = self._run(["assess", "--r-multiples", json.dumps(STRONG_EDGE), "--n-trials", "500"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["verdict"], "no_evidence")

    def test_groups_option_adds_the_clustered_assessment(self):
        groups = [f"2024-{1 + i // 5:02d}" for i in range(100)]
        code, out, _ = self._run(["assess", "--r-multiples", json.dumps(STRONG_EDGE), "--groups", json.dumps(groups), "--n-trials", "4"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["clustered"], bs.assess_clustered(STRONG_EDGE, groups, n_trials=4))
        self.assertEqual({k: v for k, v in data.items() if k != "clustered"}, bs.assess_r_multiples(STRONG_EDGE, n_trials=4))

    def test_without_groups_there_is_no_clustered_key(self):
        _, out, _ = self._run(["assess", "--r-multiples", json.dumps(STRONG_EDGE)])
        self.assertNotIn("clustered", json.loads(out))

    def test_invalid_groups_return_one(self):
        for groups in ("not json", '["a", "b"]', '"abc"'):
            with self.subTest(groups=groups):
                code, out, err = self._run(["assess", "--r-multiples", "[1, 2, 3, 4, 5]", "--groups", groups])
                self.assertEqual((code, out), (1, ""))
                self.assertIn("오류:", err)

    def test_insufficient_data_is_not_a_failure(self):
        code, out, _ = self._run(["assess", "--r-multiples", "[1, -1]"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "insufficient_data")

    def test_errors_return_one(self):
        for argv in (
            ["assess", "--r-multiples", "not json"],
            ["assess", "--r-multiples", '["a", "b"]'],
            ["assess", "--r-multiples", "[1, 2, 3, 4, 5]", "--n-trials", "0"],
            ["assess", "--r-multiples", "5"],
        ):
            with self.subTest(argv=argv):
                code, out, err = self._run(argv)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("오류:", err)


if __name__ == "__main__":
    unittest.main()
