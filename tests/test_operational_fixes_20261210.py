"""2026-12-10 운영 장부 점검에서 찾은 결함의 회귀 테스트.

10/29~12/10 대형주 계좌의 매수 41건이 '실적일 조회 불가'로 거부되어, 10/15 손절로 44%까지
내려간 주식 비중을 설계 60%로 되돌리지 못하고 47%에 멈춰 있었다. 오류 로그 대신 배치율 미달
경보만 떴다. 원인은 세 겹이었다.

1) yfinance(curl_cffi)가 한글 경로의 인증서 파일을 열지 못했다.
2) DART가 돌려준 인증키 오류 응답을 고유번호 ZIP 캐시에 그대로 덮어썼다.
3) 바스켓의 비중 맞춤 매수에도 단기 매매용 실적일 필터가 조회 실패 시 막는 방식으로 걸렸다.

같은 기간 계획기는 1주 단위 보충 매수로 산 종목을 며칠 뒤 '비중 초과'로 되팔았다.
"""
from __future__ import annotations

import io
import zipfile
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.basket_rebalancer import BasketRebalancer


# ---------------------------------------------------------------- 인증서 경로

def test_ascii_copy_moves_non_ascii_bundle(tmp_path):
    from core.tls_paths import ascii_copy_of

    src_dir = tmp_path / "개인폴더"
    src_dir.mkdir()
    src = src_dir / "cacert.pem"
    src.write_bytes(b"-----BEGIN CERTIFICATE-----\nabc\n")
    target_dir = tmp_path / "ascii_certs"

    copied = ascii_copy_of(str(src), [target_dir])

    assert copied == str(target_dir / "cacert.pem")
    assert (target_dir / "cacert.pem").read_bytes() == src.read_bytes()
    # 원본이 바뀌면 다시 복사한다.
    src.write_bytes(b"-----BEGIN CERTIFICATE-----\nxyz\n")
    assert ascii_copy_of(str(src), [target_dir]) == copied
    assert (target_dir / "cacert.pem").read_bytes().endswith(b"xyz\n")


def test_ascii_path_is_left_alone(tmp_path):
    from core.tls_paths import ascii_copy_of

    src = tmp_path / "cacert.pem"
    src.write_bytes(b"x")
    assert ascii_copy_of(str(src), [tmp_path / "unused"]) == str(src)
    assert not (tmp_path / "unused").exists()


def test_curl_default_bundle_is_redirected(tmp_path, monkeypatch):
    curl_module = pytest.importorskip("curl_cffi.curl")
    import core.tls_paths as tls

    src_dir = tmp_path / "한글경로"
    src_dir.mkdir()
    src = src_dir / "cacert.pem"
    src.write_bytes(b"pem")
    monkeypatch.setattr(curl_module, "DEFAULT_CACERT", str(src))
    monkeypatch.setattr(tls, "_applied", None)
    monkeypatch.setenv("QUANT_CA_BUNDLE_DIR", str(tmp_path / "certs"))

    applied = tls.ensure_curl_ca_bundle()

    assert applied == str(tmp_path / "certs" / "cacert.pem")
    assert curl_module.DEFAULT_CACERT == applied
    applied.encode("ascii")


# ---------------------------------------------------------------- DART 캐시

def _zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "CORPCODE.xml",
            "<result><list><corp_code>00126380</corp_code><stock_code>005930</stock_code></list></result>",
        )
    return buf.getvalue()


class _Resp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


ERROR_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><result><status>010</status>'
    "<message>등록되지 않은 인증키입니다.</message></result>"
).encode("utf-8")


def test_dart_error_response_does_not_replace_valid_cache(tmp_path, monkeypatch):
    import os
    import core.dart_loader as dl

    cache = tmp_path / "dart_corpCode.zip"
    cache.write_bytes(_zip_bytes())
    os.utime(cache, (0, 0))  # 오래된 캐시 → 갱신 시도
    monkeypatch.setattr(dl, "_CORP_CODE_CACHE_PATH", cache)
    monkeypatch.setattr(dl.urllib.request, "urlopen", lambda *a, **k: _Resp(ERROR_XML))

    loader = dl.DartEarningsLoader("bad-key")

    assert loader.get_corp_code("005930") == "00126380"
    assert zipfile.is_zipfile(cache)
    assert "010" in loader.last_error


