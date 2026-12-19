"""tools/mcp_server.py 단위 테스트.

실제 네트워크 호출을 하지 않는다 — market_data.get_quote/get_history는 unittest.mock으로 모킹한다.
마지막의 end-to-end 테스트만 실제 서브프로세스를 띄워 stdio 프레이밍과 UTF-8 처리를 확인한다.

표준 라이브러리만 사용한다 (pytest로도 실행 가능).
실행: python -m unittest tests/test_mcp_server.py
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS_DIR))

import backtest  # noqa: E402
import backtest_stats  # noqa: E402
import market_data  # noqa: E402
import mcp_server  # noqa: E402
import trading_rigor  # noqa: E402

SERVER_PATH = TOOLS_DIR / "mcp_server.py"

POSITIONS_CONTENT = (
    "| 티커 | 상태 | 진입일 | 진입가 | 손절가 | 목표가 | 청산가 | 계좌리스크% | 최초 테제 | 비고 |\n"
    "|---|---|---|---|---|---|---|---|---|---|\n"
    "| AAPL | 보유중 | 2026-08-01 | 200 | 190 | 260 | | 1.5 | t1 | |\n"
    "| BADCO | 보유중 | 2026-08-01 | 100 | 90 | 130 | | 2 | t2 | |\n"
    "| MSFT | 청산 (2026-08-10) | 2026-07-01 | 300 | 290 | 350 | 320 | 2 | t3 | |\n"
)

# 모든 도구에 대한 정상 호출 인자 (네트워크 도구는 테스트에서 모킹한다)
VALID_CALLS: dict[str, dict] = {
    "cross_validate": {"field": "price", "values": {"A": "101.2", "B": "101.5"}},
    "position_size": {"account_size": "10000", "risk_pct": "1", "entry": "100", "stop": "95"},
    "kelly_criterion": {"win_rate_pct": "55", "avg_win": "200", "avg_loss": "100"},
    "risk_reward": {"entry": "100", "stop": "95", "target": "115"},
    "realized_pnl": {"entry": "100", "stop": "95", "target": "115", "exit_price": "110"},
    "unrealized_pnl": {"entry": "100", "stop": "95", "target": "115", "current_price": "108"},
    "correlation": {"series_a": ["1", "2", "3", "4", "5"], "series_b": ["2", "3", "5", "4", "6"]},
    "assess_edge": {"r_multiples": ["3", "-1", "-1", "2.5", "-1", "3", "-1", "-1", "2", "1.5"]},
    "portfolio_heat": {"risk_pcts": ["1", "1.5", "2"]},
    "quote": {"ticker": "AAPL"},
    "history": {"ticker": "AAPL", "start": "2024-01-01", "end": "2024-02-01"},
    "portfolio_dashboard": {},
    "backtest_run": {"tickers": ["AAPL"], "start": "2024-01-01", "end": "2024-12-31"},
    "backtest_walk_forward": {"tickers": ["AAPL"], "start": "2022-01-01", "end": "2024-01-01"},
    "backtest_sweep": {"tickers": ["AAPL"], "start": "2022-01-01", "end": "2024-01-01"},
}

EXPECTED_TOOLS = (
    "cross_validate",
    "position_size",
    "kelly_criterion",
    "risk_reward",
    "realized_pnl",
    "unrealized_pnl",
    "correlation",
    "assess_edge",
    "portfolio_heat",
    "quote",
    "history",
    "portfolio_dashboard",
    "backtest_run",
    "backtest_walk_forward",
    "backtest_sweep",
)

NETWORK_TOOLS = {"quote", "history", "portfolio_dashboard", "backtest_run", "backtest_walk_forward", "backtest_sweep"}


def _fake_quote(ticker: str) -> dict:
    if ticker == "AAPL":
        return {"ticker": "AAPL", "price": "220.00", "as_of": "2026-08-23T00:00:00+00:00"}
    raise ValueError(f"'{ticker}'의 현재가를 조회하지 못했습니다: not found")


def request(method: str, params: dict | None = None, msg_id=1) -> dict:
    message: dict = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def call_tool(name: str, arguments: dict | None = None, modern: bool = False) -> dict:
    params: dict = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    if modern:
        params["_meta"] = {mcp_server.META_VERSION_KEY: "2026-07-28"}
    return mcp_server.handle_message(request("tools/call", params))


def tool_result(reply: dict) -> dict:
    """정상 응답(프로토콜 오류 없음)에서 result를 꺼낸다."""
    assert "error" not in reply, reply
    return reply["result"]


def tool_json(reply: dict):
    result = tool_result(reply)
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


def tool_error_text(reply: dict) -> str:
    result = tool_result(reply)
    assert result["isError"] is True, result
    return result["content"][0]["text"]


class _TempRepo(unittest.TestCase):
    """reports/ 폴더가 있는 임시 저장소를 만들고 mcp_server의 경로 상수를 그쪽으로 돌린다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.reports = self.root / "reports"
        self.reports.mkdir()
        (self.reports / "positions.md").write_text(POSITIONS_CONTENT, encoding="utf-8")
        for attr, value in (("REPO_ROOT", self.root), ("REPORTS_DIR", self.reports)):
            patcher = patch.object(mcp_server, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class TestLegacyHandshake(unittest.TestCase):
    def test_initialize_echoes_supported_version(self):
        for version in mcp_server.LEGACY_VERSIONS:
            with self.subTest(version=version):
                reply = mcp_server.handle_message(request("initialize", {"protocolVersion": version, "capabilities": {}}))
                self.assertEqual(reply["result"]["protocolVersion"], version)

    def test_initialize_falls_back_to_latest_legacy_for_unknown_version(self):
        for requested in ("1999-01-01", "2026-07-28", None, ["x"]):
            with self.subTest(requested=requested):
                reply = mcp_server.handle_message(request("initialize", {"protocolVersion": requested}))
                self.assertEqual(reply["result"]["protocolVersion"], mcp_server.LEGACY_VERSIONS[0])

    def test_initialize_result_shape(self):
        result = mcp_server.handle_message(request("initialize", {"protocolVersion": "2025-06-18"}))["result"]
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(result["serverInfo"], {"name": "ai-trader-team", "version": mcp_server.SERVER_VERSION})
        self.assertIn("읽기 전용", result["instructions"])
        self.assertNotIn("resultType", result)  # 이전 세대 클라이언트에는 modern 전용 필드를 붙이지 않는다

    def test_initialized_notification_gets_no_reply(self):
        self.assertIsNone(mcp_server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_ping(self):
        self.assertEqual(mcp_server.handle_message(request("ping")), {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_string_id_is_echoed(self):
        self.assertEqual(mcp_server.handle_message(request("ping", msg_id="abc-1"))["id"], "abc-1")

    def test_tools_work_without_initialize(self):
        # 엄격한 순서 강제는 하지 않는다 — 핸드셰이크 없이 바로 호출해도 동작한다.
        self.assertIn("tools", tool_result(mcp_server.handle_message(request("tools/list"))))

    def test_unknown_method(self):
        reply = mcp_server.handle_message(request("resources/list"))
        self.assertEqual(reply["error"]["code"], mcp_server.METHOD_NOT_FOUND)
        self.assertIn("resources/list", reply["error"]["message"])

    def test_unknown_notification_is_ignored(self):
        self.assertIsNone(mcp_server.handle_message({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}))


class TestModernEra(unittest.TestCase):
    META = {"_meta": {mcp_server.META_VERSION_KEY: "2026-07-28"}}

    def test_discover(self):
        result = tool_result(mcp_server.handle_message(request("server/discover", self.META)))
        self.assertEqual(result["resultType"], "complete")
        self.assertIn("2026-07-28", result["supportedVersions"])
        self.assertEqual(result["capabilities"]["tools"], {"listChanged": False})
        self.assertEqual(result["_meta"][mcp_server.META_SERVER_INFO_KEY]["name"], "ai-trader-team")
        self.assertGreaterEqual(result["ttlMs"], 0)
        self.assertEqual(result["cacheScope"], "public")

    def test_discover_without_meta_still_answers(self):
        # 이전 세대 클라이언트가 탐색용으로 보내도 거부하지 않는다.
        self.assertEqual(tool_result(mcp_server.handle_message(request("server/discover")))["resultType"], "complete")

    def test_unsupported_version_error(self):
        params = {"_meta": {mcp_server.META_VERSION_KEY: "1900-01-01"}}
        reply = mcp_server.handle_message(request("tools/list", params))
        self.assertEqual(reply["error"]["code"], mcp_server.UNSUPPORTED_PROTOCOL_VERSION)
        self.assertEqual(reply["error"]["data"]["requested"], "1900-01-01")
        self.assertIn("2026-07-28", reply["error"]["data"]["supported"])

    def test_tools_list_has_modern_fields(self):
        result = tool_result(mcp_server.handle_message(request("tools/list", self.META)))
        self.assertEqual(result["resultType"], "complete")
        self.assertGreaterEqual(result["ttlMs"], 0)
        self.assertEqual(result["cacheScope"], "public")

    def test_legacy_tools_list_has_no_modern_fields(self):
        result = tool_result(mcp_server.handle_message(request("tools/list")))
        for key in ("resultType", "ttlMs", "cacheScope"):
            self.assertNotIn(key, result)

    def test_tools_call_has_result_type(self):
        reply = call_tool("risk_reward", VALID_CALLS["risk_reward"], modern=True)
        self.assertEqual(tool_result(reply)["resultType"], "complete")

    def test_ping_has_result_type(self):
        self.assertEqual(tool_result(mcp_server.handle_message(request("ping", self.META))), {"resultType": "complete"})


class TestMessageValidation(unittest.TestCase):
    def test_non_object_message(self):
        for message in ([], [request("ping")], "ping", 1, None):
            with self.subTest(message=message):
                reply = mcp_server.handle_message(message)
                self.assertEqual(reply["error"]["code"], mcp_server.INVALID_REQUEST)
                self.assertIsNone(reply["id"])

    def test_missing_method_with_id(self):
        reply = mcp_server.handle_message({"jsonrpc": "2.0", "id": 7})
        self.assertEqual(reply["error"]["code"], mcp_server.INVALID_REQUEST)
        self.assertEqual(reply["id"], 7)

    def test_non_string_method(self):
        self.assertEqual(mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": 5})["error"]["code"], mcp_server.INVALID_REQUEST)

    def test_invalid_id_types(self):
        for bad_id in (None, True, 1.5, [1], {"a": 1}):
            with self.subTest(bad_id=bad_id):
                reply = mcp_server.handle_message({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
                self.assertEqual(reply["error"]["code"], mcp_server.INVALID_REQUEST)
                self.assertIsNone(reply["id"])

    def test_client_responses_are_ignored(self):
        self.assertIsNone(mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "result": {}}))
        self.assertIsNone(mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "x"}}))

    def test_params_must_be_object(self):
        for params in ([], "x", 3):
            with self.subTest(params=params):
                reply = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params})
                self.assertEqual(reply["error"]["code"], mcp_server.INVALID_PARAMS)

    def test_null_params_are_treated_as_empty(self):
        self.assertIn("tools", tool_result(mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": None})))


class TestToolListing(unittest.TestCase):
    def setUp(self):
        self.tools = tool_result(mcp_server.handle_message(request("tools/list")))["tools"]

    def test_exposed_tool_set_is_pinned(self):
        # 노출 도구 목록 고정: 새 도구를 추가하려면 이 테스트를 함께 고쳐야 하므로 리뷰에서 반드시 눈에 띈다.
        self.assertEqual(tuple(t["name"] for t in self.tools), EXPECTED_TOOLS)

    def test_valid_calls_cover_every_tool(self):
        self.assertEqual(set(VALID_CALLS), set(EXPECTED_TOOLS))

    def test_every_tool_is_annotated_read_only(self):
        for tool in self.tools:
            with self.subTest(tool=tool["name"]):
                self.assertIs(tool["annotations"]["readOnlyHint"], True)

    def test_open_world_hint_only_for_network_tools(self):
        for tool in self.tools:
            with self.subTest(tool=tool["name"]):
                self.assertEqual(tool["annotations"]["openWorldHint"], tool["name"] in NETWORK_TOOLS)

    def test_no_write_or_order_verbs_in_names(self):
        forbidden = ("order", "buy", "sell", "trade", "execute", "transfer", "withdraw", "deposit", "write", "delete", "place", "cancel", "submit")
        for tool in self.tools:
            with self.subTest(tool=tool["name"]):
                self.assertFalse(any(word in tool["name"] for word in forbidden))

    def test_names_follow_spec_charset(self):
        for tool in self.tools:
            with self.subTest(tool=tool["name"]):
                self.assertRegex(tool["name"], r"^[A-Za-z0-9_.-]{1,128}$")

    def test_names_are_unique(self):
        names = [t["name"] for t in self.tools]
        self.assertEqual(len(names), len(set(names)))

    def test_input_schemas_are_well_formed(self):
        for tool in self.tools:
            with self.subTest(tool=tool["name"]):
                schema = tool["inputSchema"]
                self.assertEqual(schema["type"], "object")
                self.assertIs(schema["additionalProperties"], False)
                self.assertTrue(set(schema.get("required", [])) <= set(schema["properties"]))
                for prop in schema["properties"].values():
                    self.assertIn("type", prop)
                    self.assertTrue(prop["description"])
                self.assertTrue(tool["title"])
                self.assertTrue(tool["description"])

    def test_required_arguments(self):
        by_name = {t["name"]: t["inputSchema"] for t in self.tools}
        self.assertEqual(by_name["position_size"]["required"], ["account_size", "risk_pct", "entry", "stop"])
        self.assertEqual(by_name["quote"]["required"], ["ticker"])
        self.assertNotIn("required", by_name["portfolio_heat"])  # 전부 선택 — 하나만 고르는 규칙은 호출 시 검증
        self.assertNotIn("required", by_name["portfolio_dashboard"])

    def test_listing_order_is_deterministic(self):
        again = tool_result(mcp_server.handle_message(request("tools/list")))["tools"]
        self.assertEqual(again, self.tools)

    def test_listing_is_json_serializable(self):
        json.dumps(self.tools)


class TestToolCallsMatchDirectFunctions(unittest.TestCase):
    def test_cross_validate(self):
        args = VALID_CALLS["cross_validate"]
        self.assertEqual(tool_json(call_tool("cross_validate", args)), trading_rigor.cross_validate("price", args["values"]))

    def test_cross_validate_warning_is_data_not_error(self):
        args = {"field": "price", "values": {"A": "100", "B": "120"}}
        result = tool_json(call_tool("cross_validate", args))
        self.assertTrue(result["warnings"])

    def test_position_size(self):
        a = VALID_CALLS["position_size"]
        expected = trading_rigor.position_size(a["account_size"], a["risk_pct"], a["entry"], a["stop"])
        self.assertEqual(tool_json(call_tool("position_size", a)), expected)

    def test_position_size_text_equals_cli_output(self):
        a = VALID_CALLS["position_size"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            trading_rigor.main(["position-size", "--account", a["account_size"], "--risk-pct", a["risk_pct"], "--entry", a["entry"], "--stop", a["stop"]])
        text = tool_result(call_tool("position_size", a))["content"][0]["text"]
        self.assertEqual(text, buf.getvalue().rstrip("\n"))

    def test_json_number_literals_are_accepted(self):
        reply = call_tool("position_size", {"account_size": 10000, "risk_pct": 1, "entry": 100, "stop": 95.5})
        self.assertEqual(tool_json(reply), trading_rigor.position_size(10000, 1, 100, 95.5))

    def test_kelly_criterion(self):
        a = VALID_CALLS["kelly_criterion"]
        self.assertEqual(tool_json(call_tool("kelly_criterion", a)), trading_rigor.kelly_criterion("55", "200", "100"))

    def test_risk_reward(self):
        self.assertEqual(tool_json(call_tool("risk_reward", VALID_CALLS["risk_reward"])), trading_rigor.risk_reward("100", "95", "115"))

    def test_realized_pnl(self):
        self.assertEqual(tool_json(call_tool("realized_pnl", VALID_CALLS["realized_pnl"])), trading_rigor.realized_pnl("100", "95", "115", "110"))

    def test_unrealized_pnl(self):
        self.assertEqual(tool_json(call_tool("unrealized_pnl", VALID_CALLS["unrealized_pnl"])), trading_rigor.unrealized_pnl("100", "95", "115", "108"))

    def test_correlation(self):
        a = VALID_CALLS["correlation"]
        self.assertEqual(tool_json(call_tool("correlation", a)), trading_rigor.correlation(a["series_a"], a["series_b"]))

    def test_portfolio_heat_from_risk_pcts(self):
        result = tool_json(call_tool("portfolio_heat", {"risk_pcts": ["1", "1.5", "2"], "max_heat_pct": "4"}))
        self.assertEqual(result["total_risk_pct"], "4.5")
        self.assertTrue(result["over_limit"])  # 경고는 오류가 아니라 데이터다
        self.assertTrue(result["warnings"])

    def test_portfolio_heat_default_limit_is_six(self):
        self.assertEqual(tool_json(call_tool("portfolio_heat", {"risk_pcts": ["1"]}))["max_heat_pct"], "6")


class TestMarketDataTools(unittest.TestCase):
    def test_quote(self):
        with patch.object(market_data, "get_quote", side_effect=_fake_quote):
            result = tool_json(call_tool("quote", {"ticker": "AAPL"}))
        self.assertEqual(result["price"], "220.00")

    def test_quote_failure_is_tool_error(self):
        with patch.object(market_data, "get_quote", side_effect=_fake_quote):
            text = tool_error_text(call_tool("quote", {"ticker": "NOPE"}))
        self.assertIn("조회하지 못했습니다", text)

    def test_history(self):
        rows = [{"date": "2024-01-02", "close": "185.64"}, {"date": "2024-01-03", "close": "184.25"}]
        with patch.object(market_data, "get_history", return_value=rows) as mock_history:
            result = tool_json(call_tool("history", {"ticker": "AAPL", "start": "2024-01-01", "end": "2024-02-01"}))
        self.assertEqual(result, rows)
        mock_history.assert_called_once_with("AAPL", "2024-01-01", "2024-02-01")

    def test_history_requires_all_arguments(self):
        self.assertIn("필수 인자 'end'", tool_error_text(call_tool("history", {"ticker": "AAPL", "start": "2024-01-01"})))


class TestPortfolioTools(_TempRepo):
    def test_heat_from_positions_file(self):
        result = tool_json(call_tool("portfolio_heat", {"positions_file": "reports/positions.md"}))
        self.assertEqual(result["n_positions"], 2)  # 청산된 MSFT 제외
        self.assertEqual(result["total_risk_pct"], "3.5")
        self.assertFalse(result["over_limit"])

    def test_heat_from_positions_file_with_lower_limit(self):
        result = tool_json(call_tool("portfolio_heat", {"positions_file": "reports/positions.md", "max_heat_pct": "3"}))
        self.assertTrue(result["over_limit"])

    def test_heat_with_empty_ledger_is_zero_not_error(self):
        (self.reports / "empty.md").write_text(
            "| 티커 | 상태 | 진입일 | 진입가 | 손절가 | 목표가 | 청산가 | 계좌리스크% | 최초 테제 | 비고 |\n|---|---|---|---|---|---|---|---|---|---|\n",
            encoding="utf-8",
        )
        result = tool_json(call_tool("portfolio_heat", {"positions_file": "reports/empty.md"}))
        self.assertEqual((result["n_positions"], result["total_risk_pct"]), (0, "0"))

    def test_heat_requires_exactly_one_source(self):
        both = {"risk_pcts": ["1"], "positions_file": "reports/positions.md"}
        for args in (both, {}, {"max_heat_pct": "6"}):
            with self.subTest(args=args):
                self.assertIn("정확히 하나", tool_error_text(call_tool("portfolio_heat", args)))

    def test_heat_rejects_empty_risk_list(self):
        self.assertIn("최소 1개", tool_error_text(call_tool("portfolio_heat", {"risk_pcts": []})))

    def test_dashboard_partial_failure_is_data(self):
        with patch.object(market_data, "get_quote", side_effect=_fake_quote):
            result = tool_json(call_tool("portfolio_dashboard", {}))
        self.assertEqual((result["n_positions"], result["n_quoted"]), (2, 1))
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["portfolio_heat"]["total_risk_pct"], "3.5")
        self.assertEqual(result["positions"][0]["ticker"], "AAPL")

    def test_dashboard_defaults_to_reports_positions(self):
        with patch.object(market_data, "get_quote", side_effect=_fake_quote):
            default = tool_json(call_tool("portfolio_dashboard", {}))
            explicit = tool_json(call_tool("portfolio_dashboard", {"positions_file": "reports/positions.md"}))
        # as_of(조회 시각)는 호출마다 다르지 않도록 모킹돼 있으므로 전체가 같아야 한다.
        self.assertEqual(default, explicit)

    def test_missing_ledger_is_tool_error_without_path_leak(self):
        text = tool_error_text(call_tool("portfolio_dashboard", {"positions_file": "reports/nope.md"}))
        self.assertIn("FileNotFoundError", text)
        self.assertNotIn(str(self.root), text)

    def test_ledger_without_table_error_hides_local_path(self):
        (self.reports / "broken.md").write_text("표가 없는 파일\n", encoding="utf-8")
        text = tool_error_text(call_tool("portfolio_heat", {"positions_file": "reports/broken.md"}))
        self.assertIn("원장 표 헤더", text)
        self.assertIn("<repo>", text)
        self.assertNotIn(str(self.root), text)


class TestPathRestriction(_TempRepo):
    def _heat(self, path: str) -> dict:
        return call_tool("portfolio_heat", {"positions_file": path})

    def test_relative_path_inside_reports_is_allowed(self):
        self.assertEqual(tool_json(self._heat("reports/positions.md"))["n_positions"], 2)

    def test_absolute_path_inside_reports_is_allowed(self):
        self.assertEqual(tool_json(self._heat(str(self.reports / "positions.md")))["n_positions"], 2)

    def test_parent_traversal_is_rejected(self):
        (self.root / "outside.md").write_text(POSITIONS_CONTENT, encoding="utf-8")
        for path in ("../outside.md", "reports/../outside.md", "reports/../../outside.md"):
            with self.subTest(path=path):
                self.assertIn("reports/ 폴더 안", tool_error_text(self._heat(path)))

    def test_absolute_path_outside_reports_is_rejected(self):
        outside = self.root / "outside.md"
        outside.write_text(POSITIONS_CONTENT, encoding="utf-8")
        self.assertIn("reports/ 폴더 안", tool_error_text(self._heat(str(outside))))

    def test_sibling_folder_with_same_prefix_is_rejected(self):
        evil = self.root / "reports_evil"
        evil.mkdir()
        (evil / "x.md").write_text(POSITIONS_CONTENT, encoding="utf-8")
        self.assertIn("reports/ 폴더 안", tool_error_text(self._heat("reports_evil/x.md")))

    def test_non_markdown_file_is_rejected(self):
        (self.reports / "positions.txt").write_text(POSITIONS_CONTENT, encoding="utf-8")
        self.assertIn("reports/ 폴더 안", tool_error_text(self._heat("reports/positions.txt")))

    def test_dashboard_applies_the_same_restriction(self):
        (self.root / "outside.md").write_text(POSITIONS_CONTENT, encoding="utf-8")
        self.assertIn("reports/ 폴더 안", tool_error_text(call_tool("portfolio_dashboard", {"positions_file": "../outside.md"})))

    def test_symlink_escaping_reports_is_rejected(self):
        outside = self.root / "outside.md"
        outside.write_text(POSITIONS_CONTENT, encoding="utf-8")
        try:
            os.symlink(outside, self.reports / "link.md")
        except (OSError, NotImplementedError):
            self.skipTest("이 환경에서는 심볼릭 링크를 만들 수 없음 (Windows 권한 등)")
        self.assertIn("reports/ 폴더 안", tool_error_text(self._heat("reports/link.md")))

    def test_nul_byte_path_is_a_tool_error_not_a_crash(self):
        result = tool_result(self._heat("reports/a\0.md"))
        self.assertTrue(result["isError"])

    def test_relative_path_resolves_against_repo_root_not_cwd(self):
        with tempfile.TemporaryDirectory() as elsewhere:
            previous = os.getcwd()
            os.chdir(elsewhere)
            try:
                self.assertEqual(tool_json(self._heat("reports/positions.md"))["n_positions"], 2)
            finally:
                os.chdir(previous)


class TestInputValidation(unittest.TestCase):
    def test_missing_required_argument(self):
        self.assertIn("필수 인자 'stop'", tool_error_text(call_tool("position_size", {"account_size": "1", "risk_pct": "1", "entry": "1"})))

    def test_none_for_required_argument_counts_as_missing(self):
        args = {**VALID_CALLS["risk_reward"], "target": None}
        self.assertIn("필수 인자 'target'", tool_error_text(call_tool("risk_reward", args)))

    def test_unknown_argument(self):
        text = tool_error_text(call_tool("risk_reward", {**VALID_CALLS["risk_reward"], "leverage": "5"}))
        self.assertIn("알 수 없는 인자: leverage", text)
        self.assertIn("허용:", text)

    def test_none_for_optional_argument_is_dropped(self):
        result = tool_json(call_tool("portfolio_heat", {"risk_pcts": ["1"], "positions_file": None, "max_heat_pct": None}))
        self.assertEqual(result["max_heat_pct"], "6")

    def test_missing_arguments_object_means_empty(self):
        self.assertIn("필수 인자", tool_error_text(call_tool("quote")))

    def test_number_rejects_non_numeric_values(self):
        for bad in ("abc", "", True, False, {"a": 1}, [1], "1,000"):
            with self.subTest(bad=bad):
                text = tool_error_text(call_tool("risk_reward", {**VALID_CALLS["risk_reward"], "entry": bad}))
                self.assertIn("entry", text)

    def test_number_rejects_nan_and_infinity(self):
        for bad in ("NaN", "Infinity", "-Infinity", float("nan"), float("inf")):
            with self.subTest(bad=bad):
                self.assertIn("NaN/Infinity", tool_error_text(call_tool("risk_reward", {**VALID_CALLS["risk_reward"], "entry": bad})))

    def test_text_must_be_string(self):
        self.assertIn("ticker", tool_error_text(call_tool("quote", {"ticker": 123})))

    def test_numbers_must_be_array_of_numbers(self):
        self.assertIn("series_a", tool_error_text(call_tool("correlation", {**VALID_CALLS["correlation"], "series_a": "1,2,3"})))
        self.assertIn("series_a[1]", tool_error_text(call_tool("correlation", {**VALID_CALLS["correlation"], "series_a": ["1", "x", "3"]})))

    def test_number_map_must_be_object_of_numbers(self):
        self.assertIn("values", tool_error_text(call_tool("cross_validate", {"field": "price", "values": ["1", "2"]})))
        self.assertIn("values['B']", tool_error_text(call_tool("cross_validate", {"field": "price", "values": {"A": "1", "B": "oops"}})))

    def test_domain_error_is_tool_error_with_message(self):
        text = tool_error_text(call_tool("position_size", {**VALID_CALLS["position_size"], "stop": "100"}))
        self.assertIn("손절 폭이 0", text)

    def test_kelly_domain_error(self):
        self.assertIn("승률", tool_error_text(call_tool("kelly_criterion", {**VALID_CALLS["kelly_criterion"], "win_rate_pct": "100"})))


class TestProtocolLevelToolErrors(unittest.TestCase):
    def test_unknown_tool_is_protocol_error(self):
        reply = call_tool("place_order", {"ticker": "AAPL"})
        self.assertEqual(reply["error"]["code"], mcp_server.INVALID_PARAMS)
        self.assertIn("Unknown tool: place_order", reply["error"]["message"])

    def test_name_must_be_string(self):
        for name in (None, 5, ["quote"]):
            with self.subTest(name=name):
                reply = mcp_server.handle_message(request("tools/call", {"name": name, "arguments": {}}))
                self.assertEqual(reply["error"]["code"], mcp_server.INVALID_PARAMS)

    def test_missing_name(self):
        self.assertEqual(mcp_server.handle_message(request("tools/call", {}))["error"]["code"], mcp_server.INVALID_PARAMS)

    def test_arguments_must_be_object(self):
        for arguments in ([], "x", 3):
            with self.subTest(arguments=arguments):
                reply = mcp_server.handle_message(request("tools/call", {"name": "quote", "arguments": arguments}))
                self.assertEqual(reply["error"]["code"], mcp_server.INVALID_PARAMS)


class TestUnexpectedFailures(unittest.TestCase):
    def test_unexpected_exception_becomes_internal_tool_error_and_is_logged(self):
        err = io.StringIO()
        with patch.object(trading_rigor, "position_size", side_effect=KeyError("boom")), contextlib.redirect_stderr(err):
            text = tool_error_text(call_tool("position_size", VALID_CALLS["position_size"]))
        self.assertIn("내부 오류(KeyError)", text)
        self.assertIn("Traceback", err.getvalue())  # 원인은 stderr에 남는다

    def test_runtime_error_is_reported_as_is(self):
        with patch.object(market_data, "get_quote", side_effect=RuntimeError("yfinance가 설치되어 있지 않습니다.")):
            self.assertIn("yfinance가 설치되어 있지 않습니다", tool_error_text(call_tool("quote", {"ticker": "AAPL"})))

    def test_decimal_exception_is_reported(self):
        import decimal

        with patch.object(trading_rigor, "risk_reward", side_effect=decimal.InvalidOperation("bad")):
            self.assertIn("bad", tool_error_text(call_tool("risk_reward", VALID_CALLS["risk_reward"])))

    def test_non_serializable_result_is_internal_error(self):
        with patch.object(trading_rigor, "risk_reward", return_value={"x": object()}), contextlib.redirect_stderr(io.StringIO()):
            self.assertIn("내부 오류(TypeError)", tool_error_text(call_tool("risk_reward", VALID_CALLS["risk_reward"])))


def _wavy_series(n_days: int = 560, start_date: str = "2022-01-01") -> list[dict]:
    """진입 신호(SMA 상향 돌파)가 여러 번 나오도록 사인파를 얹은 결정론적 가격 시계열."""
    from datetime import date, timedelta

    first = date.fromisoformat(start_date)
    return [
        {"date": (first + timedelta(days=i)).isoformat(), "close": f"{100 + 10 * math.sin(i / 6) + i * 0.05:.2f}"}
        for i in range(n_days)
    ]


class TestBacktestTools(unittest.TestCase):
    RUN_ARGS = {"tickers": ["AAPL", "MSFT"], "start": "2022-01-01", "end": "2023-07-01"}
    WF_ARGS = {"tickers": ["AAPL"], "start": "2022-01-01", "end": "2023-07-01"}

    def setUp(self):
        patcher = patch.object(market_data, "get_history", side_effect=lambda *_a, **_k: _wavy_series())
        self.mock_history = patcher.start()
        self.addCleanup(patcher.stop)

    def test_fixture_series_actually_produces_trades(self):
        # 아래 테스트들이 의미 있으려면 거래가 여러 건 나와야 한다.
        direct = backtest.run_backtest(["AAPL"], "2022-01-01", "2023-07-01")
        self.assertGreater(direct["n_trades"], 3)

    def test_run_matches_direct_call_and_omits_trades_by_default(self):
        direct = backtest.run_backtest(["AAPL", "MSFT"], "2022-01-01", "2023-07-01")
        result = tool_json(call_tool("backtest_run", self.RUN_ARGS))
        self.assertNotIn("trades", result)
        self.assertEqual(result.pop("trades_omitted"), direct["n_trades"])
        direct.pop("trades")
        self.assertEqual(result, direct)

    def test_run_include_trades(self):
        direct = backtest.run_backtest(["AAPL"], "2022-01-01", "2023-07-01")
        result = tool_json(call_tool("backtest_run", {**self.RUN_ARGS, "tickers": ["AAPL"], "include_trades": True}))
        self.assertEqual(result["trades"], direct["trades"])
        self.assertIs(result["trades_truncated"], False)
        self.assertNotIn("trades_omitted", result)

    def test_run_include_trades_is_capped(self):
        with patch.object(mcp_server, "MAX_TRADES_IN_RESULT", 3):
            result = tool_json(call_tool("backtest_run", {**self.RUN_ARGS, "include_trades": True}))
        self.assertEqual(len(result["trades"]), 3)
        self.assertIs(result["trades_truncated"], True)
        self.assertGreater(result["n_trades"], 3)  # 요약은 전체 거래 기준이다

    def test_run_passes_every_parameter_through(self):
        args = {
            **self.RUN_ARGS,
            "sma_window": 5,
            "stop_pct": "5",
            "target_r_multiple": "2",
            "max_hold_days": 60,
            "risk_pct": "2",
            "friction_pct": "0.1",
            "max_heat_pct": "6",
        }
        direct = backtest.run_backtest(
            ["AAPL", "MSFT"], "2022-01-01", "2023-07-01", sma_window=5, stop_pct="5", target_r_multiple="2",
            max_hold_days=60, risk_pct_per_trade="2", friction_pct="0.1", max_heat_pct="6",
        )
        result = tool_json(call_tool("backtest_run", args))
        self.assertEqual(result["total_return_pct"], direct["total_return_pct"])
        self.assertEqual(result["n_trades"], direct["n_trades"])
        self.assertEqual(result["skipped_for_heat_limit"], direct["skipped_for_heat_limit"])
        # 기본값과는 실제로 다른 결과여야 매핑이 살아 있음을 확인할 수 있다.
        default = tool_json(call_tool("backtest_run", self.RUN_ARGS))
        self.assertNotEqual(result["total_return_pct"], default["total_return_pct"])

    def test_run_fetches_each_ticker_with_the_requested_period(self):
        call_tool("backtest_run", self.RUN_ARGS)
        self.assertEqual([c.args for c in self.mock_history.call_args_list], [("AAPL", "2022-01-01", "2023-07-01"), ("MSFT", "2022-01-01", "2023-07-01")])

    def test_run_ticker_limits(self):
        too_many = {**self.RUN_ARGS, "tickers": [f"T{i}" for i in range(mcp_server.MAX_BACKTEST_TICKERS + 1)]}
        self.assertIn("최대 30개", tool_error_text(call_tool("backtest_run", too_many)))
        self.assertIn("최소 1개", tool_error_text(call_tool("backtest_run", {**self.RUN_ARGS, "tickers": []})))
        self.assertIn("문자열 배열", tool_error_text(call_tool("backtest_run", {**self.RUN_ARGS, "tickers": ["AAPL", 5]})))
        self.mock_history.assert_not_called()  # 상한 위반은 조회 전에 걸러낸다

    def test_ticker_limit_boundary_is_allowed(self):
        at_limit = {**self.RUN_ARGS, "tickers": [f"T{i}" for i in range(mcp_server.MAX_BACKTEST_TICKERS)]}
        self.assertIn("n_trades", tool_json(call_tool("backtest_run", at_limit)))

    def test_run_domain_errors_are_tool_errors(self):
        self.assertIn("stop_pct", tool_error_text(call_tool("backtest_run", {**self.RUN_ARGS, "stop_pct": "0"})))
        self.assertIn("sma_window", tool_error_text(call_tool("backtest_run", {**self.RUN_ARGS, "sma_window": 0})))

    def test_run_history_failure_is_tool_error(self):
        self.mock_history.side_effect = ValueError("'AAPL'의 2022-01-01~2023-07-01 기간 시세를 찾을 수 없습니다.")
        self.assertIn("시세를 찾을 수 없습니다", tool_error_text(call_tool("backtest_run", self.RUN_ARGS)))

    def test_walk_forward_matches_direct_call(self):
        direct = backtest.run_walk_forward(["AAPL"], "2022-01-01", "2023-07-01")
        self.assertEqual(tool_json(call_tool("backtest_walk_forward", self.WF_ARGS)), direct)

    def test_walk_forward_parameters_and_custom_grid(self):
        grid = [{"sma_window": "5", "stop_pct": "8", "target_r_multiple": "2", "max_hold_days": "30"}]
        args = {**self.WF_ARGS, "window_months": 6, "step_months": 3, "param_grid": grid, "friction_pct": "0.1", "risk_pct": "2"}
        result = tool_json(call_tool("backtest_walk_forward", args))
        direct = backtest.run_walk_forward(["AAPL"], "2022-01-01", "2023-07-01", window_months=6, step_months=3,
                                           param_grid=grid, friction_pct="0.1", risk_pct_per_trade="2")
        self.assertEqual(result, direct)
        self.assertTrue(all(w["selected_params"] == grid[0] for w in result["windows"]))
        self.assertEqual(result["windows"][0]["in_sample_period"][1], "2022-07-01")  # window_months=6이 반영됨

    def test_walk_forward_invalid_grid_is_rejected_before_any_fetch(self):
        bad_key = [{"sma_window": "5", "stop_pct": "8"}]
        self.assertIn("키를 정확히", tool_error_text(call_tool("backtest_walk_forward", {**self.WF_ARGS, "param_grid": bad_key})))
        self.assertIn("비어 있지 않은", tool_error_text(call_tool("backtest_walk_forward", {**self.WF_ARGS, "param_grid": []})))
        self.mock_history.assert_not_called()

    def test_walk_forward_grid_size_cap(self):
        combo = {"sma_window": "5", "stop_pct": "8", "target_r_multiple": "2", "max_hold_days": "30"}
        text = tool_error_text(call_tool("backtest_walk_forward", {**self.WF_ARGS, "param_grid": [combo] * (mcp_server.MAX_PARAM_GRID_SIZE + 1)}))
        self.assertIn("최대 64개", text)
        at_limit = tool_json(call_tool("backtest_walk_forward", {**self.WF_ARGS, "param_grid": [combo] * mcp_server.MAX_PARAM_GRID_SIZE}))
        self.assertIn("windows", at_limit)

    def test_walk_forward_period_too_short(self):
        args = {**self.WF_ARGS, "end": "2022-06-01"}
        self.assertIn("walk-forward 윈도우를 만들 수 없습니다", tool_error_text(call_tool("backtest_walk_forward", args)))

    def test_param_grid_values_must_be_numeric(self):
        combo = {"sma_window": "five", "stop_pct": "8", "target_r_multiple": "2", "max_hold_days": "30"}
        self.assertIn("param_grid[0]", tool_error_text(call_tool("backtest_walk_forward", {**self.WF_ARGS, "param_grid": [combo]})))
        self.assertIn("객체여야", tool_error_text(call_tool("backtest_walk_forward", {**self.WF_ARGS, "param_grid": ["x"]})))
        self.assertIn("객체 배열", tool_error_text(call_tool("backtest_walk_forward", {**self.WF_ARGS, "param_grid": "x"})))

    def test_integer_arguments(self):
        for good in (5, "5", " 5 ", 5.0):
            with self.subTest(good=good):
                self.assertIn("n_trades", tool_json(call_tool("backtest_run", {**self.RUN_ARGS, "sma_window": good})))
        for bad in (5.5, "5.5", "abc", "", True, float("inf"), [5], {"a": 1}):
            with self.subTest(bad=bad):
                self.assertIn("sma_window", tool_error_text(call_tool("backtest_run", {**self.RUN_ARGS, "sma_window": bad})))

    def test_boolean_argument_must_be_boolean(self):
        for bad in ("true", 1, 0, "yes"):
            with self.subTest(bad=bad):
                self.assertIn("true 또는 false", tool_error_text(call_tool("backtest_run", {**self.RUN_ARGS, "include_trades": bad})))

    def test_schemas_describe_the_new_argument_kinds(self):
        listing = {t["name"]: t["inputSchema"] for t in tool_result(mcp_server.handle_message(request("tools/list")))["tools"]}
        run = listing["backtest_run"]["properties"]
        self.assertEqual(run["tickers"]["items"], {"type": "string"})
        self.assertEqual(run["sma_window"]["type"], "integer")
        self.assertEqual(run["include_trades"]["type"], "boolean")
        self.assertEqual(listing["backtest_run"]["required"], ["tickers", "start", "end"])
        grid = listing["backtest_walk_forward"]["properties"]["param_grid"]["items"]
        self.assertEqual(sorted(grid["required"]), sorted(backtest._PARAM_GRID_KEYS))
        self.assertIs(grid["additionalProperties"], False)

    def test_descriptions_state_the_qualitative_judgment_limit(self):
        listing = {t["name"]: t["description"] for t in tool_result(mcp_server.handle_message(request("tools/list")))["tools"]}
        for name in ("backtest_run", "backtest_walk_forward", "backtest_sweep"):
            with self.subTest(tool=name):
                self.assertIn("정성적 판단을 재현하지 않", listing[name])


class TestBacktestSweepTool(unittest.TestCase):
    ARGS = {"tickers": ["AAPL"], "start": "2022-01-01", "end": "2023-07-01"}
    COMBO = {"sma_window": "10", "stop_pct": "3", "target_r_multiple": "3", "max_hold_days": "120"}

    def setUp(self):
        patcher = patch.object(market_data, "get_history", side_effect=lambda *_a, **_k: _wavy_series())
        self.mock_history = patcher.start()
        self.addCleanup(patcher.stop)

    def test_matches_direct_call_and_records_the_trial_count(self):
        result = tool_json(call_tool("backtest_sweep", self.ARGS))
        self.assertEqual(result, backtest.run_sweep(["AAPL"], "2022-01-01", "2023-07-01"))
        self.assertEqual((result["n_combos"], result["n_trials"]), (16, 16))
        self.assertIn("시행 수 16개", result["record"])

    def test_prior_trials_top_and_grid_are_passed_through(self):
        grid = [self.COMBO, {**self.COMBO, "sma_window": "20"}, {**self.COMBO, "stop_pct": "5"}]
        result = tool_json(call_tool("backtest_sweep", {**self.ARGS, "param_grid": grid, "prior_trials": 97, "top": 2, "friction_pct": "0.1"}))
        direct = backtest.run_sweep(["AAPL"], "2022-01-01", "2023-07-01", param_grid=grid, prior_trials=97, top=2, friction_pct="0.1")
        self.assertEqual(result, direct)
        self.assertEqual((result["n_combos"], result["prior_trials"], result["n_trials"], len(result["ranking"])), (3, 97, 100, 2))
        self.assertEqual(result["best"]["significance"]["n_trials"], 100)

    def test_each_ticker_is_fetched_once(self):
        tool_json(call_tool("backtest_sweep", {**self.ARGS, "tickers": ["AAPL", "MSFT"]}))
        self.assertEqual(self.mock_history.call_count, 2)

    def test_grid_size_and_ticker_limits(self):
        over = tool_error_text(call_tool("backtest_sweep", {**self.ARGS, "param_grid": [self.COMBO] * (mcp_server.MAX_PARAM_GRID_SIZE + 1)}))
        self.assertIn(f"최대 {mcp_server.MAX_PARAM_GRID_SIZE}개", over)
        at_limit = tool_json(call_tool("backtest_sweep", {**self.ARGS, "param_grid": [self.COMBO] * mcp_server.MAX_PARAM_GRID_SIZE}))
        self.assertEqual(at_limit["n_trials"], mcp_server.MAX_PARAM_GRID_SIZE)
        too_many = {**self.ARGS, "tickers": [f"T{i}" for i in range(mcp_server.MAX_BACKTEST_TICKERS + 1)]}
        self.assertIn("최대", tool_error_text(call_tool("backtest_sweep", too_many)))

    def test_invalid_inputs_are_tool_errors_raised_before_any_fetch(self):
        self.mock_history.reset_mock()
        cases = [
            ({"prior_trials": -1}, "extra_trials"),
            ({"prior_trials": 1.5}, "prior_trials"),
            ({"top": 0}, "top"),
            ({"top": 1.5}, "top"),
            ({"param_grid": []}, "비어 있지 않은"),
            ({"param_grid": [{"sma_window": "10"}]}, "키를 정확히"),
            ({"param_grid": "x"}, "객체 배열"),
        ]
        for extra, message in cases:
            with self.subTest(extra=extra):
                self.assertIn(message, tool_error_text(call_tool("backtest_sweep", {**self.ARGS, **extra})))
        self.assertIn("필수 인자", tool_error_text(call_tool("backtest_sweep", {"tickers": ["AAPL"]})))
        self.mock_history.assert_not_called()

    def test_history_failure_is_a_tool_error(self):
        self.mock_history.side_effect = ValueError("'AAPL'의 시세를 찾을 수 없습니다.")
        self.assertIn("시세를 찾을 수 없습니다", tool_error_text(call_tool("backtest_sweep", self.ARGS)))

    def test_schema_and_description(self):
        listing = {t["name"]: t for t in tool_result(mcp_server.handle_message(request("tools/list")))["tools"]}
        tool = listing["backtest_sweep"]
        props = tool["inputSchema"]["properties"]
        self.assertEqual((props["prior_trials"]["type"], props["top"]["type"]), ("integer", "integer"))
        self.assertEqual(tool["inputSchema"]["required"], ["tickers", "start", "end"])
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertTrue(tool["annotations"]["openWorldHint"])
        for phrase in ("n_trials", "prior_trials", "reports/tuning-log.md", "in-sample", "out-of-sample"):
            self.assertIn(phrase, tool["description"])


class TestAssessEdgeTool(unittest.TestCase):
    R = [3.0] * 40 + [-1.0] * 60

    def test_matches_direct_call(self):
        reply = call_tool("assess_edge", {"r_multiples": [str(r) for r in self.R]})
        self.assertEqual(tool_json(reply), backtest_stats.assess_r_multiples(self.R))

    def test_n_trials_changes_the_verdict(self):
        one = tool_json(call_tool("assess_edge", {"r_multiples": self.R, "n_trials": 1}))
        many = tool_json(call_tool("assess_edge", {"r_multiples": self.R, "n_trials": 500}))
        self.assertEqual((one["verdict"], many["verdict"]), ("significant", "no_evidence"))

    def test_insufficient_data_is_data_not_error(self):
        self.assertEqual(tool_json(call_tool("assess_edge", {"r_multiples": ["1", "-1"]}))["status"], "insufficient_data")

    def test_invalid_inputs_are_tool_errors(self):
        self.assertIn("r_multiples[1]", tool_error_text(call_tool("assess_edge", {"r_multiples": ["1", "x", "2", "3", "4"]})))
        self.assertIn("n_trials", tool_error_text(call_tool("assess_edge", {"r_multiples": self.R, "n_trials": 0})))
        self.assertIn("n_trials", tool_error_text(call_tool("assess_edge", {"r_multiples": self.R, "n_trials": 1.5})))
        self.assertIn("필수 인자 'r_multiples'", tool_error_text(call_tool("assess_edge", {})))

    def test_groups_add_the_clustered_assessment(self):
        groups = [f"2024-{1 + i // 5:02d}" for i in range(100)]
        data = tool_json(call_tool("assess_edge", {"r_multiples": self.R, "groups": groups, "n_trials": 4}))
        self.assertEqual(data["clustered"], backtest_stats.assess_clustered(self.R, groups, n_trials=4))
        self.assertEqual({k: v for k, v in data.items() if k != "clustered"}, backtest_stats.assess_r_multiples(self.R, n_trials=4))
        self.assertEqual(data["clustered"]["n_groups"], 20)

    def test_without_groups_the_result_has_no_clustered_key(self):
        self.assertNotIn("clustered", tool_json(call_tool("assess_edge", {"r_multiples": self.R})))

    def test_invalid_groups_are_tool_errors(self):
        short = tool_error_text(call_tool("assess_edge", {"r_multiples": self.R, "groups": ["a", "b"]}))
        self.assertIn("길이가 같아야", short)
        self.assertIn("groups", tool_error_text(call_tool("assess_edge", {"r_multiples": self.R, "groups": [1, 2, 3]})))  # 문자열 배열이 아님
        self.assertIn("groups", tool_error_text(call_tool("assess_edge", {"r_multiples": self.R, "groups": "2024-01"})))
        self.assertIn("비어 있습니다", tool_error_text(call_tool("assess_edge", {"r_multiples": self.R, "groups": [""] * 100})))

    def test_description_states_the_interpretation_limits(self):
        listing = {t["name"]: t["description"] for t in tool_result(mcp_server.handle_message(request("tools/list")))["tools"]}
        for phrase in ("n_trials", "연환산", "독립", "groups", "clustered"):
            self.assertIn(phrase, listing["assess_edge"])
        self.assertIn("significance_by_month", listing["backtest_run"])
        self.assertIn("significance_by_month", listing["backtest_walk_forward"])


class TestBacktestSignificanceThroughMcp(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(market_data, "get_history", side_effect=lambda *_a, **_k: _wavy_series())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_run_result_includes_significance_and_honors_n_trials(self):
        args = {"tickers": ["AAPL"], "start": "2022-01-01", "end": "2023-07-01"}
        one = tool_json(call_tool("backtest_run", args))
        many = tool_json(call_tool("backtest_run", {**args, "n_trials": 64}))
        self.assertEqual(one["significance"]["n_trials"], 1)
        self.assertEqual(many["significance"]["n_trials"], 64)
        self.assertEqual(many["significance_by_month"]["n_trials"], 64)
        self.assertEqual(many["significance_by_month"]["grouping"], "청산 월")
        direct = backtest.run_backtest(["AAPL"], "2022-01-01", "2023-07-01", n_trials=64)
        self.assertEqual(many["significance"], direct["significance"])

    def test_invalid_n_trials_is_a_tool_error(self):
        args = {"tickers": ["AAPL"], "start": "2022-01-01", "end": "2023-07-01"}
        self.assertIn("n_trials", tool_error_text(call_tool("backtest_run", {**args, "n_trials": 0})))

    def test_walk_forward_result_includes_selection_check(self):
        result = tool_json(call_tool("backtest_walk_forward", {"tickers": ["AAPL"], "start": "2022-01-01", "end": "2023-07-01"}))
        self.assertIn("in_sample_selection_check", result["windows"][0])
        self.assertIn("significance", result["overall_out_of_sample"])
        self.assertIn("significance_by_month", result["overall_out_of_sample"])


class TestReadOnlyGuarantee(_TempRepo):
    def _snapshot(self) -> dict[str, bytes]:
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_calling_every_tool_leaves_the_filesystem_untouched(self):
        before = self._snapshot()
        rows = [{"date": "2024-01-02", "close": "10.00"}]
        with patch.object(market_data, "get_quote", side_effect=_fake_quote), patch.object(market_data, "get_history", return_value=rows):
            for name, args in VALID_CALLS.items():
                with self.subTest(tool=name):
                    result = tool_result(call_tool(name, args))
                    self.assertIs(result["isError"], False, result)
        self.assertEqual(self._snapshot(), before)

    def test_positions_file_variants_also_leave_it_untouched(self):
        before = self._snapshot()
        call_tool("portfolio_heat", {"positions_file": "reports/positions.md"})
        with patch.object(market_data, "get_quote", side_effect=_fake_quote):
            call_tool("portfolio_dashboard", {"positions_file": "reports/positions.md"})
        self.assertEqual(self._snapshot(), before)


class _FakeStdin(io.StringIO):
    def __init__(self, text: str, tty: bool = False, reconfigure_raises: bool = False):
        super().__init__(text)
        self._tty = tty
        self._raises = reconfigure_raises
        self.reconfigure_calls: list[dict] = []

    def isatty(self) -> bool:
        return self._tty

    def reconfigure(self, **kwargs):
        self.reconfigure_calls.append(kwargs)
        if self._raises:
            raise ValueError("cannot reconfigure")


def _run_serve(*lines: str) -> list[dict]:
    out = io.StringIO()
    mcp_server.serve(io.StringIO("".join(line + "\n" for line in lines)), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


class TestServeLoop(unittest.TestCase):
    def test_full_session(self):
        replies = _run_serve(
            json.dumps(request("initialize", {"protocolVersion": "2025-06-18"}, 1)),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps(request("tools/list", None, 2)),
            json.dumps(request("tools/call", {"name": "risk_reward", "arguments": VALID_CALLS["risk_reward"]}, 3)),
        )
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])  # 알림에는 응답이 없다
        self.assertEqual(len(replies[1]["result"]["tools"]), len(EXPECTED_TOOLS))

    def test_parse_error_then_keeps_serving(self):
        replies = _run_serve("{not json", json.dumps(request("ping", None, 5)))
        self.assertEqual(replies[0]["error"]["code"], mcp_server.PARSE_ERROR)
        self.assertIsNone(replies[0]["id"])
        self.assertEqual(replies[1]["id"], 5)

    def test_blank_lines_are_skipped(self):
        self.assertEqual(len(_run_serve("", "   ", json.dumps(request("ping")))), 1)

    def test_batch_array_is_rejected(self):
        replies = _run_serve(json.dumps([request("ping")]))
        self.assertEqual(replies[0]["error"]["code"], mcp_server.INVALID_REQUEST)

    def test_each_reply_is_one_line_of_pure_ascii(self):
        out = io.StringIO()
        message = request("tools/call", {"name": "cross_validate", "arguments": {"field": "가격", "values": {"소스A": "1", "소스B": "1"}}})
        mcp_server.serve(io.StringIO(json.dumps(message, ensure_ascii=False) + "\n"), out)
        raw = out.getvalue()
        self.assertTrue(raw.isascii())
        self.assertEqual(raw.count("\n"), 1)
        self.assertIn("소스A", json.loads(json.loads(raw)["result"]["content"][0]["text"])["sources"])  # 디코딩하면 한글 복원

    def test_bug_in_one_message_does_not_kill_the_server(self):
        good = {"jsonrpc": "2.0", "id": 2, "result": {}}
        out = io.StringIO()
        err = io.StringIO()
        with patch.object(mcp_server, "handle_message", side_effect=[RuntimeError("boom"), good]), contextlib.redirect_stderr(err):
            mcp_server.serve(io.StringIO('{"a":1}\n{"b":2}\n'), out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(replies[0]["error"]["code"], mcp_server.INTERNAL_ERROR)
        self.assertEqual(replies[1], good)
        self.assertIn("boom", err.getvalue())

    def test_broken_pipe_stops_quietly(self):
        class ClosedPipe:
            def write(self, _text):
                raise BrokenPipeError

            def flush(self):  # pragma: no cover - write에서 이미 끊김
                pass

        mcp_server.serve(io.StringIO(json.dumps(request("ping")) + "\n" + json.dumps(request("ping")) + "\n"), ClosedPipe())

    def test_eof_ends_the_loop(self):
        self.assertEqual(_run_serve(), [])

    def test_tool_stdout_noise_does_not_corrupt_the_protocol(self):
        def noisy(*_args, **_kwargs):
            print("yfinance가 stdout에 찍은 잡음")
            return {"ok": True}

        err = io.StringIO()
        out = io.StringIO()
        message = request("tools/call", {"name": "risk_reward", "arguments": VALID_CALLS["risk_reward"]})
        with patch.object(trading_rigor, "risk_reward", side_effect=noisy), contextlib.redirect_stderr(err):
            mcp_server.serve(io.StringIO(json.dumps(message) + "\n"), out)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)  # 프로토콜 스트림에는 응답 한 줄뿐
        self.assertEqual(json.loads(json.loads(lines[0])["result"]["content"][0]["text"]), {"ok": True})
        self.assertIn("잡음", err.getvalue())  # 잡음은 stderr로 갔다


class TestMain(unittest.TestCase):
    def _run_main(self, stdin: _FakeStdin) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", out), contextlib.redirect_stderr(err):
            code = mcp_server.main([])
        return code, out.getvalue(), err.getvalue()

    def test_serves_stdin_until_eof(self):
        code, out, err = self._run_main(_FakeStdin(json.dumps(request("ping")) + "\n"))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["result"], {})
        self.assertEqual(err, "")  # TTY가 아니면 안내 문구를 찍지 않는다

    def test_stdin_is_forced_to_utf8(self):
        stdin = _FakeStdin("")
        self._run_main(stdin)
        self.assertEqual(stdin.reconfigure_calls, [{"encoding": "utf-8", "errors": "replace"}])

    def test_reconfigure_failure_is_ignored(self):
        code, _out, _err = self._run_main(_FakeStdin("", reconfigure_raises=True))
        self.assertEqual(code, 0)

    def test_stdin_without_reconfigure_is_fine(self):
        out = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(request("ping")) + "\n")), patch.object(sys, "stdout", out):
            self.assertEqual(mcp_server.main([]), 0)

    def test_tty_prints_hint_to_stderr(self):
        _code, out, err = self._run_main(_FakeStdin("", tty=True))
        self.assertEqual(out, "")
        self.assertIn("MCP stdio 서버", err)

    def test_help_exits_zero(self):
        with contextlib.redirect_stdout(io.StringIO()) as buf, self.assertRaises(SystemExit) as ctx:
            mcp_server.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("MCP", buf.getvalue())

    def test_unknown_flag_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            mcp_server.main(["--port", "1"])
        self.assertEqual(ctx.exception.code, 2)


