#!/usr/bin/env python3
"""mcp_server.py — tools/의 계산·조회 도구를 MCP(Model Context Protocol) 서버로 노출한다.

Claude Code 밖의 MCP 클라이언트(Cursor, Codex, Claude Desktop 등)에서도 이 프로젝트의
결정론적 계산 계층(`trading_rigor.py`)과 시세 조회(`market_data.py`)를 도구로 쓸 수 있게
한다. 에이전트가 Bash로 CLI를 호출하는 기존 방식은 그대로이고, 이 서버는 같은 함수를
다른 입구로 연결할 뿐이다 — 계산 로직을 새로 만들지 않는다.

설계 원칙:
- **읽기 전용**: 계산과 조회만 노출한다. 주문·자금 이동·파일 쓰기 기능은 없다
  (`SECURITY.md`의 범위). 모든 도구에 `readOnlyHint: true`를 달고, 노출 도구 목록은
  테스트로 고정해 새 도구가 조용히 추가되지 못하게 한다.
- **표준 라이브러리만 사용**: 공식 SDK(`mcp`)는 pydantic·starlette·uvicorn 등 10개 넘는
  의존성을 끌고 와 `tools/README.md`의 "외부 의존성 최소화" 규칙과 충돌한다. 그래서
  stdio JSON-RPC를 직접 구현했다 (시세 조회의 yfinance만 기존대로 예외).
- **두 세대 프로토콜 모두 지원**: 2025-11-25 이하(`initialize` 핸드셰이크)와 2026-07-28
  (핸드셰이크 없이 요청마다 `_meta`로 버전을 싣고 `server/discover`로 탐색)를 둘 다 받는다.
- **경로 제한**: `positions_file` 인자는 저장소의 `reports/` 안 `.md` 파일만 허용한다
  (경로 순회 차단).
- **stdout 오염 방지**: stdout은 프로토콜 메시지 전용이다. 도구 실행 중 라이브러리가
  stdout에 출력해도 stderr로 돌려, 프로토콜 스트림이 깨지지 않게 한다.

`assess_edge`는 거래별 R-멀티플의 통계적 유의성(PSR/DSR)을 판정하는 순수 계산 도구다.
`backtest_run`/`backtest_walk_forward`는 시세를 조회한 뒤 규칙 기반 근사 전략을 시뮬레이션한다
(계산은 가볍고 시간은 시세 조회가 좌우한다). `trades` 목록은 기본으로 생략하고, 티커 수와
파라미터 그리드 크기에 상한을 둬 과도한 요청을 막는다.

숫자 인자는 소수 정밀도를 지키기 위해 문자열(예: "100.5")로 받는 것을 권장하고, 숫자
리터럴도 허용한다. 결과는 CLI와 같은 JSON 텍스트다 (`Decimal` 값은 문자열 그대로).

클라이언트 등록 예 (경로는 실제 저장소 위치로 바꾼다. `pip install -r requirements.txt` 필요):
    claude mcp add ai-trader-team -- python /path/to/ai-trader-team/tools/mcp_server.py

    {"mcpServers": {"ai-trader-team": {
        "command": "python", "args": ["/path/to/ai-trader-team/tools/mcp_server.py"]}}}
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from decimal import DecimalException
from pathlib import Path
from typing import Any

import backtest
import backtest_stats
import market_data
import portfolio_dashboard
import trading_rigor
from cli_utils import force_utf8_stdio

SERVER_NAME = "ai-trader-team"
SERVER_VERSION = "0.1.0"

# 프로토콜 세대: 2026-07-28부터는 핸드셰이크 없이 요청마다 _meta에 버전을 싣는다(modern).
# 그 이전 버전은 initialize 핸드셰이크를 쓴다(legacy). 둘 다 받는다.
MODERN_VERSIONS = ("2026-07-28",)
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SUPPORTED_VERSIONS = MODERN_VERSIONS + LEGACY_VERSIONS
META_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
META_SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"

# tools/list·server/discover 결과를 클라이언트가 캐시해도 되는 시간(ms). 서버가 다시 뜨면
# 도구 목록이 바뀔 수 있으므로 길게 잡지 않는다.
LIST_TTL_MS = 300_000

# JSON-RPC / MCP 오류 코드
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
UNSUPPORTED_PROTOCOL_VERSION = -32022

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = REPO_ROOT / "reports"
DEFAULT_POSITIONS_FILE = "reports/positions.md"

# 과도한 요청 방지 상한. 계산은 가볍지만(30종목×10년 워크포워드가 약 9초) 티커마다 시세를 조회하고,
# 서버는 요청을 순차로 처리하므로 한 요청이 오래 걸리면 그동안 다른 요청이 기다린다.
MAX_BACKTEST_TICKERS = 30
MAX_PARAM_GRID_SIZE = 64
# include_trades=true일 때 돌려주는 거래 수 상한 (거래 1건 약 170바이트 — 수백 건이면 토큰 낭비).
MAX_TRADES_IN_RESULT = 200

CAPABILITIES = {"tools": {"listChanged": False}}

INSTRUCTIONS = (
    "AI Trader Team의 결정론적 계산·조회 도구입니다. 모든 도구는 읽기 전용이며 주문 실행·자금 이동 "
    "기능이 없습니다. 금액·비율 계산은 암산하지 말고 이 도구로 수행하세요 — 결과 숫자는 Decimal "
    "문자열입니다. 숫자 인자는 정밀도를 위해 문자열(예: \"100.5\")로 전달하세요. "
    "교육·연구 목적이며 투자자문이 아닙니다."
)


class RpcError(Exception):
    """JSON-RPC 프로토콜 수준 오류 (알 수 없는 메서드·도구, 잘못된 요청 구조 등)."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class ToolInputError(ValueError):
    """도구 인자 검증 실패. 모델이 고쳐서 다시 부를 수 있도록 도구 실행 오류(isError)로 돌려준다."""