def test_dart_corrupt_cache_is_reported_not_trusted(tmp_path, monkeypatch):
    import core.dart_loader as dl

    cache = tmp_path / "dart_corpCode.zip"
    cache.write_bytes(ERROR_XML)  # 예전 버그가 남긴 캐시
    monkeypatch.setattr(dl, "_CORP_CODE_CACHE_PATH", cache)
    monkeypatch.setattr(dl.urllib.request, "urlopen", lambda *a, **k: _Resp(ERROR_XML))

    loader = dl.DartEarningsLoader("bad-key")

    assert loader.get_corp_code("005930") is None
    assert "010" in loader.last_error


def test_dart_valid_download_replaces_corrupt_cache(tmp_path, monkeypatch):
    import core.dart_loader as dl

    cache = tmp_path / "dart_corpCode.zip"
    cache.write_bytes(ERROR_XML)
    monkeypatch.setattr(dl, "_CORP_CODE_CACHE_PATH", cache)
    monkeypatch.setattr(dl.urllib.request, "urlopen", lambda *a, **k: _Resp(_zip_bytes()))

    assert dl.DartEarningsLoader("good-key").get_corp_code("005930") == "00126380"
    assert zipfile.is_zipfile(cache)


# ---------------------------------------------------------------- 바스켓 실적일 필터

def test_skips_earnings_filter_reads_basket_policy():
    from core.basket_risk import skips_earnings_filter

    assert skips_earnings_filter({"risk": {"earnings_filter": "skip"}}) is True
    assert skips_earnings_filter({"risk": {"earnings_filter": "apply"}}) is False
    assert skips_earnings_filter({"risk": {}}) is False
    assert skips_earnings_filter({"risk": {"earnings_filter": "모름"}}) is False


def test_hold_basket_config_skips_earnings_and_trades_on_bands():
    import yaml
    from pathlib import Path

    cfg = yaml.safe_load(Path("config/baskets.yaml").read_text(encoding="utf-8"))["baskets"]
    hold = cfg["kr_diversified_hold"]
    assert hold["risk"]["earnings_filter"] == "skip"
    assert hold["rebalance"]["band_trading"] is True
    # 적립 계좌는 ETF라 원래 실적 필터 대상이 아니다. 설정을 바꾸지 않는다.
    assert "earnings_filter" not in (cfg["kr_pocket"].get("risk") or {})


def _executor(monkeypatch):
    from tests.test_order_safety_hardening import (
        _executor_without_external_initialization,
        _minimal_risk_config,
    )

    config = _minimal_risk_config()
    config.trading["skip_earnings_days"] = 3
    executor = _executor_without_external_initialization(config=config)
    monkeypatch.setattr("core.order_executor.get_all_positions", lambda **kwargs: [])
    monkeypatch.setattr(
        executor.risk_manager, "check_correlation_risk",
        lambda *args, **kwargs: {"scale": 1.0, "reason": ""},
    )
    executor._gap_up_entry_check = lambda *args, **kwargs: {"allowed": True, "reason": ""}
    return executor


def test_policy_buy_with_exemption_never_queries_earnings(monkeypatch):
    executor = _executor(monkeypatch)
    monkeypatch.setattr(
        "core.earnings_filter.is_near_earnings",
        lambda *a, **k: pytest.fail("면제한 바스켓 주문은 실적일을 조회하지 않는다"),
    )

    result = executor.execute_buy_quantity(
        symbol="005930", price=100_000, quantity=1, capital=1_000_000,
        available_cash=1_000_000, strategy="safety_test",
        weight_policy_managed=True, earnings_filter_exempt=True,
    )

    assert not result.get("earnings_filter_blocked")


def test_exemption_needs_weight_policy(monkeypatch):
    executor = _executor(monkeypatch)
    monkeypatch.setattr("core.earnings_filter.is_near_earnings", lambda *a, **k: (True, "실적일 조회 불가"))

    result = executor.execute_buy_quantity(
        symbol="005930", price=100_000, quantity=1, capital=1_000_000,
        available_cash=1_000_000, strategy="safety_test",
        earnings_filter_exempt=True,
    )

    assert result["success"] is False
    assert result["earnings_filter_blocked"] is True


# ---------------------------------------------------------------- 허용 범위 리밸런싱

def _pos(symbol, avg_price, quantity):
    return SimpleNamespace(symbol=symbol, avg_price=avg_price, quantity=quantity)