class TestEndToEnd(unittest.TestCase):
    """실제 서브프로세스를 띄워 stdio 프레이밍·임포트 경로·UTF-8 입력을 확인한다."""

    def test_real_process_session(self):
        messages = [
            request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}, 1),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            request("tools/list", None, 2),
            # 한글 출처명을 이스케이프하지 않은 UTF-8 그대로 보낸다 (Windows 코드페이지로 읽으면 깨진다).
            request("tools/call", {"name": "cross_validate", "arguments": {"field": "price", "values": {"소스A": "101.2", "소스B": "101.5"}}}, 3),
            request("tools/call", {"name": "position_size", "arguments": VALID_CALLS["position_size"]}, 4),
            request("server/discover", {"_meta": {mcp_server.META_VERSION_KEY: "2026-07-28"}}, 5),
        ]
        data = ("\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n").encode("utf-8")
        with tempfile.TemporaryDirectory() as elsewhere:  # 작업 디렉터리가 저장소가 아니어도 동작해야 한다
            proc = subprocess.run([sys.executable, str(SERVER_PATH)], input=data, capture_output=True, timeout=120, cwd=elsewhere, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        replies = [json.loads(line) for line in proc.stdout.decode("ascii").splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5])
        self.assertEqual(len(replies[1]["result"]["tools"]), len(EXPECTED_TOOLS))
        cross = json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertEqual(sorted(cross["sources"]), ["소스A", "소스B"])
        self.assertEqual(json.loads(replies[3]["result"]["content"][0]["text"])["shares"], "20.0000")
        self.assertEqual(replies[4]["result"]["resultType"], "complete")

    def test_no_stderr_noise_on_a_clean_session(self):
        data = (json.dumps(request("ping")) + "\n").encode("utf-8")
        proc = subprocess.run([sys.executable, str(SERVER_PATH)], input=data, capture_output=True, timeout=120, check=False)
        self.assertEqual(proc.stderr, b"")


class TestToolNamesMatchDocs(unittest.TestCase):
    def test_tools_readme_mentions_every_tool(self):
        readme = (TOOLS_DIR / "README.md").read_text(encoding="utf-8")
        for name in EXPECTED_TOOLS:
            with self.subTest(tool=name):
                self.assertTrue(re.search(rf"`{name}`", readme), f"tools/README.md에 `{name}` 설명이 없음")


if __name__ == "__main__":
    unittest.main()
