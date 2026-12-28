"""tools/backtest.py 단위 테스트.

손으로 만든 고정 가격 시계열만 사용한다 — 실제 네트워크 호출(market_data)은
하지 않는다.

표준 라이브러리만 사용한다 (pytest로도 실행 가능).
실행: python -m unittest tests/test_backtest.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import statistics
import sys
import unittest
from decimal import Decimal, DecimalException
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import backtest  # noqa: E402
from backtest import (  # noqa: E402
    DEFAULT_WALK_FORWARD_PARAM_GRID,
    _add_months,
    _slice_history,
    _validate_param_grid,
    aggregate_results,
    simulate_trend_strategy,
    walk_forward,
)


def _closes(prices: list, start_date: str = "2024-01-01") -> list[dict]:
    """가격 리스트를 market_data.get_history() 형태로 변환한다 (날짜는 순번으로 부여)."""
    from datetime import date, timedelta

    d = date.fromisoformat(start_date)
    return [{"date": (d + timedelta(days=i)).isoformat(), "close": str(p)} for i, p in enumerate(prices)]


class TestSimulateTrendStrategy(unittest.TestCase):
    def test_no_trades_when_not_enough_data(self):
        closes = _closes([100] * 10)  # sma_window(20)보다 짧음
        trades = simulate_trend_strategy(closes, sma_window=20)
        self.assertEqual(trades, [])

    def test_zero_stop_pct_raises_instead_of_dividing_by_zero(self):
        # stop_pct<=0이면 stop_price==entry_price가 되어 risk가 0이 되고, 실제로 손절이
        # 트리거되면 r_multiple 계산이 decimal.InvalidOperation(0으로 나누기)으로 죽는다.
        # 그 전에 명확한 ValueError로 막아야 한다.
        closes = _closes([100] * 30)
        with self.assertRaises(ValueError):
            simulate_trend_strategy(closes, stop_pct="0")

    def test_negative_stop_pct_raises(self):
        closes = _closes([100] * 30)
        with self.assertRaises(ValueError):
            simulate_trend_strategy(closes, stop_pct="-3")

    def test_zero_target_r_multiple_raises(self):
        closes = _closes([100] * 30)
        with self.assertRaises(ValueError):
            simulate_trend_strategy(closes, target_r_multiple="0")

    def test_negative_target_r_multiple_raises(self):
        closes = _closes([100] * 30)
        with self.assertRaises(ValueError):
            simulate_trend_strategy(closes, target_r_multiple="-2")

    def test_target_hit_produces_win_trade(self):
        # 21일 횡보(100) 후 급등 돌파(entry=110) → stop_pct=5 → risk=5.5, target_r=2 → target=121
        # (크로스오버 판정에 어제/오늘 두 SMA가 모두 필요해 횡보가 sma_window+1일 필요하다)
        flat = [100] * 21
        breakout = [110]  # 상향 돌파 진입 신호
        rally = [115, 121, 121]  # 목표가(121) 도달
        closes = _closes(flat + breakout + rally)
        trades = simulate_trend_strategy(closes, sma_window=20, stop_pct="5", target_r_multiple="2")
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["reason"], "target")
        self.assertEqual(trades[0]["r_multiple"], "2.00")

    def test_stop_hit_produces_loss_trade(self):
        flat = [100] * 21
        breakout = [110]  # entry=110, stop = 110*0.95 = 104.5
        drop = [104]  # 손절가 하회
        closes = _closes(flat + breakout + drop)
        trades = simulate_trend_strategy(closes, sma_window=20, stop_pct="5", target_r_multiple="2")
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["reason"], "stop")
        self.assertEqual(trades[0]["r_multiple"], "-1.00")

    def test_timeout_closes_position(self):
        flat = [100] * 21
        breakout = [110]
        sideways = [111] * 5  # 손절도 목표도 도달 안 함
        closes = _closes(flat + breakout + sideways)
        trades = simulate_trend_strategy(
            closes, sma_window=20, stop_pct="5", target_r_multiple="2", max_hold_days=3
        )
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["reason"], "timeout")

    def test_open_position_force_closed_at_end_of_data(self):
        flat = [100] * 21
        breakout = [110]
        sideways = [111, 112]  # 데이터가 여기서 끝남 (max_hold_days 미도달)
        closes = _closes(flat + breakout + sideways)
        trades = simulate_trend_strategy(
            closes, sma_window=20, stop_pct="5", target_r_multiple="2", max_hold_days=60
        )
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["reason"], "end_of_data")

    def test_invalid_sma_window_raises(self):
        with self.assertRaises(ValueError):
            simulate_trend_strategy(_closes([100] * 30), sma_window=0)

    def test_friction_pct_reduces_r_multiple(self):
        flat = [100] * 21
        breakout = [110]
        rally = [115, 121, 121]
        closes = _closes(flat + breakout + rally)
        no_friction = simulate_trend_strategy(closes, sma_window=20, stop_pct="5", target_r_multiple="2")
        with_friction = simulate_trend_strategy(
            closes, sma_window=20, stop_pct="5", target_r_multiple="2", friction_pct="1"
        )
        self.assertEqual(no_friction[0]["r_multiple"], "2.00")
        # friction_pct=1% of 진입가(110)=1.10, risk=5.5 → 1.10/5.5=0.20R 차감
        self.assertEqual(with_friction[0]["r_multiple"], "1.80")

    def test_negative_friction_pct_raises(self):
        with self.assertRaises(ValueError):
            simulate_trend_strategy(_closes([100] * 30), sma_window=20, friction_pct="-1")

    # --- entry_allowed: 진입 신호를 건너뛰는 훅 ---

    @staticmethod
    def _wavy_prices():
        return _closes([100 + (i % 20) * 0.5 + i * 0.05 for i in range(200)])

    def test_entry_allowed_always_true_equals_default(self):
        closes = self._wavy_prices()
        default = simulate_trend_strategy(closes, sma_window=10)
        self.assertGreater(len(default), 1)  # 비교가 공허하지 않도록 거래가 실제로 있어야 한다
        self.assertEqual(simulate_trend_strategy(closes, sma_window=10, entry_allowed=lambda i, d: True), default)

    def test_entry_allowed_always_false_blocks_every_entry(self):
        closes = self._wavy_prices()
        self.assertEqual(simulate_trend_strategy(closes, sma_window=10, entry_allowed=lambda i, d: False), [])

    def test_entry_allowed_is_called_only_on_signals_with_index_and_date(self):
        # sma_window=3: 10이 4일 이어진 뒤 11로 상향 돌파 → 신호는 인덱스 4에서 한 번뿐이다
        closes = _closes([10, 10, 10, 10, 11, 11.2, 11.3])
        calls = []

        def record(index, day):
            calls.append((index, day))
            return True

        simulate_trend_strategy(closes, sma_window=3, stop_pct="3", target_r_multiple="3", entry_allowed=record)
        self.assertEqual(calls, [(4, closes[4]["date"])])

    def test_skipping_a_signal_changes_which_later_signal_is_taken(self):
        # 손으로 계산한 경로 (sma_window=3, 손절 3%, 목표 3R, 목표가는 목표가에서 체결):
        #  - 인덱스 4(11)에서 첫 신호: 위험 0.33, 목표 11.99. 인덱스 7의 두 번째 신호는 보유 중이라 무시되고
        #    인덱스 9(12.5)에서 목표 도달 → 진입일 = 인덱스 4
        #  - 첫 신호를 막으면 인덱스 7(11.4)의 신호를 탄다: 위험 0.342, 목표 11.4+1.026=12.426,
        #    인덱스 9(12.5)에서 도달 → 진입일 = 인덱스 7
        # 거래 목록에서 첫 거래만 지우면 빈 목록이 되지만, 훅은 다음 신호를 거래로 바꾼다.
        closes = _closes([10, 10, 10, 10, 11, 11.2, 10.7, 11.4, 11.6, 12.5])
        kw = dict(sma_window=3, stop_pct="3", target_r_multiple="3")
        unblocked = simulate_trend_strategy(closes, **kw)
        blocked = simulate_trend_strategy(closes, entry_allowed=lambda i, d: i != 4, **kw)
        self.assertEqual([(t["entry_date"], t["reason"], t["r_multiple"]) for t in unblocked], [(closes[4]["date"], "target", "3.00")])
        self.assertEqual([(t["entry_date"], t["reason"], t["r_multiple"]) for t in blocked], [(closes[7]["date"], "target", "3.00")])

    def test_entry_allowed_must_be_callable_or_none(self):
        for bad in ("2024-01-01", 5, ["2024-01-01"]):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                simulate_trend_strategy(_closes([100] * 30), sma_window=3, entry_allowed=bad)


class TestAggregateResults(unittest.TestCase):
    def test_compounds_across_tickers_by_exit_date(self):
        trades_by_ticker = {
            "AAA": [{"entry_date": "2024-01-01", "exit_date": "2024-02-01", "entry": "100", "exit": "110", "r_multiple": "2.00", "reason": "target"}],
            "BBB": [{"entry_date": "2024-01-05", "exit_date": "2024-01-20", "entry": "50", "exit": "45", "r_multiple": "-1.00", "reason": "stop"}],
        }
        result = aggregate_results(trades_by_ticker, risk_pct_per_trade="1")
        self.assertEqual(result["n_trades"], 2)
        self.assertEqual(result["wins"], 1)
        self.assertEqual(result["win_rate_pct"], "50.00")
        # BBB(1/20)가 AAA(2/1)보다 먼저 청산 → 순서: -1R(1%) 먼저, +2R(1%) 나중
        # equity = (1 - 0.01) * (1 + 0.02) = 0.99 * 1.02 = 1.0098 → +0.98%
        self.assertEqual(result["total_return_pct"], "0.98")
        self.assertEqual(result["trades"][0]["ticker"], "BBB")  # 청산일 순 정렬 확인

    def test_no_trades_returns_zero(self):
        result = aggregate_results({"AAA": []})
        self.assertEqual(result["n_trades"], 0)
        self.assertEqual(result["total_return_pct"], "0.00")
        self.assertEqual(result["win_rate_pct"], "0.00")

    def test_non_positive_risk_pct_raises(self):
        with self.assertRaises(ValueError):
            aggregate_results({"AAA": []}, risk_pct_per_trade="0")

    def test_max_heat_pct_skips_overlapping_trade_over_limit(self):
        # 두 거래가 겹치는 기간(01-10~01-20) 보유 — risk 5%씩, 한도 5%라 동시에 둘 다는 못 연다.
        trades_by_ticker = {
            "AAA": [{"entry_date": "2024-01-01", "exit_date": "2024-01-20", "entry": "100", "exit": "110", "r_multiple": "2.00", "reason": "target"}],
            "BBB": [{"entry_date": "2024-01-10", "exit_date": "2024-01-25", "entry": "50", "exit": "45", "r_multiple": "-1.00", "reason": "stop"}],
        }
        result = aggregate_results(trades_by_ticker, risk_pct_per_trade="5", max_heat_pct="5")
        self.assertEqual(result["n_trades"], 1)
        self.assertEqual(result["skipped_for_heat_limit"], 1)
        # 진입일이 빠른 AAA가 먼저 채택되고, 겹치는 BBB는 스킵된다.
        self.assertEqual(result["trades"][0]["ticker"], "AAA")

    def test_max_heat_pct_allows_non_overlapping_trades(self):
        # AAA가 청산(01-10)된 뒤에 BBB가 진입(01-11)하므로 겹치지 않아 둘 다 채택된다.
        trades_by_ticker = {
            "AAA": [{"entry_date": "2024-01-01", "exit_date": "2024-01-10", "entry": "100", "exit": "110", "r_multiple": "2.00", "reason": "target"}],
            "BBB": [{"entry_date": "2024-01-11", "exit_date": "2024-01-25", "entry": "50", "exit": "45", "r_multiple": "-1.00", "reason": "stop"}],
        }
        result = aggregate_results(trades_by_ticker, risk_pct_per_trade="5", max_heat_pct="5")
        self.assertEqual(result["n_trades"], 2)
        self.assertEqual(result["skipped_for_heat_limit"], 0)

    def test_risk_pct_greater_than_max_heat_pct_raises(self):
        with self.assertRaises(ValueError):
            aggregate_results({"AAA": []}, risk_pct_per_trade="10", max_heat_pct="5")

    def test_max_heat_pct_none_keeps_default_unlimited_behavior(self):
        trades_by_ticker = {
            "AAA": [{"entry_date": "2024-01-01", "exit_date": "2024-01-20", "entry": "100", "exit": "110", "r_multiple": "2.00", "reason": "target"}],
            "BBB": [{"entry_date": "2024-01-10", "exit_date": "2024-01-25", "entry": "50", "exit": "45", "r_multiple": "-1.00", "reason": "stop"}],
        }
        result = aggregate_results(trades_by_ticker, risk_pct_per_trade="5")
        self.assertEqual(result["n_trades"], 2)
        self.assertEqual(result["skipped_for_heat_limit"], 0)


class TestAddMonthsAndSliceHistory(unittest.TestCase):
    def test_add_months_clamps_to_shorter_month(self):
        from datetime import date

        self.assertEqual(_add_months(date(2024, 1, 31), 1), date(2024, 2, 29))  # 2024는 윤년
        self.assertEqual(_add_months(date(2023, 1, 31), 1), date(2023, 2, 28))
        self.assertEqual(_add_months(date(2024, 1, 15), 12), date(2025, 1, 15))
        self.assertEqual(_add_months(date(2024, 10, 1), 6), date(2025, 4, 1))

    def test_slice_history_is_half_open_interval(self):
        closes = _closes([100, 101, 102, 103], start_date="2024-01-01")
        sliced = _slice_history(closes, "2024-01-02", "2024-01-04")
        self.assertEqual([row["date"] for row in sliced], ["2024-01-02", "2024-01-03"])


class TestValidateParamGrid(unittest.TestCase):
    def test_accepts_well_formed_grid(self):
        grid = [{"sma_window": "10", "stop_pct": "3", "target_r_multiple": "2", "max_hold_days": "60"}]
        self.assertEqual(_validate_param_grid(grid), grid)

    def test_rejects_empty_list(self):
        with self.assertRaises(ValueError):
            _validate_param_grid([])

    def test_rejects_non_list(self):
        with self.assertRaises(ValueError):
            _validate_param_grid({"sma_window": "10"})

    def test_rejects_missing_key(self):
        with self.assertRaises(ValueError):
            _validate_param_grid([{"sma_window": "10", "stop_pct": "3", "target_r_multiple": "2"}])

    def test_rejects_unknown_key(self):
        with self.assertRaises(ValueError):
            _validate_param_grid(
                [{"sma_window": "10", "stop_pct": "3", "target_r_multiple": "2", "max_hold_days": "60", "extra": "1"}]
            )


class TestWalkForward(unittest.TestCase):
    def test_raises_when_period_shorter_than_one_window(self):
        closes = _closes([100] * 400, start_date="2024-01-01")
        with self.assertRaises(ValueError):
            walk_forward({"AAA": closes}, "2024-01-01", "2024-06-01", window_months=12, step_months=6)

    def test_zero_step_months_raises_instead_of_hanging(self):
        # step_months<=0이면 롤링 커서가 전혀 전진하지 않아 while 루프가 끝나지 않는다
        # (과거의 무한 루프 버그) — 조용히 멈추는 대신 명확한 ValueError로 막는다.
        closes = _closes([100] * 731, start_date="2024-01-01")
        with self.assertRaises(ValueError):
            walk_forward({"AAA": closes}, "2024-01-01", "2026-01-01", window_months=12, step_months=0)

    def test_negative_step_months_raises(self):
        closes = _closes([100] * 731, start_date="2024-01-01")
        with self.assertRaises(ValueError):
            walk_forward({"AAA": closes}, "2024-01-01", "2026-01-01", window_months=12, step_months=-1)

    def test_zero_window_months_raises(self):
        closes = _closes([100] * 731, start_date="2024-01-01")
        with self.assertRaises(ValueError):
            walk_forward({"AAA": closes}, "2024-01-01", "2026-01-01", window_months=0, step_months=6)

    def test_windows_are_sequential_and_non_overlapping_with_flat_prices(self):
        # 2024-01-01 ~ 2026-01-01(24개월), 가격이 평평해 돌파 신호가 전혀 없다 →
        # 모든 파라미터 조합의 in-sample 성과가 0이므로 그리드의 첫 조합이 선택되고,
        # out-of-sample 거래도 항상 0건이어야 한다. 윈도우 개수/기간 계산만 검증한다.
        closes = _closes([100] * 731, start_date="2024-01-01")
        result = walk_forward(
            {"AAA": closes}, "2024-01-01", "2026-01-01", window_months=12, step_months=6
        )
        windows = result["windows"]
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0]["in_sample_period"], ["2024-01-01", "2025-01-01"])
        self.assertEqual(windows[0]["out_of_sample_period"], ["2025-01-01", "2025-07-01"])
        self.assertEqual(windows[1]["in_sample_period"], ["2024-07-01", "2025-07-01"])
        self.assertEqual(windows[1]["out_of_sample_period"], ["2025-07-01", "2026-01-01"])
        for w in windows:
            self.assertEqual(w["out_of_sample_n_trades"], 0)
            self.assertEqual(w["selected_params"], DEFAULT_WALK_FORWARD_PARAM_GRID[0])
        self.assertEqual(result["overall_out_of_sample"]["n_trades"], 0)
        self.assertEqual(result["overall_out_of_sample"]["total_return_pct"], "0.00")

    def test_custom_param_grid_is_the_only_candidate_selected(self):
        # 커스텀 그리드가 원소 하나뿐이면, 그 파라미터가 (승패와 무관하게) 항상 선택돼야 한다.
        closes = _closes([100] * 731, start_date="2024-01-01")
        custom = [{"sma_window": "5", "stop_pct": "8", "target_r_multiple": "2", "max_hold_days": "30"}]
        result = walk_forward(
            {"AAA": closes}, "2024-01-01", "2026-01-01", window_months=12, step_months=6, param_grid=custom
        )
        for w in result["windows"]:
            self.assertEqual(w["selected_params"], custom[0])


class TestRunBacktestAndRunWalkForward(unittest.TestCase):
    """CLI(`main`)와 MCP 서버가 공유하는 `run_backtest`/`run_walk_forward` 진입점."""

    def test_run_backtest_equals_manual_composition(self):
        prices = [100 + (i % 20) * 0.5 + i * 0.05 for i in range(200)]
        closes = _closes(prices)
        with patch("backtest.market_data.get_history", return_value=closes) as mock_history:
            result = backtest.run_backtest(["AAA", "BBB"], "2024-01-01", "2024-08-01", friction_pct="0.1")
        manual = aggregate_results(
            {t: simulate_trend_strategy(closes, "10", "3", "3", "120", "0.1") for t in ("AAA", "BBB")}, "1", None
        )
        # 기존 출력 키는 그대로이고, 우연 여부를 따지는 significance 블록들만 더해진다.
        significance = result.pop("significance")
        by_month = result.pop("significance_by_month")
        self.assertEqual(result, manual)
        self.assertEqual(by_month["grouping"], "청산 월")
        self.assertEqual(significance, backtest.backtest_stats.assess_r_multiples([t["r_multiple"] for t in manual["trades"]]))
        self.assertEqual([c.args for c in mock_history.call_args_list], [("AAA", "2024-01-01", "2024-08-01"), ("BBB", "2024-01-01", "2024-08-01")])

    def test_run_backtest_defaults_match_the_tuned_cli_defaults(self):
        self.assertEqual(
            (backtest.DEFAULT_SMA_WINDOW, backtest.DEFAULT_STOP_PCT, backtest.DEFAULT_TARGET_R_MULTIPLE, backtest.DEFAULT_MAX_HOLD_DAYS),
            ("10", "3", "3", "120"),
        )

    def test_run_backtest_rejects_bad_ticker_arguments_before_fetching(self):
        with patch("backtest.market_data.get_history") as mock_history:
            for bad in ([], "AAPL", None, {"a": 1}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    backtest.run_backtest(bad, "2024-01-01", "2024-06-01")
        mock_history.assert_not_called()

    def test_run_walk_forward_equals_manual_composition(self):
        closes = _closes([100 + (i % 30) * 0.4 + i * 0.03 for i in range(731)], start_date="2024-01-01")
        with patch("backtest.market_data.get_history", return_value=closes):
            result = backtest.run_walk_forward(["AAA"], "2024-01-01", "2026-01-01")
        self.assertEqual(result, walk_forward({"AAA": closes}, "2024-01-01", "2026-01-01"))

    def test_run_walk_forward_validates_the_grid_before_fetching(self):
        with patch("backtest.market_data.get_history") as mock_history:
            for bad in ([], {"sma_window": "10"}, [{"sma_window": "10"}]):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    backtest.run_walk_forward(["AAA"], "2024-01-01", "2026-01-01", param_grid=bad)
            with self.assertRaises(ValueError):
                backtest.run_walk_forward([], "2024-01-01", "2026-01-01")
        mock_history.assert_not_called()

    def test_cli_rejects_bad_grid_without_fetching(self):
        with patch("backtest.market_data.get_history") as mock_history, contextlib.redirect_stderr(io.StringIO()):
            code = backtest.main(
                ["walk-forward", "--ticker", "AAA", "--start", "2024-01-01", "--end", "2026-01-01", "--param-grid", "[]"]
            )
        self.assertEqual(code, 1)
        mock_history.assert_not_called()

    def test_cli_non_list_tickers_json_is_a_clean_error(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = backtest.main(["run", "--tickers", '"AAPL"', "--start", "2024-01-01", "--end", "2024-06-01"])
        self.assertEqual(code, 1)
        self.assertIn("티커 문자열 배열", stderr.getvalue())

    # --- entry_start: 시작일에 빈손으로 출발하는 포워드 테스트용 ---

    @staticmethod
    def _wavy():
        return _closes([100 + (i % 20) * 0.5 + i * 0.05 for i in range(200)])

    def test_entry_start_blocks_earlier_entries_and_still_fetches_from_start(self):
        closes = self._wavy()
        first, cut = closes[0]["date"], closes[100]["date"]
        with patch("backtest.market_data.get_history", return_value=closes) as mock_history:
            full = backtest.run_backtest(["AAA"], first, "2024-08-01")
            late = backtest.run_backtest(["AAA"], first, "2024-08-01", entry_start=cut)
        self.assertTrue(any(t["entry_date"] < cut for t in full["trades"]))  # 막을 대상이 실제로 있었다
        self.assertGreater(len(late["trades"]), 0)
        self.assertTrue(all(t["entry_date"] >= cut for t in late["trades"]))
        manual = simulate_trend_strategy(closes, "10", "3", "3", "120", "0", entry_allowed=lambda i, d: d >= cut)
        key = lambda t: (t["entry_date"], t["exit_date"], t["r_multiple"])  # noqa: E731
        self.assertEqual(sorted(map(key, late["trades"])), sorted(map(key, manual)))
        # 시세 조회 범위는 그대로다 — entry_start 이전 구간은 이동평균 준비에 쓴다
        self.assertEqual(mock_history.call_args_list[-1].args, ("AAA", first, "2024-08-01"))

    def test_entry_start_equal_to_start_changes_nothing(self):
        closes = self._wavy()
        first = closes[0]["date"]
        with patch("backtest.market_data.get_history", return_value=closes):
            full = backtest.run_backtest(["AAA"], first, "2024-08-01")
            same = backtest.run_backtest(["AAA"], first, "2024-08-01", entry_start=first)
        self.assertEqual(same, full)

    def test_entry_start_is_validated_before_fetching(self):
        bad_values = ("2023-12-31", "2024-08-01", "2024-09-01", "20240301", "2024-13-01", "2024-3-1", "", 20240301)
        with patch("backtest.market_data.get_history") as mock_history:
            for bad in bad_values:
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    backtest.run_backtest(["AAA"], "2024-01-01", "2024-08-01", entry_start=bad)
        mock_history.assert_not_called()

    def test_cli_entry_start_is_passed_through(self):
        closes = self._wavy()
        first, cut = closes[0]["date"], closes[100]["date"]
        out = io.StringIO()
        with patch("backtest.market_data.get_history", return_value=closes), contextlib.redirect_stdout(out):
            code = backtest.main(["run", "--ticker", "AAA", "--start", first, "--end", "2024-08-01", "--entry-start", cut])
        self.assertEqual(code, 0)
        trades = json.loads(out.getvalue())["trades"]
        self.assertGreater(len(trades), 0)
        self.assertTrue(all(t["entry_date"] >= cut for t in trades))

    def test_cli_entry_start_out_of_range_is_a_clean_error(self):
        stderr = io.StringIO()
        with patch("backtest.market_data.get_history") as mock_history, contextlib.redirect_stderr(stderr):
            code = backtest.main(
                ["run", "--ticker", "AAA", "--start", "2024-01-01", "--end", "2024-08-01", "--entry-start", "2024-09-01"]
            )
        self.assertEqual(code, 1)
        self.assertIn("entry_start", stderr.getvalue())
        mock_history.assert_not_called()


def _wavy_closes(n_days: int, start_date: str = "2022-01-01") -> list[dict]:
    """진입 신호가 여러 번 나오도록 사인파를 얹은 결정론적 가격 시계열."""
    import math
    from datetime import date, timedelta

    first = date.fromisoformat(start_date)
    return [
        {"date": (first + timedelta(days=i)).isoformat(), "close": f"{100 + 10 * math.sin(i / 6) + i * 0.05:.2f}"}
        for i in range(n_days)
    ]


class TestSignificanceIntegration(unittest.TestCase):
    """백테스트 결과에 "우연이 아닌가"를 따지는 significance가 붙는지 (다중검정 보정, backtest_stats 연동)."""

    def setUp(self):
        patcher = patch("backtest.market_data.get_history", side_effect=lambda *_a, **_k: _wavy_closes(900))
        self.mock_history = patcher.start()
        self.addCleanup(patcher.stop)

    def test_run_adds_significance_computed_from_the_accepted_trades(self):
        result = backtest.run_backtest(["AAA"], "2022-01-01", "2024-06-01")
        self.assertGreater(result["n_trades"], 5)
        expected = backtest.backtest_stats.assess_r_multiples([t["r_multiple"] for t in result["trades"]])
        self.assertEqual(result["significance"], expected)
        self.assertEqual(result["significance"]["status"], "ok")
        self.assertEqual(result["significance"]["n_trials"], 1)

    def test_existing_output_keys_are_unchanged_and_trades_stay_last(self):
        result = backtest.run_backtest(["AAA"], "2022-01-01", "2024-06-01")
        self.assertEqual(
            list(result),
            [
                "n_trades",
                "wins",
                "win_rate_pct",
                "total_return_pct",
                "skipped_for_heat_limit",
                "significance",
                "significance_by_month",
                "trades",
            ],
        )

    def test_run_adds_month_clustered_significance_from_exit_months(self):
        result = backtest.run_backtest(["AAA", "BBB"], "2022-01-01", "2024-06-01")
        by_month = result["significance_by_month"]
        trades = result["trades"]
        expected = backtest.backtest_stats.assess_clustered(
            [t["r_multiple"] for t in trades], [t["exit_date"][:7] for t in trades], grouping="청산 월"
        )
        self.assertEqual(by_month, expected)
        self.assertEqual(by_month["n_trades"], result["n_trades"])
        self.assertEqual(by_month["n_groups"], len({t["exit_date"][:7] for t in trades}))
        self.assertLess(by_month["n_groups"], by_month["n_trades"])  # 같은 달 거래는 하나로 묶인다
        self.assertIn("min_groups_for_95pct", by_month)

    def test_n_trials_is_passed_to_the_month_clustered_block_too(self):
        by_month = backtest.run_backtest(["AAA"], "2022-01-01", "2024-06-01", n_trials=64)["significance_by_month"]
        self.assertEqual(by_month["n_trials"], 64)
        self.assertGreater(float(by_month["benchmark_sharpe"]), 0)

    def test_month_clustered_block_is_insufficient_when_trades_fall_in_few_months(self):
        # 거래는 충분해도 청산 월이 5개 미만이면 월 묶음 검정은 계산하지 않는다 — 예외 없이 이유와 함께 표시.
        trades = [{"r_multiple": str(r), "exit_date": f"2024-0{1 + i % 3}-15"} for i, r in enumerate([2, -1, 3, -1, 2, -1, 1, -1, 2, -1])]
        by_month = backtest._significance_by_month(trades)
        self.assertEqual((by_month["status"], by_month["n_trades"], by_month["n_groups"]), ("insufficient_data", 10, 3))
        self.assertIn("묶음이 5개 미만", by_month["reason"])
        self.assertEqual(by_month["grouping"], "청산 월")
        self.assertEqual(backtest.backtest_stats.assess_r_multiples([t["r_multiple"] for t in trades])["status"], "ok")  # 거래 단위는 계산됨

    def test_month_clustered_block_for_no_trades(self):
        by_month = backtest._significance_by_month([])
        self.assertEqual((by_month["status"], by_month["n_trades"], by_month["n_groups"]), ("insufficient_data", 0, 0))

    def test_walk_forward_overall_has_month_clustered_significance(self):
        result = backtest.run_walk_forward(["AAA", "BBB"], "2022-01-01", "2024-06-01")
        overall = result["overall_out_of_sample"]
        self.assertEqual(overall["significance_by_month"]["grouping"], "청산 월")
        self.assertEqual(overall["significance_by_month"]["n_trades"], overall["n_trades"])
        self.assertEqual(overall["significance_by_month"]["n_trials"], 1)

    def test_n_trials_deflates_the_probability(self):
        one = backtest.run_backtest(["AAA"], "2022-01-01", "2024-06-01")["significance"]
        many = backtest.run_backtest(["AAA"], "2022-01-01", "2024-06-01", n_trials=64)["significance"]
        self.assertEqual(many["n_trials"], 64)
        self.assertEqual(one["psr_vs_zero"], many["psr_vs_zero"])
        self.assertLessEqual(float(many["deflated_probability"]), float(one["deflated_probability"]))
        self.assertGreater(float(many["benchmark_sharpe"]), 0)

    def test_heat_limit_changes_which_trades_are_assessed(self):
        free = backtest.run_backtest(["AAA", "BBB", "CCC"], "2022-01-01", "2024-06-01")
        limited = backtest.run_backtest(["AAA", "BBB", "CCC"], "2022-01-01", "2024-06-01", max_heat_pct="1")
        self.assertGreater(limited["skipped_for_heat_limit"], 0)
        self.assertEqual(limited["significance"]["n_trades"], limited["n_trades"])
        self.assertLess(limited["n_trades"], free["n_trades"])

    def test_invalid_n_trials_is_rejected_before_fetching(self):
        for bad in (0, -1, 1.5, True, "3"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                backtest.run_backtest(["AAA"], "2022-01-01", "2024-06-01", n_trials=bad)
        self.mock_history.assert_not_called()

    def test_cli_n_trials_flag(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = backtest.main(["run", "--ticker", "AAA", "--start", "2022-01-01", "--end", "2024-06-01", "--n-trials", "16"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["significance"]["n_trials"], 16)

    def test_cli_rejects_invalid_n_trials(self):
        with contextlib.redirect_stderr(io.StringIO()):
            code = backtest.main(["run", "--ticker", "AAA", "--start", "2022-01-01", "--end", "2024-06-01", "--n-trials", "0"])
        self.assertEqual(code, 1)
        self.mock_history.assert_not_called()

    def test_walk_forward_reports_selection_check_per_window_and_overall_significance(self):
        result = backtest.run_walk_forward(["AAA", "BBB"], "2022-01-01", "2024-06-01")
        self.assertGreaterEqual(len(result["windows"]), 2)
        for w in result["windows"]:
            check = w["in_sample_selection_check"]
            self.assertEqual(check["n_trials"], len(DEFAULT_WALK_FORWARD_PARAM_GRID))
            if check["status"] == "ok":
                self.assertIn(check["verdict"], ("no_evidence", "promising", "significant"))
                self.assertGreaterEqual(float(check["expected_max_sharpe_if_no_edge"]), 0)
        self.assertEqual(result["overall_out_of_sample"]["significance"]["n_trials"], 1)  # out-of-sample에는 선택이 없다
        self.assertEqual(result["overall_out_of_sample"]["significance"]["n_trades"], result["overall_out_of_sample"]["n_trades"])

    def test_walk_forward_single_combo_grid_has_one_trial(self):
        grid = [{"sma_window": "5", "stop_pct": "8", "target_r_multiple": "2", "max_hold_days": "30"}]
        result = backtest.run_walk_forward(["AAA"], "2022-01-01", "2024-06-01", param_grid=grid)
        for w in result["windows"]:
            self.assertEqual(w["in_sample_selection_check"]["n_trials"], 1)
            if w["in_sample_selection_check"]["status"] == "ok":
                self.assertEqual(w["in_sample_selection_check"]["expected_max_sharpe_if_no_edge"], "0.000")

    def test_selection_check_marks_flat_data_as_insufficient(self):
        self.mock_history.side_effect = lambda *_a, **_k: _closes([100] * 900, start_date="2022-01-01")
        result = backtest.run_walk_forward(["AAA"], "2022-01-01", "2024-06-01")
        for w in result["windows"]:
            self.assertEqual(w["in_sample_selection_check"]["status"], "insufficient_data")
            self.assertEqual(w["in_sample_selection_check"]["n_trials"], len(DEFAULT_WALK_FORWARD_PARAM_GRID))
            self.assertIn("reason", w["in_sample_selection_check"])
        self.assertEqual(result["overall_out_of_sample"]["significance"]["status"], "insufficient_data")

    def test_selection_check_uses_the_whole_grid_for_the_trial_spread(self):
        # 같은 거래라도 시행들 Sharpe가 넓게 퍼져 있으면 기대 최대 Sharpe가 커져 확률이 낮아진다.
        trades = [{"r_multiple": str(r)} for r in [3, -1, -1, 3, -1, 2, -1, 3, -1, -1, 3, -1]]
        tight = backtest._selection_check(trades, [0.30, 0.31, 0.29, 0.30])
        wide = backtest._selection_check(trades, [0.30, -0.6, 0.9, -0.3])
        self.assertLess(float(wide["deflated_probability"]), float(tight["deflated_probability"]))
        self.assertGreater(float(wide["expected_max_sharpe_if_no_edge"]), float(tight["expected_max_sharpe_if_no_edge"]))


class TestExpandGrid(unittest.TestCase):
    def test_cartesian_product_with_defaults_for_omitted_axes(self):
        grid = backtest.expand_grid({"sma_window": ["10", "20", "50"], "stop_pct": ["3", "5"]})
        self.assertEqual(len(grid), 6)
        self.assertEqual(grid[0], {"sma_window": "10", "stop_pct": "3", "target_r_multiple": "3", "max_hold_days": "120"})
        self.assertEqual({g["sma_window"] for g in grid}, {"10", "20", "50"})
        self.assertEqual({g["target_r_multiple"] for g in grid}, {"3"})  # 생략한 축은 기본값 고정
        self.assertEqual({tuple(sorted(g.items())) for g in grid}.__len__(), 6)  # 조합이 모두 다르다
        # 순서는 결정적이고 키 순서(sma→stop→target→hold) 기준으로 마지막 축이 가장 빨리 변한다.
        self.assertEqual([g["stop_pct"] for g in grid], ["3", "5", "3", "5", "3", "5"])

    def test_numbers_become_strings_and_all_four_axes_multiply(self):
        grid = backtest.expand_grid(
            {"sma_window": [10, 20], "stop_pct": [3.5], "target_r_multiple": ["2", "3"], "max_hold_days": [60, 120, 252]}
        )
        self.assertEqual(len(grid), 2 * 1 * 2 * 3)
        self.assertEqual({g["stop_pct"] for g in grid}, {"3.5"})
        self.assertTrue(all(isinstance(v, str) for g in grid for v in g.values()))
        backtest._validate_param_grid(grid)  # 만들어진 조합은 walk-forward와 같은 형식 검증을 통과한다

    def test_single_combination(self):
        self.assertEqual(
            backtest.expand_grid({"stop_pct": ["8"]}),
            [{"sma_window": "10", "stop_pct": "8", "target_r_multiple": "3", "max_hold_days": "120"}],
        )

    def test_rejects_malformed_ranges(self):
        cases = [
            ({}, "비어 있지 않은"),
            ([], "비어 있지 않은"),
            ("abc", "비어 있지 않은"),
            ({"sma": ["10"]}, "알 수 없는 키"),
            ({"sma_window": []}, "비어 있지 않은 배열"),
            ({"sma_window": "10"}, "비어 있지 않은 배열"),
            ({"sma_window": [True]}, "유효한 숫자가 아닌"),
            ({"sma_window": ["x"]}, "유효한 숫자가 아닌"),
            ({"sma_window": [float("nan")]}, "유효한 숫자가 아닌"),
            ({"sma_window": ["10", 10]}, "중복"),
            ({"stop_pct": ["3", "3.0", "3"]}, "중복"),
        ]
        for ranges, message in cases:
            with self.subTest(ranges=ranges), self.assertRaisesRegex(ValueError, message):
                backtest.expand_grid(ranges)

    def test_rejects_oversized_product_before_building_it(self):
        with patch.object(backtest, "MAX_SWEEP_COMBOS", 5):
            with self.assertRaisesRegex(ValueError, "최대 5개.*받은 개수: 6"):
                backtest.expand_grid({"sma_window": ["10", "20", "30"], "stop_pct": ["3", "5"]})
            self.assertEqual(len(backtest.expand_grid({"sma_window": ["10", "20", "30"], "stop_pct": ["3"]})), 3)


class TestSweep(unittest.TestCase):
    GRID = [
        {"sma_window": "10", "stop_pct": "3", "target_r_multiple": "3", "max_hold_days": "120"},
        {"sma_window": "5", "stop_pct": "8", "target_r_multiple": "2", "max_hold_days": "30"},
        {"sma_window": "20", "stop_pct": "5", "target_r_multiple": "2", "max_hold_days": "60"},
        {"sma_window": "10", "stop_pct": "5", "target_r_multiple": "3", "max_hold_days": "60"},
    ]

    def setUp(self):
        data = {"AAA": _wavy_closes(900), "BBB": _wavy_closes(900, "2022-01-20")}
        patcher = patch("backtest.market_data.get_history", side_effect=lambda t, *_a, **_k: data[t])
        self.mock_history = patcher.start()
        self.addCleanup(patcher.stop)

    def _sweep(self, **kwargs):
        return backtest.run_sweep(["AAA", "BBB"], "2022-01-01", "2024-06-01", param_grid=self.GRID, **kwargs)

    def _independent_runs(self):
        """조합마다 run_backtest를 따로 돌려 얻은 결과 — sweep의 내부 계산과 독립적인 기준값."""
        runs = []
        for params in self.GRID:
            r = backtest.run_backtest(
                ["AAA", "BBB"], "2022-01-01", "2024-06-01",
                sma_window=params["sma_window"], stop_pct=params["stop_pct"],
                target_r_multiple=params["target_r_multiple"], max_hold_days=params["max_hold_days"],
            )
            runs.append(r)
        return runs

    def test_records_the_trial_count_and_a_pasteable_record_line(self):
        result = self._sweep()
        self.assertEqual((result["n_combos"], result["prior_trials"], result["n_trials"]), (4, 0, 4))
        self.assertIn("시행 수 4개 = 이번 스윕 4개 + 이전 0개", result["record"])
        self.assertIn("2종목, 2022-01-01~2024-06-01", result["record"])
        self.assertIn("reports/tuning-log.md", result["record"])
        self.assertEqual(result["tickers"], ["AAA", "BBB"])
        self.assertEqual(result["period"], {"start": "2022-01-01", "end": "2024-06-01"})

    def test_ranking_matches_independent_runs_ordered_by_numeric_return(self):
        runs = self._independent_runs()
        result = self._sweep(top=10)
        returns = [Decimal(r["total_return_pct"]) for r in runs]
        expected_order = sorted(range(4), key=lambda i: returns[i], reverse=True)
        self.assertEqual([e["params"] for e in result["ranking"]], [self.GRID[i] for i in expected_order])
        self.assertEqual([e["rank"] for e in result["ranking"]], [1, 2, 3, 4])
        for entry, i in zip(result["ranking"], expected_order, strict=True):
            self.assertEqual(
                (entry["n_trades"], entry["win_rate_pct"], entry["total_return_pct"]),
                (runs[i]["n_trades"], runs[i]["win_rate_pct"], runs[i]["total_return_pct"]),
            )
        self.assertFalse(result["ranking_truncated"])
        self.assertEqual(result["ranked_by"], "total_return_pct")

    def test_top_truncates_the_ranking_but_not_the_trial_count(self):
        result = self._sweep(top=2)
        self.assertEqual(len(result["ranking"]), 2)
        self.assertTrue(result["ranking_truncated"])
        self.assertEqual(result["n_trials"], 4)
        self.assertEqual(result["best"]["significance"]["n_trials"], 4)

    def test_best_significance_uses_the_measured_sharpe_dispersion_of_every_combo(self):
        runs = self._independent_runs()
        sharpes = [backtest.backtest_stats.trade_sharpe([float(t["r_multiple"]) for t in r["trades"]]) for r in runs]
        result = self._sweep()
        best_i = max(range(4), key=lambda i: Decimal(runs[i]["total_return_pct"]))
        best_r = [float(t["r_multiple"]) for t in runs[best_i]["trades"]]
        expected = backtest.backtest_stats.assess_r_multiples(best_r, trial_sharpes=sharpes)
        self.assertEqual(result["best"]["significance"], expected)
        self.assertEqual(result["best"]["params"], self.GRID[best_i])
        self.assertEqual(result["best"]["total_return_pct"], runs[best_i]["total_return_pct"])
        self.assertIn("실측", result["best"]["significance"]["trial_sharpe_std_basis"])
        self.assertEqual(result["best"]["significance_by_month"]["n_trials"], 4)
        summary = result["trial_sharpe_summary"]
        self.assertEqual(
            (summary["min"], summary["median"], summary["max"]),
            (f"{min(sharpes):.3f}", f"{statistics.median(sharpes):.3f}", f"{max(sharpes):.3f}"),
        )
        self.assertEqual(summary["std"], f"{statistics.stdev(sharpes):.3f}")

    def test_prior_trials_accumulate_and_deflate_further(self):
        fresh = self._sweep()
        cumulative = self._sweep(prior_trials=96)
        self.assertEqual((cumulative["n_combos"], cumulative["prior_trials"], cumulative["n_trials"]), (4, 96, 100))
        self.assertIn("시행 수 100개 = 이번 스윕 4개 + 이전 96개", cumulative["record"])
        self.assertEqual(cumulative["best"]["significance"]["n_trials"], 100)
        self.assertEqual(cumulative["best"]["significance_by_month"]["n_trials"], 100)
        self.assertEqual(cumulative["best"]["significance"]["psr_vs_zero"], fresh["best"]["significance"]["psr_vs_zero"])
        self.assertLessEqual(
            float(cumulative["best"]["significance"]["deflated_probability"]), float(fresh["best"]["significance"]["deflated_probability"])
        )
        self.assertGreaterEqual(
            float(cumulative["best"]["significance"]["benchmark_sharpe"]), float(fresh["best"]["significance"]["benchmark_sharpe"])
        )
        self.assertIn("96개", " ".join(cumulative["notes"]))
        self.assertIn("--prior-trials", " ".join(fresh["notes"]))
        self.assertEqual(cumulative["ranking"], fresh["ranking"])  # 누적은 순위가 아니라 보정만 바꾼다

    def test_single_combo_equals_run_backtest(self):
        default = {"sma_window": "10", "stop_pct": "3", "target_r_multiple": "3", "max_hold_days": "120"}
        swept = backtest.run_sweep(["AAA", "BBB"], "2022-01-01", "2024-06-01", param_grid=[default])
        run = backtest.run_backtest(["AAA", "BBB"], "2022-01-01", "2024-06-01")
        self.assertEqual((swept["n_trials"], swept["best"]["n_trades"], swept["best"]["total_return_pct"]), (1, run["n_trades"], run["total_return_pct"]))
        for key in ("psr_vs_zero", "deflated_probability", "benchmark_sharpe", "verdict"):
            self.assertEqual(swept["best"]["significance"][key], run["significance"][key], key)
        self.assertIsNone(swept["trial_sharpe_summary"]["std"])
        self.assertEqual(swept["best"]["significance_by_month"], run["significance_by_month"])

    def test_default_grid_is_the_sixteen_walk_forward_combinations(self):
        result = backtest.run_sweep(["AAA"], "2022-01-01", "2024-06-01")
        self.assertEqual((result["n_combos"], result["n_trials"]), (16, 16))

    def test_grid_ranges_expand_into_the_sweep(self):
        result = backtest.run_sweep(["AAA"], "2022-01-01", "2024-06-01", grid_ranges={"sma_window": ["5", "10", "20"], "stop_pct": ["3", "5"]})
        self.assertEqual(result["n_combos"], 6)
        self.assertEqual(result["n_trials"], 6)

    def test_prices_are_fetched_once_per_ticker_regardless_of_combo_count(self):
        self._sweep()
        self.assertEqual(self.mock_history.call_count, 2)

    def test_invalid_input_is_rejected_before_any_fetch(self):
        bad_calls = [
            {"prior_trials": -1},
            {"prior_trials": 1.5},
            {"prior_trials": True},
            {"top": 0},
            {"top": True},
            {"grid_ranges": {"nope": ["1"]}},
            {"param_grid": [{"sma_window": "10"}]},
            {"param_grid": self.GRID, "grid_ranges": {"stop_pct": ["3"]}},
        ]
        for kwargs in bad_calls:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                backtest.run_sweep(["AAA"], "2022-01-01", "2024-06-01", **{"param_grid": None, **kwargs} if "param_grid" not in kwargs else kwargs)
        with patch.object(backtest, "MAX_SWEEP_COMBOS", 3), self.assertRaisesRegex(ValueError, "최대 3개"):
            backtest.run_sweep(["AAA"], "2022-01-01", "2024-06-01", param_grid=self.GRID)
        with self.assertRaises(ValueError):
            backtest.run_sweep([], "2022-01-01", "2024-06-01")
        self.mock_history.assert_not_called()

    def test_every_combination_with_too_few_trades_is_reported_not_crashed(self):
        self.mock_history.side_effect = lambda *_a, **_k: _closes([100] * 900, start_date="2022-01-01")
        result = self._sweep()
        self.assertEqual(result["best"]["significance"]["status"], "insufficient_data")
        self.assertEqual(result["best"]["significance"]["n_trials"], 4)
        self.assertEqual(result["n_trials"], 4)

    def test_sweep_can_be_called_directly_with_histories_and_validates_on_its_own(self):
        # run_sweep 없이 시세를 직접 넘겨 쓰는 호출자도 같은 방어를 받는다.
        histories = {"AAA": _wavy_closes(900)}
        result = backtest.sweep(histories, "2022-01-01", "2024-06-01", param_grid=self.GRID, prior_trials=6)
        self.assertEqual((result["n_combos"], result["n_trials"], result["tickers"]), (4, 10, ["AAA"]))
        for kwargs in ({"top": 0}, {"top": True}, {"top": 2.0}, {"prior_trials": -1}, {"prior_trials": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                backtest.sweep(histories, "2022-01-01", "2024-06-01", param_grid=self.GRID, **kwargs)
        with patch.object(backtest, "MAX_SWEEP_COMBOS", 3), self.assertRaisesRegex(ValueError, "최대 3개"):
            backtest.sweep(histories, "2022-01-01", "2024-06-01", param_grid=self.GRID)
        self.mock_history.assert_not_called()  # 시세를 넘겼으니 조회하지 않는다

    def test_cli_sweep_prints_json_and_honors_options(self):
        stdout = io.StringIO()
        argv = [
            "sweep", "--tickers", '["AAA", "BBB"]', "--start", "2022-01-01", "--end", "2024-06-01",
            "--grid-ranges", '{"sma_window": ["5", "10"], "stop_pct": ["3", "5"]}', "--prior-trials", "12", "--top", "2", "--friction-pct", "0.1",
        ]
        with contextlib.redirect_stdout(stdout):
            code = backtest.main(argv)
        self.assertEqual(code, 0)
        data = json.loads(stdout.getvalue())
        self.assertEqual((data["n_combos"], data["prior_trials"], data["n_trials"]), (4, 12, 16))
        self.assertEqual(len(data["ranking"]), 2)
        self.assertIn("시행 수 16개 = 이번 스윕 4개 + 이전 12개", data["record"])

    def test_cli_sweep_with_param_grid_and_single_ticker(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = backtest.main(["sweep", "--ticker", "AAA", "--start", "2022-01-01", "--end", "2024-06-01", "--param-grid", json.dumps(self.GRID)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["n_trials"], 4)

    def test_cli_sweep_errors_return_one_and_grid_options_are_exclusive(self):
        base = ["sweep", "--ticker", "AAA", "--start", "2022-01-01", "--end", "2024-06-01"]
        for extra in (["--grid-ranges", "not json"], ["--grid-ranges", '{"x": ["1"]}'], ["--prior-trials", "-2"], ["--top", "0"]):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(backtest.main(base + extra), 1)
                self.assertIn("오류:", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            backtest.main(base + ["--param-grid", "[]", "--grid-ranges", "{}"])
        self.mock_history.assert_not_called()


class TestMainDecimalExceptionHandling(unittest.TestCase):
    def test_stray_decimal_exception_is_reported_cleanly_not_raised(self):
        # 근본 원인(stop_pct<=0 검증 누락)은 이미 수정했지만, 앞으로 나올 수 있는
        # 예상 못한 Decimal 예외에 대비해 CLI가 DecimalException을 잡아 명확한
        # "오류: ..." 메시지 + 종료코드 1로 처리하는지(트레이스백으로 죽지 않는지) 확인한다.
        with patch("backtest.market_data.get_history", side_effect=DecimalException("boom")):
            code = backtest.main(["run", "--ticker", "AAPL", "--start", "2024-01-01", "--end", "2024-02-01"])
        self.assertEqual(code, 1)


class TestMainRunAndWalkForwardHappyPath(unittest.TestCase):
    """main()의 `run`/`walk-forward` 성공 경로(CLI 인자 → 함수 호출 조립 → JSON 출력)를 검증한다.

    기존 테스트는 `simulate_trend_strategy`/`aggregate_results`/`walk_forward`를 직접
    호출해 로직 자체는 검증했지만, main()이 `args.sma_window`/`args.stop_pct` 등을
    각 함수 키워드 인자로 올바르게 연결하는지, 최종적으로 stdout에 결과를 JSON으로
    출력하고 0을 반환하는지는(오류 경로만 있고 정상 경로가 없어) 검증되지 않았다.
    """

    def test_run_command_prints_result_json_and_returns_0(self):
        prices = [100 + i * 0.1 for i in range(60)]
        with patch("backtest.market_data.get_history", return_value=_closes(prices)):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = backtest.main(
                    ["run", "--tickers", '["AAPL","MSFT"]', "--start", "2024-01-01", "--end", "2024-06-01"]
                )
        self.assertEqual(code, 0)
        result = json.loads(stdout.getvalue())
        self.assertIn("total_return_pct", result)
        self.assertIn("n_trades", result)

    def test_run_command_empty_tickers_list_returns_1(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = backtest.main(["run", "--tickers", "[]", "--start", "2024-01-01", "--end", "2024-06-01"])
        self.assertEqual(code, 1)
        self.assertIn("최소 1개 이상의 티커가 필요합니다", stderr.getvalue())

    def test_walk_forward_command_prints_result_json_and_returns_0(self):
        prices = [100 + i * 0.1 for i in range(560)]
        with patch("backtest.market_data.get_history", return_value=_closes(prices, start_date="2022-01-01")):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = backtest.main(
                    [
                        "walk-forward",
                        "--tickers",
                        '["AAPL"]',
                        "--start",
                        "2022-01-01",
                        "--end",
                        "2023-07-01",
                        "--window-months",
                        "12",
                        "--step-months",
                        "6",
                    ]
                )
        self.assertEqual(code, 0)
        result = json.loads(stdout.getvalue())
        self.assertIn("windows", result)
        self.assertIn("overall_out_of_sample", result)

    def test_walk_forward_command_empty_tickers_list_returns_1(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = backtest.main(
                ["walk-forward", "--tickers", "[]", "--start", "2022-01-01", "--end", "2023-07-01"]
            )
        self.assertEqual(code, 1)
        self.assertIn("최소 1개 이상의 티커가 필요합니다", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