def _rebalancer(monkeypatch, *, holdings, positions, total_value, band_trading=True,
                cooldown=None, target_stock_weight=0.60, min_trade=200_000):
    rb = BasketRebalancer.__new__(BasketRebalancer)
    rb.basket_name = "t"
    rb.basket = {"target_stock_weight": target_stock_weight, "risk": {}}
    rb.holdings = holdings
    rb.account_key = "acct"
    rb.execution_strategy = "acct"
    rb.rebalance_cfg = {
        "min_trade_amount": min_trade, "max_turnover_ratio": 0.15,
        "drift_threshold": 0.08, "deployment_band": 0.03, "band_trading": band_trading,
    }
    rb._target_stock_weight = target_stock_weight
    rb._risk_params = {"diversification": {"min_cash_ratio": 0.0}}
    rb.config = MagicMock()
    rb.config.trading = {"mode": "paper"}
    rb.portfolio_mgr = MagicMock()
    rb.portfolio_mgr.get_portfolio_summary.return_value = {"total_value": total_value}
    monkeypatch.setattr("core.basket_rebalancer.get_all_positions", lambda **kw: positions)
    monkeypatch.setattr("core.basket_rebalancer.symbols_in_reentry_cooldown", lambda *a, **k: dict(cooldown or {}))
    return rb


def _oct28_book():
    """2026-10-28 장부를 단순화: 9종목 중 3종목 손절 쿨다운, POSCO는 범위 안 초과."""
    names = ["005930", "035420", "005380", "051910", "005490", "055550", "035720", "012330", "105560"]
    holdings = {s: 1 / 9 for s in names}
    prices = {"005930": 213_000, "035420": 230_000, "005380": 296_000, "051910": 300_000,
              "005490": 283_000, "055550": 91_500, "035720": 31_100, "012330": 300_000,
              "105560": 160_000}
    positions = [
        _pos("005490", 333_750, 3),   # 849,000원 — 슬리브 목표 562,000원보다 많다(-5.7%p)
        _pos("035420", 229_500, 3),   # 690,000
        _pos("051910", 302_167, 2),   # 600,000
        _pos("055550", 97_100, 6),    # 549,000
        _pos("035720", 35_537, 18),   # 559,800
        _pos("105560", 156_000, 3),   # 480,000
    ]
    cooldown = {"005930": "60일 재진입 차단", "005380": "60일 재진입 차단", "012330": "60일 재진입 차단"}
    return holdings, prices, positions, cooldown


def test_underdeployed_account_does_not_sell_inside_band(monkeypatch):
    holdings, prices, positions, cooldown = _oct28_book()
    rb = _rebalancer(monkeypatch, holdings=holdings, positions=positions,
                     total_value=8_430_000, cooldown=cooldown)

    should, reason = rb.should_rebalance(prices)
    orders = rb.plan_rebalance(prices)

    assert should is True and "주식 비중이 목표보다" in reason
    assert [o for o in orders if o.action == "SELL"] == []
    codes = {d["symbol"]: d["code"] for d in rb._plan_diagnostics}
    assert codes.get("005490") == "WITHIN_BAND"


def test_legacy_mode_still_trims_inside_band(monkeypatch):
    """옵션을 켜지 않은 바스켓은 예전 동작 그대로다(10/28에 실제로 일어난 매도)."""
    holdings, prices, positions, cooldown = _oct28_book()
    rb = _rebalancer(monkeypatch, holdings=holdings, positions=positions,
                     total_value=8_430_000, cooldown=cooldown, band_trading=False)

    orders = rb.plan_rebalance(prices)

    assert [(o.symbol, o.action, o.quantity) for o in orders if o.action == "SELL"] == [("005490", "SELL", 1)]


def test_out_of_band_name_is_still_corrected(monkeypatch):
    holdings = {"A": 0.5, "B": 0.5}
    prices = {"A": 10_000, "B": 10_000}
    # 주식 슬리브 600만 원: A 400만(66.7%), B 200만(33.3%) → 각각 ±16.7%p
    positions = [_pos("A", 10_000, 400), _pos("B", 10_000, 200)]
    rb = _rebalancer(monkeypatch, holdings=holdings, positions=positions, total_value=10_000_000)

    orders = rb.plan_rebalance(prices)

    actions = {(o.symbol, o.action) for o in orders}
    assert ("A", "SELL") in actions and ("B", "BUY") in actions


