"""2026-12-10 운영 장부 점검에서 찾은 결함의 회귀 테스트.

10/29~12/10 대형주 계좌의 매수 41건이 '실적일 조회 불가'로 거부되어, 10/15 손절로 44%까지
내려간 주식 비중을 설계 60%로 되돌리지 못하고 47%에 멈춰 있었다. 오류 로그 대신 배치율 미달
경보만 떴다. 원인은 세 겹이었다.

1) yfinance(curl_cffi)가 한글 경로의 인증서 파일을 열지 못했다.
2) DART가 돌려준 인증키 오류 응답을 고유번호 ZIP 캐시에 그대로 덮어썼다.
3) 바스켓의 비중 맞춤 매수에도 단기 매매용 실적일 필터가 조회 실패 시 막는 방식으로 걸렸다.

"""
from __future__ import annotations

import io
import zipfile
from datetime import date, datetime

import pytest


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


def test_hold_basket_config_skips_earnings():
    import yaml
    from pathlib import Path

    cfg = yaml.safe_load(Path("config/baskets.yaml").read_text(encoding="utf-8"))["baskets"]
    hold = cfg["kr_diversified_hold"]
    assert hold["risk"]["earnings_filter"] == "skip"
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