# ---------------------------------------------------------------------------
# 인자 정의 · 검증
# ---------------------------------------------------------------------------

# kind별 JSON Schema. 숫자는 소수 정밀도를 지키려고 문자열로 안내하되, 서버는 숫자 리터럴도 받는다.
_KIND_SCHEMAS: dict[str, dict] = {
    "text": {"type": "string"},
    "number": {"type": "string"},
    "numbers": {"type": "array", "items": {"type": "string"}},
    "number_map": {"type": "object", "additionalProperties": {"type": "string"}},
    "integer": {"type": "integer"},
    "boolean": {"type": "boolean"},
    "texts": {"type": "array", "items": {"type": "string"}},
    "param_grid": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {key: {"type": "string"} for key in backtest._PARAM_GRID_KEYS},
            "required": list(backtest._PARAM_GRID_KEYS),
            "additionalProperties": False,
        },
    },
}


def _check_number(label: str, value: Any) -> Any:
    """숫자 또는 숫자 문자열인지, 유한한 값인지 확인한다. 값은 그대로 돌려준다(변환은 도구 함수 몫)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ToolInputError(f"{label}: 숫자(또는 숫자 문자열)여야 합니다.")
    try:
        parsed = trading_rigor.exact(value)
    except ValueError as exc:
        raise ToolInputError(f"{label}: {exc}") from exc
    if not parsed.is_finite():
        raise ToolInputError(f"{label}: NaN/Infinity는 사용할 수 없습니다.")
    return value


def _check_integer(label: str, value: Any) -> int:
    """정수 또는 정수 문자열을 int로 바꾼다 (불리언·소수·빈 문자열은 거부)."""
    if isinstance(value, bool):
        raise ToolInputError(f"{label}: 정수여야 합니다.")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            pass
    raise ToolInputError(f"{label}: 정수여야 합니다 (받은 값: {value!r}).")


@dataclass(frozen=True)
class Param:
    name: str
    kind: str  # _KIND_SCHEMAS의 키
    description: str
    required: bool = True

    def schema(self) -> dict:
        return {**_KIND_SCHEMAS[self.kind], "description": self.description}

    def check(self, value: Any) -> Any:
        if self.kind == "text":
            if not isinstance(value, str):
                raise ToolInputError(f"{self.name}: 문자열이어야 합니다.")
            return value
        if self.kind == "number":
            return _check_number(self.name, value)
        if self.kind == "integer":
            return _check_integer(self.name, value)
        if self.kind == "boolean":
            if not isinstance(value, bool):
                raise ToolInputError(f"{self.name}: true 또는 false여야 합니다.")
            return value
        if self.kind == "texts":
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ToolInputError(f"{self.name}: 문자열 배열이어야 합니다.")
            return value
        if self.kind == "param_grid":
            if not isinstance(value, list):
                raise ToolInputError(f"{self.name}: 객체 배열이어야 합니다.")
            for i, combo in enumerate(value):
                if not isinstance(combo, dict):
                    raise ToolInputError(f"{self.name}[{i}]: 객체여야 합니다.")
                for key, item in combo.items():
                    _check_number(f"{self.name}[{i}][{key!r}]", item)
            return value
        if self.kind == "numbers":
            if not isinstance(value, list):
                raise ToolInputError(f"{self.name}: 배열이어야 합니다.")
            for i, item in enumerate(value):
                _check_number(f"{self.name}[{i}]", item)
            return value
        # number_map
        if not isinstance(value, dict):
            raise ToolInputError(f"{self.name}: 객체({{이름: 값}})여야 합니다.")
        for key, item in value.items():
            _check_number(f"{self.name}[{key!r}]", item)
        return value


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    params: tuple[Param, ...]
    handler: Callable[[dict], Any]
    open_world: bool = False  # 외부 네트워크(시세 조회)에 접근하는 도구면 True

    def listing(self) -> dict:
        schema: dict[str, Any] = {
            "type": "object",
            "properties": {p.name: p.schema() for p in self.params},
            "additionalProperties": False,
        }
        required = [p.name for p in self.params if p.required]
        if required:
            schema["required"] = required
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": schema,
            # 모든 도구는 읽기 전용이다 — 쓰기·주문 기능은 노출하지 않는다.
            "annotations": {"title": self.title, "readOnlyHint": True, "openWorldHint": self.open_world},
        }

    def validate(self, arguments: dict) -> dict:
        # LLM은 선택 인자를 null로 채워 보내곤 한다 — 생략으로 취급한다.
        arguments = {k: v for k, v in arguments.items() if v is not None}
        known = {p.name: p for p in self.params}
        unknown = sorted(set(arguments) - set(known))
        if unknown:
            allowed = ", ".join(known) or "없음"
            raise ToolInputError(f"알 수 없는 인자: {', '.join(unknown)} (허용: {allowed})")
        for p in self.params:
            if p.required and p.name not in arguments:
                raise ToolInputError(f"필수 인자 '{p.name}'가 없습니다.")
        return {name: known[name].check(value) for name, value in arguments.items()}


# ---------------------------------------------------------------------------
# 경로 제한
# ---------------------------------------------------------------------------


def _resolve_positions_file(value: str) -> Path:
    """`positions_file` 인자를 저장소의 `reports/` 안 `.md` 파일로 제한해 절대 경로로 돌려준다.

    상대 경로는 서버 프로세스의 작업 디렉터리가 아니라 저장소 루트 기준으로 해석한다
    (MCP 클라이언트가 서버를 어느 디렉터리에서 띄울지 알 수 없다). `..`·심볼릭 링크는
    `resolve()`로 풀어서 `reports/` 밖을 가리키면 거부한다.
    """
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = REPO_ROOT / candidate
    try:
        resolved = candidate.resolve()
        reports = REPORTS_DIR.resolve()
    except (OSError, ValueError) as exc:  # 예: NUL 문자가 섞인 경로
        raise ValueError("positions_file 경로를 해석할 수 없습니다.") from exc
    if resolved.suffix.lower() != ".md" or not resolved.is_relative_to(reports):
        raise ValueError("positions_file은 저장소의 reports/ 폴더 안의 .md 파일만 허용됩니다.")
    return resolved


# ---------------------------------------------------------------------------
# 도구 핸들러 — 기존 함수를 그대로 호출한다 (계산 로직을 여기서 새로 만들지 않는다)
# ---------------------------------------------------------------------------


def _cross_validate(a: dict) -> Any:
    return trading_rigor.cross_validate(a["field"], a["values"])


def _position_size(a: dict) -> Any:
    return trading_rigor.position_size(a["account_size"], a["risk_pct"], a["entry"], a["stop"])


def _kelly_criterion(a: dict) -> Any:
    return trading_rigor.kelly_criterion(a["win_rate_pct"], a["avg_win"], a["avg_loss"])


def _risk_reward(a: dict) -> Any:
    return trading_rigor.risk_reward(a["entry"], a["stop"], a["target"])


def _realized_pnl(a: dict) -> Any:
    return trading_rigor.realized_pnl(a["entry"], a["stop"], a["target"], a["exit_price"])


def _unrealized_pnl(a: dict) -> Any:
    return trading_rigor.unrealized_pnl(a["entry"], a["stop"], a["target"], a["current_price"])


def _correlation(a: dict) -> Any:
    return trading_rigor.correlation(a["series_a"], a["series_b"])


def _portfolio_heat(a: dict) -> Any:
    risk_pcts = a.get("risk_pcts")
    positions_file = a.get("positions_file")
    if (risk_pcts is None) == (positions_file is None):
        raise ValueError("risk_pcts와 positions_file 중 정확히 하나만 지정해야 합니다.")
    max_heat_pct = a.get("max_heat_pct", "6")
    if positions_file is not None:
        pcts = trading_rigor.load_open_risk_pcts(_resolve_positions_file(positions_file))
        return trading_rigor.portfolio_heat(pcts, max_heat_pct, allow_empty=True)
    return trading_rigor.portfolio_heat(risk_pcts, max_heat_pct)


def _assess_edge(a: dict) -> Any:
    n_trials = a.get("n_trials", 1)
    result = backtest_stats.assess_r_multiples(a["r_multiples"], n_trials=n_trials)
    if "groups" in a:
        result["clustered"] = backtest_stats.assess_clustered(a["r_multiples"], a["groups"], n_trials=n_trials)
    return result


def _quote(a: dict) -> Any:
    return market_data.get_quote(a["ticker"])


def _history(a: dict) -> Any:
    return market_data.get_history(a["ticker"], a["start"], a["end"])


def _portfolio_dashboard(a: dict) -> Any:
    return portfolio_dashboard.build_dashboard(_resolve_positions_file(a.get("positions_file", DEFAULT_POSITIONS_FILE)))


# MCP 인자 이름 → backtest 함수 인자 이름 (CLI 옵션 이름과 맞춘 것은 그대로, 나머지는 함수 쪽 이름으로)
_RUN_ARG_MAP = {
    "sma_window": "sma_window",
    "stop_pct": "stop_pct",
    "target_r_multiple": "target_r_multiple",
    "max_hold_days": "max_hold_days",
    "risk_pct": "risk_pct_per_trade",
    "friction_pct": "friction_pct",
    "max_heat_pct": "max_heat_pct",
    "n_trials": "n_trials",
}
_WALK_FORWARD_ARG_MAP = {
    "window_months": "window_months",
    "step_months": "step_months",
    "risk_pct": "risk_pct_per_trade",
    "friction_pct": "friction_pct",
    "max_heat_pct": "max_heat_pct",
    "param_grid": "param_grid",
}


def _backtest_kwargs(a: dict, arg_map: dict[str, str]) -> dict:
    """호출자가 지정한 인자만 골라 함수 인자 이름으로 바꾼다 — 나머지는 함수 기본값에 맡긴다."""
    return {fn_name: a[name] for name, fn_name in arg_map.items() if name in a}


def _require_ticker_limit(tickers: list[str]) -> list[str]:
    if len(tickers) > MAX_BACKTEST_TICKERS:
        raise ValueError(f"티커는 최대 {MAX_BACKTEST_TICKERS}개까지 허용됩니다 (받은 개수: {len(tickers)}).")
    return tickers


def _backtest_run(a: dict) -> Any:
    tickers = _require_ticker_limit(a["tickers"])
    result = backtest.run_backtest(tickers, a["start"], a["end"], **_backtest_kwargs(a, _RUN_ARG_MAP))
    # 거래 목록은 10종목×4년이 447건(약 76KB)이라 기본으로 생략한다. n_trades·승률·총수익률 등 요약은 그대로다.
    trades = result.pop("trades")
    if a.get("include_trades", False):
        result["trades"] = trades[:MAX_TRADES_IN_RESULT]
        result["trades_truncated"] = len(trades) > MAX_TRADES_IN_RESULT
    else:
        result["trades_omitted"] = len(trades)
    return result


def _backtest_walk_forward(a: dict) -> Any:
    tickers = _require_ticker_limit(a["tickers"])
    param_grid = a.get("param_grid")
    if param_grid is not None and len(param_grid) > MAX_PARAM_GRID_SIZE:
        raise ValueError(f"param_grid는 최대 {MAX_PARAM_GRID_SIZE}개 조합까지 허용됩니다 (받은 개수: {len(param_grid)}).")
    return backtest.run_walk_forward(tickers, a["start"], a["end"], **_backtest_kwargs(a, _WALK_FORWARD_ARG_MAP))


_SWEEP_ARG_MAP = {
    "risk_pct": "risk_pct_per_trade",
    "friction_pct": "friction_pct",
    "max_heat_pct": "max_heat_pct",
    "param_grid": "param_grid",
    "prior_trials": "prior_trials",
    "top": "top",
}


def _backtest_sweep(a: dict) -> Any:
    tickers = _require_ticker_limit(a["tickers"])
    param_grid = a.get("param_grid")
    if param_grid is not None and len(param_grid) > MAX_PARAM_GRID_SIZE:
        raise ValueError(f"param_grid는 최대 {MAX_PARAM_GRID_SIZE}개 조합까지 허용됩니다 (받은 개수: {len(param_grid)}).")
    return backtest.run_sweep(tickers, a["start"], a["end"], **_backtest_kwargs(a, _SWEEP_ARG_MAP))


def _num(name: str, description: str, required: bool = True) -> Param:
    return Param(name, "number", description, required)


_POSITIONS_FILE_HELP = "reports/ 안의 .md 원장 경로 (예: \"reports/positions.md\"). 그 밖의 경로는 거부된다."

# 도구 목록은 순서를 고정한다 (클라이언트 캐시·프롬프트 캐시 적중에 유리).
TOOLS: tuple[Tool, ...] = (
    Tool(
        "cross_validate",
        "다중 출처 교차검증",
        "여러 출처가 보고한 같은 항목(예: 현재가)을 중위수와 비교해, 1%를 넘게 벗어난 출처를 경고한다. 출처는 최소 2개 필요하다.",
        (
            Param("field", "text", "비교 대상 항목 이름 (예: \"price\")"),
            Param("values", "number_map", "출처명→값 객체 (예: {\"소스A\": \"101.2\", \"소스B\": \"101.5\"})"),
        ),
        _cross_validate,
    ),
    Tool(
        "position_size",
        "리스크 기반 포지션 사이징",
        "계좌 규모·허용 리스크(%)·진입가·손절가로 포지션 수량을 계산한다. 수량 = 계좌×리스크% ÷ |진입가−손절가|.",
        (
            _num("account_size", "계좌 규모 (예: \"10000\")"),
            _num("risk_pct", "한 거래에서 감수할 계좌 대비 리스크 비율(%) (예: \"1\")"),
            _num("entry", "진입가"),
            _num("stop", "손절가"),
        ),
        _position_size,
    ),
    Tool(
        "kelly_criterion",
        "켈리 기준 베팅 비율",
        "승률(%)과 평균 승리/손실 금액으로 켈리 비율(full·half·quarter)을 계산한다. f* = p − q/b. "
        "0 이하면 통계적 우위가 없다는 경고가 나온다.",
        (
            _num("win_rate_pct", "승률(%), 0과 100 사이 (예: \"55\")"),
            _num("avg_win", "평균 승리 금액 (0보다 커야 함)"),
            _num("avg_loss", "평균 손실 금액 — 절댓값으로 입력 (0보다 커야 함)"),
        ),
        _kelly_criterion,
    ),
    Tool(
        "risk_reward",
        "리스크·리워드 비율",
        "진입가·손절가·목표가로 방향(long/short)과 리스크·리워드 비율을 계산한다.",
        (_num("entry", "진입가"), _num("stop", "손절가"), _num("target", "목표가")),
        _risk_reward,
    ),
    Tool(
        "realized_pnl",
        "실현 손익(R-멀티플)",
        "청산된 포지션의 실제 청산가를 계획한 리스크(1R = |진입가−손절가|) 대비 R-멀티플로 환산하고 win/loss/breakeven을 판정한다.",
        (
            _num("entry", "진입가"),
            _num("stop", "손절가 (1R 산정용)"),
            _num("target", "목표가 (방향·계획 R 산정용)"),
            _num("exit_price", "실제 청산가"),
        ),
        _realized_pnl,
    ),
    Tool(
        "unrealized_pnl",
        "미실현 손익(R-멀티플)",
        "아직 청산되지 않은 포지션의 현재가 기준 손익을 R-멀티플로 계산한다 (profit/loss/breakeven).",
        (
            _num("entry", "진입가"),
            _num("stop", "손절가 (1R 산정용)"),
            _num("target", "목표가 (방향·계획 R 산정용)"),
            _num("current_price", "현재가 (예: quote 도구의 결과)"),
        ),
        _unrealized_pnl,
    ),
    Tool(
        "correlation",
        "피어슨 상관계수",
        "길이가 같은 두 숫자 시계열(예: 일별 수익률)의 피어슨 상관계수와 낮음/중간/높음 등급을 계산한다. 최소 3개 데이터 포인트가 필요하다.",
        (
            Param("series_a", "numbers", "첫 번째 숫자 배열"),
            Param("series_b", "numbers", "series_a와 길이가 같은 숫자 배열"),
        ),
        _correlation,
    ),
    Tool(
        "assess_edge",
        "성과의 통계적 유의성 판정",
        "거래별 R-멀티플로 \"이 성과가 우연이 아닌가\"를 판정한다: 거래 단위 Sharpe, t통계량, Probabilistic Sharpe Ratio, "
        "여러 조합 중 최고를 고른 효과를 반영한 Deflated Sharpe Ratio, 95% 신뢰에 필요한 최소 거래 수, 종합 판정. "
        "n_trials는 이 결과를 고르기까지 탐색한 파라미터 조합/전략 수다 — 1이면 \"파라미터를 이 데이터를 보기 전에 정했다\"는 가정이고, "
        "튜닝했다면 시도한 수를 넣어야 한다. 거래 단위 Sharpe는 연환산 Sharpe와 비교할 수 없고 거래가 서로 독립이라고 가정한다 — 같은 시기에 "
        "여러 종목이 함께 움직인 거래라면 groups(거래마다 하나씩, 예: 청산 월 \"2024-03\")를 함께 주면 묶음 평균 R을 한 관측으로 본 더 보수적인 검정을 "
        "clustered로 같이 돌려준다(두 판정이 갈리면 보수적인 쪽을 본다). 거래는 최소 5건 필요하다.",
        (
            Param("r_multiples", "numbers", "거래별 R-멀티플 배열 (예: [\"3\", \"-1\", \"-1\", \"2.5\", \"-1\", \"3\"])"),
            Param("n_trials", "integer", "탐색한 파라미터 조합/전략 수 (1 이상), 기본 1", required=False),
            Param(
                "groups",
                "texts",
                "거래별 묶음 라벨 배열 — r_multiples와 같은 길이 (예: 청산 월 [\"2024-01\", \"2024-01\", \"2024-02\", ...]). 주면 clustered 결과가 추가된다",
                required=False,
            ),
        ),
        _assess_edge,
    ),
    Tool(
        "portfolio_heat",
        "포트폴리오 히트(총 리스크%)",
        "동시 보유 포지션의 계좌 대비 리스크%를 합산해, 전부 손절될 때 계좌가 잃는 비율이 한도를 넘는지 확인한다. "
        "risk_pcts(직접 입력)와 positions_file(원장의 '보유중' 행을 읽음) 중 정확히 하나를 지정한다.",
        (
            Param("risk_pcts", "numbers", "포지션별 리스크% 배열 (예: [\"1\", \"1.5\", \"2\"])", required=False),
            Param("positions_file", "text", _POSITIONS_FILE_HELP, required=False),
            _num("max_heat_pct", "허용 한도(%) — 기본 \"6\"", required=False),
        ),
        _portfolio_heat,
    ),
    Tool(
        "quote",
        "현재가 조회",
        "티커의 현재가(없으면 가장 최근 종가)를 yfinance로 조회한다. 가격은 소수점 2자리 Decimal 문자열이다. 인터넷 연결이 필요하다.",
        (Param("ticker", "text", "티커 (예: \"AAPL\")"),),
        _quote,
        open_world=True,
    ),
    Tool(
        "history",
        "과거 일별 종가 조회",
        "티커의 기간별 일별 종가(배당·분할 조정)를 yfinance로 조회한다. 날짜 오름차순. 인터넷 연결이 필요하다.",
        (
            Param("ticker", "text", "티커 (예: \"AAPL\")"),
            Param("start", "text", "시작일 YYYY-MM-DD (포함)"),
            Param("end", "text", "종료일 YYYY-MM-DD (미포함)"),
        ),
        _history,
        open_world=True,
    ),
    Tool(
        "portfolio_dashboard",
        "보유 포지션 실시간 대시보드",
        "원장(positions.md)의 '보유중' 포지션 전체에 대해 실시간 시세·미실현 손익(R-멀티플)·포트폴리오 히트를 한 번에 계산한다. "
        "일부 티커의 조회가 실패해도 나머지는 계속 처리하고 실패는 errors에 담는다. 인터넷 연결이 필요하다.",
        (Param("positions_file", "text", f"{_POSITIONS_FILE_HELP} 생략하면 reports/positions.md", required=False),),
        _portfolio_dashboard,
        open_world=True,
    ),
    Tool(
        "backtest_run",
        "추세추종 백테스트",
        "SMA 상향 돌파 진입 + 고정% 손절 + 고정 R:R 목표가라는 기계적 근사 전략을 과거 시세로 시뮬레이션한다. "
        "⚠️ 이 전략은 4-agent 정성적 판단을 재현하지 않는다 — 규칙화할 수 있는 부분만 떼어낸 근사이며 "
        "미래 수익을 보장하지 않는다. 기본 파라미터는 2023~2025년에 튜닝된 값이고 기본은 무마찰이라 낙관적일 수 있으니 "
        "friction_pct(예: \"0.1\")를 함께 쓰는 것을 권한다. 결과의 significance는 이 성과가 우연이 아닌지 따진 것으로(거래가 독립이라고 가정), "
        "significance_by_month는 거래를 청산 월별로 묶어 독립 가정을 덜어낸 더 보수적인 검정이다 — 두 판정이 갈리면 보수적인 쪽을 본다. "
        "파라미터를 탐색했다면 n_trials를 꼭 넘겨야 한다. 티커마다 시세를 조회하므로 티커가 많으면 수십 초 걸릴 수 있다. "
        f"거래 목록은 기본으로 생략한다 (include_trades=true면 앞 {MAX_TRADES_IN_RESULT}건).",
        (
            Param("tickers", "texts", f"티커 배열 (예: [\"AAPL\", \"MSFT\"], 최대 {MAX_BACKTEST_TICKERS}개)"),
            Param("start", "text", "시작일 YYYY-MM-DD (포함)"),
            Param("end", "text", "종료일 YYYY-MM-DD (미포함)"),
            Param("sma_window", "integer", f"이동평균 기간(거래일), 기본 {backtest.DEFAULT_SMA_WINDOW}", required=False),
            _num("stop_pct", f"손절 폭(%, 진입가 대비), 기본 \"{backtest.DEFAULT_STOP_PCT}\"", required=False),
            _num("target_r_multiple", f"목표 R-멀티플, 기본 \"{backtest.DEFAULT_TARGET_R_MULTIPLE}\"", required=False),
            Param("max_hold_days", "integer", f"최대 보유일, 기본 {backtest.DEFAULT_MAX_HOLD_DAYS}", required=False),
            _num("risk_pct", "거래당 계좌 리스크 비율(%), 기본 \"1\"", required=False),
            _num("friction_pct", "거래 왕복 비용(수수료+슬리피지 근사, %), 기본 \"0\"(무마찰)", required=False),
            _num("max_heat_pct", "동시 보유 포지션 총 리스크% 한도 (예: \"6\"). 생략하면 한도 없음", required=False),
            Param("include_trades", "boolean", "true면 거래 목록을 포함한다 (기본 false)", required=False),
            Param(
                "n_trials",
                "integer",
                "이 파라미터를 고르기까지 탐색한 조합 수 (기본 1). 튜닝했다면 시도한 수를 넣어야 significance(다중검정 보정)가 의미 있다",
                required=False,
            ),
        ),
        _backtest_run,
        open_world=True,
    ),
    Tool(
        "backtest_walk_forward",
        "워크포워드 검증",
        "롤링 윈도우로 in-sample 구간에서만 파라미터를 고르고, 한 번도 보지 않은 다음 out-of-sample 구간에 적용해 과최적화 여부를 "
        "확인한다. ⚠️ backtest_run과 같은 기계적 근사 전략이며 4-agent 정성적 판단을 재현하지 않는다. "
        f"param_grid를 생략하면 기본 {len(backtest.DEFAULT_WALK_FORWARD_PARAM_GRID)}개 조합을 탐색한다. 윈도우별 in_sample_selection_check는 "
        "in-sample 최고 조합이 우연히 가장 잘 나온 것으로 설명되는 정도(Deflated Sharpe)이고, overall_out_of_sample.significance(와 청산 월로 묶은 "
        "significance_by_month)는 선택에 쓰이지 않은 구간의 성과가 우연이 아닌지 따진 것이다. 티커마다 시세를 조회한다.",
        (
            Param("tickers", "texts", f"티커 배열 (최대 {MAX_BACKTEST_TICKERS}개)"),
            Param("start", "text", "전체 검증 시작일 YYYY-MM-DD"),
            Param("end", "text", "전체 검증 종료일 YYYY-MM-DD"),
            Param("window_months", "integer", "in-sample(파라미터 선택) 구간 길이(개월), 기본 12", required=False),
            Param("step_months", "integer", "out-of-sample 구간 길이·롤링 스텝(개월), 기본 6", required=False),
            _num("risk_pct", "거래당 계좌 리스크 비율(%), 기본 \"1\"", required=False),
            _num("friction_pct", "거래 왕복 비용(%), 기본 \"0\"", required=False),
            _num("max_heat_pct", "동시 보유 포지션 총 리스크% 한도. 생략하면 한도 없음", required=False),
            Param(
                "param_grid",
                "param_grid",
                f"탐색할 파라미터 조합 배열 (최대 {MAX_PARAM_GRID_SIZE}개). 각 원소는 sma_window·stop_pct·target_r_multiple·"
                "max_hold_days 키를 모두 가진 객체",
                required=False,
            ),
        ),
        _backtest_walk_forward,
        open_world=True,
    ),
    Tool(
        "backtest_sweep",
        "파라미터 스윕과 시행 수 기록",
        "파라미터 조합 전체를 한 구간에서 백테스트해 순위를 매기고, **탐색한 시행 수(n_trials)를 결과에 기록**하며 1위 조합의 우연 여부를 "
        "시행들의 Sharpe 산포를 실측한 Deflated Sharpe로 판정한다(best.significance, 청산 월로 묶은 best.significance_by_month). "
        "⚠️ backtest_run과 같은 기계적 근사 전략이며 4-agent 정성적 판단을 재현하지 않는다. 같은 구간에서 고른 파라미터의 성과는 in-sample이라 "
        "backtest_walk_forward의 out-of-sample 같은 선택에 쓰이지 않은 구간에서 검증해야 한다. "
        f"param_grid를 생략하면 기본 {len(backtest.DEFAULT_WALK_FORWARD_PARAM_GRID)}개 조합을 탐색한다. 같은 데이터로 이미 탐색한 적이 있으면 "
        "prior_trials에 그 수(누적)를 넘겨야 보정이 맞는다 — 결과의 record 줄을 reports/tuning-log.md에 기록하는 용도다. 티커마다 시세를 한 번만 조회한다.",
        (
            Param("tickers", "texts", f"티커 배열 (최대 {MAX_BACKTEST_TICKERS}개)"),
            Param("start", "text", "시작일 YYYY-MM-DD"),
            Param("end", "text", "종료일 YYYY-MM-DD"),
            _num("risk_pct", "거래당 계좌 리스크 비율(%), 기본 \"1\"", required=False),
            _num("friction_pct", "거래 왕복 비용(%), 기본 \"0\"", required=False),
            _num("max_heat_pct", "동시 보유 포지션 총 리스크% 한도. 생략하면 한도 없음", required=False),
            Param(
                "param_grid",
                "param_grid",
                f"탐색할 파라미터 조합 배열 (최대 {MAX_PARAM_GRID_SIZE}개). 각 원소는 sma_window·stop_pct·target_r_multiple·"
                "max_hold_days 키를 모두 가진 객체",
                required=False,
            ),
            Param("prior_trials", "integer", "같은 데이터로 이미 탐색한 조합 수(누적, 0 이상), 기본 0", required=False),
            Param("top", "integer", f"출력할 상위 조합 수 (1 이상), 기본 {backtest.DEFAULT_SWEEP_TOP}. 시행 수와 유의성은 항상 전체 조합 기준", required=False),
        ),
        _backtest_sweep,
        open_world=True,
    ),
)

TOOLS_BY_NAME: dict[str, Tool] = {t.name: t for t in TOOLS}


# ---------------------------------------------------------------------------
# 프로토콜 처리
# ---------------------------------------------------------------------------


def _tool_error(message: str) -> dict:
    # 로컬 절대 경로(사용자 이름이 섞일 수 있음)가 모델·원격 서비스로 새지 않게 가린다.
    message = message.replace(str(REPO_ROOT), "<repo>")
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _call_tool(params: dict) -> dict:
    name = params.get("name")
    if not isinstance(name, str):
        raise RpcError(INVALID_PARAMS, "name은 문자열이어야 합니다.")
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise RpcError(INVALID_PARAMS, "arguments는 객체여야 합니다.")

    try:
        args = tool.validate(arguments)
        # stdout은 프로토콜 전용이다 — 도구(또는 yfinance 같은 라이브러리)의 출력은 stderr로 돌린다.
        with contextlib.redirect_stdout(sys.stderr):
            result = tool.handler(args)
        text = json.dumps(result, ensure_ascii=False, indent=2)
    except (ValueError, RuntimeError, DecimalException) as exc:
        return _tool_error(str(exc))
    except OSError as exc:
        return _tool_error(f"파일을 읽을 수 없습니다: {type(exc).__name__}")
    except Exception as exc:  # 서버가 죽지 않도록 — 원인은 stderr에 남기고 모델에는 요약만 준다
        traceback.print_exc(file=sys.stderr)
        return _tool_error(f"내부 오류({type(exc).__name__}): {exc}")
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _is_modern(params: dict) -> bool:
    meta = params.get("_meta")
    return isinstance(meta, dict) and META_VERSION_KEY in meta


def _complete(result: dict, modern: bool) -> dict:
    """2026-07-28 이후 결과에는 resultType이 필수다. 이전 세대 클라이언트에는 붙이지 않는다."""
    return {"resultType": "complete", **result} if modern else result


def _dispatch(method: str, params: dict) -> dict:
    modern = _is_modern(params)
    if modern:
        requested = params["_meta"][META_VERSION_KEY]
        if requested not in MODERN_VERSIONS:
            raise RpcError(
                UNSUPPORTED_PROTOCOL_VERSION,
                "Unsupported protocol version",
                {"supported": list(SUPPORTED_VERSIONS), "requested": requested},
            )

    if method == "initialize":
        requested_version = params.get("protocolVersion")
        version = requested_version if requested_version in LEGACY_VERSIONS else LEGACY_VERSIONS[0]
        return {
            "protocolVersion": version,
            "capabilities": CAPABILITIES,
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        }
    if method == "ping":
        return _complete({}, modern)
    if method == "server/discover":
        return _complete(
            {
                "supportedVersions": list(SUPPORTED_VERSIONS),
                "capabilities": CAPABILITIES,
                "_meta": {META_SERVER_INFO_KEY: {"name": SERVER_NAME, "version": SERVER_VERSION}},
                "instructions": INSTRUCTIONS,
                "ttlMs": LIST_TTL_MS,
                "cacheScope": "public",
            },
            True,
        )
    if method == "tools/list":
        result: dict[str, Any] = {"tools": [t.listing() for t in TOOLS]}
        if modern:
            result.update({"ttlMs": LIST_TTL_MS, "cacheScope": "public"})
        return _complete(result, modern)
    if method == "tools/call":
        return _complete(_call_tool(params), modern)
    raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")


def _error_response(msg_id: Any, code: int, message: str, data: Any = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": error}


def handle_message(message: Any) -> dict | None:
    """JSON-RPC 메시지 하나를 처리해 응답을 돌려준다. 알림(notification)·클라이언트 응답이면 None."""
    if not isinstance(message, dict):
        return _error_response(None, INVALID_REQUEST, "Invalid Request: 메시지는 JSON 객체여야 합니다.")

    method = message.get("method")
    if method is None and ("result" in message or "error" in message):
        return None  # 클라이언트가 보낸 응답 — 서버는 요청을 보내지 않으므로 무시한다.

    msg_id = message.get("id")
    if "id" in message and (isinstance(msg_id, bool) or not isinstance(msg_id, (str, int))):
        return _error_response(None, INVALID_REQUEST, "Invalid Request: id는 문자열 또는 정수여야 합니다.")
    if not isinstance(method, str):
        return _error_response(msg_id, INVALID_REQUEST, "Invalid Request: method가 없거나 문자열이 아닙니다.")
    if "id" not in message:
        return None  # 알림(notifications/initialized, notifications/cancelled 등)에는 응답하지 않는다.

    params = message.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _error_response(msg_id, INVALID_PARAMS, "params는 객체여야 합니다.")

    try:
        result = _dispatch(method, params)
    except RpcError as exc:
        return _error_response(msg_id, exc.code, exc.message, exc.data)
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def serve(stdin, stdout) -> None:
    """stdin에서 줄 단위 JSON-RPC 메시지를 읽어 처리하고, 응답을 stdout에 한 줄씩 쓴다.

    stdin이 닫히면(EOF) 종료한다 — MCP stdio 전송의 정상 종료 신호다.
    응답은 `ensure_ascii=True`로 직렬화한다: 비ASCII 문자가 전부 `\\uXXXX`로 이스케이프돼
    stdout의 인코딩(Windows 콘솔 코드페이지 등)에 영향받지 않고, 줄 구분자(U+2028 등)가
    메시지 중간에 끼어들 일도 없다.
    """
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            reply = _error_response(None, PARSE_ERROR, "Parse error")
        else:
            try:
                reply = handle_message(message)
            except Exception:  # 한 메시지의 버그로 서버 전체가 죽지 않게 한다
                traceback.print_exc(file=sys.stderr)
                reply = _error_response(None, INTERNAL_ERROR, "Internal error")
        if reply is None:
            continue
        try:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()
        except BrokenPipeError:
            return  # 클라이언트가 먼저 연결을 끊음


def main(argv: list[str] | None = None) -> int:
    force_utf8_stdio()

    parser = argparse.ArgumentParser(
        prog="mcp_server.py",
        description="tools/의 계산·조회 도구를 읽기 전용 MCP 서버(stdio)로 노출한다. MCP 클라이언트가 실행하는 용도다.",
    )
    parser.parse_args(argv)

    # 클라이언트는 비ASCII를 이스케이프하지 않고 UTF-8로 보내기도 한다 — Windows 기본 코드페이지로
    # 읽으면 한글이 깨지므로 stdin도 UTF-8로 고정한다.
    reconfigure = getattr(sys.stdin, "reconfigure", None)
    if reconfigure is not None:
        with contextlib.suppress(ValueError, OSError):
            reconfigure(encoding="utf-8", errors="replace")

    if sys.stdin.isatty():
        print("MCP stdio 서버입니다. 직접 실행하지 말고 MCP 클라이언트에 등록해 사용하세요 (tools/README.md 참고).", file=sys.stderr)

    serve(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