def test_overdeployed_account_trims_largest_overweight_first(monkeypatch):
    holdings = {"A": 1 / 3, "B": 1 / 3, "C": 1 / 3}
    prices = {"A": 10_000, "B": 10_000, "C": 10_000}
    # 총 1,000만, 주식 690만(69%) vs 목표 60%. 종목별로는 모두 허용 범위(8%p) 안.
    positions = [_pos("A", 10_000, 240), _pos("B", 10_000, 230), _pos("C", 10_000, 220)]
    rb = _rebalancer(monkeypatch, holdings=holdings, positions=positions, total_value=10_000_000)

    should, _ = rb.should_rebalance(prices)
    orders = rb.plan_rebalance(prices)

    assert should is True
    sells = [o for o in orders if o.action == "SELL"]
    assert sells and sells[0].symbol == "A"
    assert all("배치율 초과" in o.reason for o in sells)
    assert not [o for o in orders if o.action == "BUY"]
    sold = sum(o.quantity * o.price for o in sells)
    stock_after = 6_900_000 - sold
    # 목표(600만)에서 밴드(30만) 안으로 들어오되 목표 밑으로 크게 내려가지 않는다.
    assert 5_700_000 <= stock_after <= 6_300_000


# ---------------------------------------------------------------- 헬스: 반복 거부

def test_repeated_rejections_surface_cause():
    from core.operator_health import repeated_rejection_notes

    msg = "매수 거부 005490: 실적일 조회 불가: lookup failed: curl: (77) ...; corp code missing"
    events = [
        (datetime(2026, 12, d, 10, 10), "basket_rebalance:kr_diversified_hold", "005490", msg)
        for d in (2, 3, 4, 8, 9, 10)
    ] + [
        (datetime(2026, 12, 10, 10, 10), "basket_rebalance:kr_pocket", "069500", "매수 거부 069500: 사용 가능 현금 부족"),
    ]

    notes = repeated_rejection_notes(events, date(2026, 12, 10))

    assert len(notes) == 1
    assert "kr_diversified_hold" in notes[0] and "005490" in notes[0]
    assert "6일째" in notes[0] and "실적일 조회 불가" in notes[0]


def test_old_rejections_outside_window_are_ignored():
    from core.operator_health import repeated_rejection_notes

    events = [
        (datetime(2026, 10, d, 10, 10), "basket_rebalance:x", "A", "매수 거부 A: 사용 가능 현금 부족")
        for d in (1, 2, 3, 6)
    ]
    assert repeated_rejection_notes(events, date(2026, 12, 10)) == []


_HOLD = "basket_rebalance:kr_diversified_hold"
_EARNINGS_MSG = "매수 거부 012330: 실적일 조회 불가: lookup failed: curl: (77)"


def _rejections(symbol, days, month=12):
    return [(datetime(2026, month, d, 10, 10), _HOLD, symbol, _EARNINGS_MSG.replace("012330", symbol)) for d in days]


def test_rejection_note_clears_once_the_symbol_is_bought():
    from core.operator_health import repeated_rejection_notes

    events = _rejections("012330", (8, 9, 10))
    # 12/10 10:10에 거부된 뒤, 다음 사이클(12/11 10:10)에 체결됐다.
    fills = [(datetime(2026, 12, 11, 10, 10, 30), _HOLD, "012330")]
    assert repeated_rejection_notes(events, date(2026, 12, 11), fills=fills) == []


def test_rejection_note_stays_when_the_fill_came_before_the_rejections():
    from core.operator_health import repeated_rejection_notes

    events = _rejections("012330", (8, 9, 10))
    earlier_fill = [(datetime(2026, 10, 23, 10, 10), _HOLD, "012330")]
    other_account = [(datetime(2026, 12, 11, 10, 10), "basket_rebalance:kr_pocket", "012330")]

    notes = repeated_rejection_notes(events, date(2026, 12, 10), fills=earlier_fill + other_account)

    assert len(notes) == 1 and "012330 매수가 3일째" in notes[0]


def test_rejection_note_drops_when_rejections_stopped():
    from core.operator_health import repeated_rejection_notes

    # 실제 사례: 005490은 11/26~12/04 거부 뒤 리밸런싱이 다른 종목을 사기로 바꿔 거부가 끊겼다.
    events = _rejections("005490", (1, 2, 3, 4)) + _rejections("035720", (8, 9, 10))
    notes = repeated_rejection_notes(events, date(2026, 12, 10))

    assert len(notes) == 1 and "035720" in notes[0]


def test_rejection_note_survives_a_weekend_gap():
    from core.operator_health import repeated_rejection_notes

    # 수·목·금 거부, 월요일 아침 점검(사이클 전) — 아직 풀린 것이 아니다.
    events = _rejections("012330", (2, 3, 4))
    assert len(repeated_rejection_notes(events, date(2026, 12, 7))) == 1


def _cycle(day, start=(10, 10, 26), end=(10, 11, 3), baskets="['kr_diversified_hold', 'kr_pocket']", error_for=None):
    rows = [(datetime(2026, 12, day, *start), "CYCLE_START", None, f"리밸런싱 사이클 시작: {baskets}")]
    if error_for:
        rows.append((datetime(2026, 12, day, start[0], start[1] + 1), "CYCLE_ERROR", error_for, "바스켓 리밸런싱 실패"))
    if end:
        rows.append((datetime(2026, 12, day, *end), "CYCLE_END", None, "리밸런싱 사이클 종료: 스냅샷 2/2 저장"))
    return rows


def _kakao_rejections():
    # 실제 기록: 12/08~12/10 10:10:3x에 거부, 같은 날 사이클은 10:10:0x에 시작했다.
    return [(datetime(2026, 12, d, 10, 10, 33), _HOLD, "035720", "매수 거부 035720: 실적일 조회 불가: lookup failed")
            for d in (8, 9, 10)]


def test_rejection_note_clears_after_a_clean_cycle_without_rejection():
    from core.operator_health import repeated_rejection_notes

    # 12/11 사이클은 카카오를 다시 거부하지 않았다(이미 목표 비중이라 사지 않음).
    cycles = _cycle(10, start=(10, 10, 5), end=(10, 10, 42)) + _cycle(11)
    assert repeated_rejection_notes(_kakao_rejections(), date(2026, 12, 11), cycles=cycles) == []


def test_rejection_note_stays_when_only_the_rejecting_cycle_finished():
    from core.operator_health import repeated_rejection_notes

    # 거부가 난 그 사이클의 종료 기록만으로는 풀렸다고 보지 않는다.
    cycles = _cycle(10, start=(10, 10, 5), end=(10, 10, 42))
    assert len(repeated_rejection_notes(_kakao_rejections(), date(2026, 12, 10), cycles=cycles)) == 1


def test_rejection_note_stays_when_the_later_cycle_failed_for_that_account():
    from core.operator_health import repeated_rejection_notes

    failed = _cycle(11, error_for=_HOLD)          # 이 계좌에서 오류 — 매수를 시도하지 못했을 수 있다
    unfinished = _cycle(11, end=None)             # 끝나지 않은 사이클
    other_basket = _cycle(11, baskets="['kr_pocket']")  # 이 계좌를 돌리지 않은 사이클
    for cycles in (failed, unfinished, other_basket):
        notes = repeated_rejection_notes(_kakao_rejections(), date(2026, 12, 11), cycles=cycles)
        assert len(notes) == 1 and "035720" in notes[0], cycles


def test_rejection_note_clears_when_another_account_failed_in_the_later_cycle():
    from core.operator_health import repeated_rejection_notes

    cycles = _cycle(11, error_for="basket_rebalance:kr_pocket")
    assert repeated_rejection_notes(_kakao_rejections(), date(2026, 12, 11), cycles=cycles) == []


# ---------------------------------------------------------------- 계획: 주문 단계 투자 비중 상한

def _dec11_book(*, hyundai_bought=False):
    """2026-12-11 사이클 뒤 장부(12/14 사이클 직전). 삼성전자·현대차는 0주, 나머지는 범위 안."""
    names = ["005930", "035420", "005380", "051910", "005490", "055550", "035720", "012330", "105560"]
    holdings = {s: 1 / 9 for s in names}
    prices = {"005930": 178_500, "035420": 159_100, "005380": 272_000, "051910": 254_000,
              "005490": 280_250, "055550": 86_200, "035720": 30_800, "012330": 381_750,
              "105560": 145_200}
    positions = [
        _pos("035420", 159_100, 4),   # 636,400
        _pos("051910", 254_000, 3),   # 762,000 — 목표보다 무겁지만 범위 안
        _pos("005490", 280_250, 2),   # 560,500
        _pos("055550", 86_200, 9),    # 775,800 — 목표보다 무겁지만 범위 안
        _pos("035720", 30_800, 18),   # 554,400
        _pos("012330", 381_750, 1),   # 381,750
        _pos("105560", 145_200, 4),   # 580,800
    ]
    cash = 4_099_847
    if hyundai_bought:
        positions.append(_pos("005380", 272_000, 2))
        cash -= 544_000
    total = sum(p.avg_price * p.quantity for p in positions) + cash
    return holdings, prices, positions, total


def test_plan_buys_only_up_to_the_order_time_investment_cap(monkeypatch):
    holdings, prices, positions, total = _dec11_book()
    rb = _rebalancer(monkeypatch, holdings=holdings, positions=positions, total_value=total)

    orders = rb.plan_rebalance(prices)

    buys = {o.symbol: o for o in orders if o.action == "BUY"}
    # 12/14 실제 계획은 삼성전자 3주 + 현대차 2주(합계 63.9%)였고 삼성전자가 주문 단계에서 거부됐다.
    assert buys["005380"].quantity == 2
    assert buys["005930"].quantity == 2 and "투자 비중 상한까지만" in buys["005930"].reason
    invested_after = sum(p.avg_price * p.quantity for p in positions) + sum(
        o.quantity * o.price * 1.005 for o in buys.values())
    assert invested_after / total <= 0.63
    assert not [o for o in orders if o.action == "SELL"]


def test_plan_skips_a_buy_the_cap_would_shrink_below_min_trade(monkeypatch):
    holdings, prices, positions, total = _dec11_book(hyundai_bought=True)
    rb = _rebalancer(monkeypatch, holdings=holdings, positions=positions, total_value=total,
                     min_trade=500_000)

    orders = rb.plan_rebalance(prices)

    assert "005930" not in {o.symbol for o in orders if o.action == "BUY"}
    codes = {d["symbol"]: d["code"] for d in rb._plan_diagnostics}
    assert codes.get("005930") == "INVESTMENT_CAP"


def test_plan_cap_leaves_buys_with_room_untouched(monkeypatch):
    holdings, prices, positions, total = _dec11_book()
    # 현금을 늘려 주식 비중을 낮추면 두 종목 모두 목표까지 산다.
    rb = _rebalancer(monkeypatch, holdings=holdings, positions=positions, total_value=total + 2_000_000)

    buys = {o.symbol: o for o in rb.plan_rebalance(prices) if o.action == "BUY"}

    assert all("투자 비중 상한" not in o.reason for o in buys.values())


def test_capped_buy_does_not_trigger_a_trim_sale(monkeypatch):
    holdings, prices, positions, total = _dec11_book(hyundai_bought=True)
    rb = _rebalancer(monkeypatch, holdings=holdings, positions=positions, total_value=total)

    orders = rb.plan_rebalance(prices)

    # 12/15 실제: 삼성전자 3주로 합계가 63%를 넘자 '배치율 초과 조정'으로 LG화학 1주를
    # -15.9%에 팔았고, 정작 삼성전자 매수는 거부됐다. 상한까지만 사면 팔 이유가 없다.
    assert not [o for o in orders if o.action == "SELL"]
    assert [(o.symbol, o.quantity) for o in orders if o.action == "BUY"] == [("005930", 2)]


# ---------------------------------------------------------------- 주문: 최근 승률 기준

def _losing_history_executor(monkeypatch):
    executor = _executor(monkeypatch)
    executor.risk_manager.risk_params["performance_degradation"] = {
        "enabled": True, "recent_trades": 20, "min_win_rate": 0.35,
    }
    monkeypatch.setattr("core.earnings_filter.is_near_earnings", lambda *a, **k: (False, ""))
    # 12/15 대형주 계좌: 매도 10건 중 이익 2건(승률 20%).
    sells = [SimpleNamespace(pnl=19_000)] * 2 + [SimpleNamespace(pnl=-50_000)] * 8
    return executor, sells


def test_policy_buy_is_not_blocked_by_recent_win_rate(monkeypatch):
    executor, sells = _losing_history_executor(monkeypatch)
    monkeypatch.setattr(
        "database.repositories.get_recent_sell_trades",
        lambda *a, **k: pytest.fail("목표 비중표 주문은 최근 승률을 조회하지 않는다"),
    )

    result = executor.execute_buy_quantity(
        symbol="005930", price=100_000, quantity=1, capital=1_000_000,
        available_cash=1_000_000, strategy="safety_test",
        weight_policy_managed=True, earnings_filter_exempt=True,
    )

    assert not result.get("performance_degradation_blocked")


def test_signal_buy_is_still_blocked_by_recent_win_rate(monkeypatch):
    executor, sells = _losing_history_executor(monkeypatch)
    monkeypatch.setattr("database.repositories.get_recent_sell_trades", lambda *a, **k: sells)

    result = executor.execute_buy_quantity(
        symbol="005930", price=100_000, quantity=1, capital=1_000_000,
        available_cash=1_000_000, strategy="safety_test",
    )

    assert result["success"] is False
    assert result.get("performance_degradation_blocked") is True
    assert "승률 20.0%" in result["reason"]
