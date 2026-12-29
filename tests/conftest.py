"""Pytest 전역 설정 — 운영 DB 보호.

이 프로젝트의 여러 테스트는 `init_database()` 후 TradeHistory/Position 등 모든 행을
삭제하거나 BUY/SELL lifecycle을 기록한다. DB 경로가 격리되어 있지 않으면 이 테스트들이
운영용 `data/quant_trader.db`를 그대로 비우거나 오염시켜, paper pilot 증거(60영업일 누적)
의 원천 데이터를 파괴한다. 실제로 이것이 반복적인 "DB 복구(restore)" 작업의 근본 원인이었다.

해결: 테스트 세션 시작 시점(어떤 테스트도 DB에 접근하기 전)에 `QUANT_DB_PATH`를 임시 파일로
설정하고, 캐싱된 Config 싱글톤과 SQLAlchemy 엔진 글로벌을 리셋한다. config_loader가
`QUANT_DB_PATH`를 읽어 SQLite 경로를 덮어쓰므로, 이후 모든 DB 접근은 임시 DB로 격리된다.
싱글톤을 리셋하는 테스트들도 sticky한 env override 덕분에 임시 DB로 다시 빌드된다.

명시적으로 `QUANT_DB_PATH`를 지정한 경우(예: 특정 DB로 통합 검증)에는 그대로 존중한다.
"""

import atexit
import os
import shutil
import tempfile
from pathlib import Path


def _isolate_session_path(name, *, prefix, filename=None):
    """Only create/clean paths owned by this pytest process, never caller paths."""
    if os.environ.get(name):
        return
    directory = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    os.environ[name] = str(directory / filename if filename else directory)
    # Capture the exact newly-created directory now. Tests may later change env;
    # looking the path up during shutdown could delete a caller-owned directory.
    atexit.register(shutil.rmtree, directory, ignore_errors=True)


def pytest_configure(config):
    # Automatic research hooks must never launch real provider collection in tests.
    os.environ.setdefault("QUANT_RESEARCH_AUTOMATION_DISABLED", "true")
    for name in ("QUANT_RESEARCH_OPERATIONS_DIR", "QUANT_PAPER_VALIDATION_DIR", "QUANT_MARKET_INTELLIGENCE_DIR", "QUANT_DAILY_OBSERVATION_DIR", "QUANT_MARKET_BOARD_DIR"):
        _isolate_session_path(name, prefix="quant_test_research_")
    # 리스크 오버레이 상태 파일(data/overlay_state/*.json)도 운영 파일이다. 테스트가
    # 운영 바스켓의 '추세 아래/낙폭 발동' 상태를 덮어쓰지 않도록 임시 디렉터리로 격리한다.
    _isolate_session_path("QUANT_OVERLAY_STATE_DIR", prefix="quant_test_overlay_")
    # 대시보드 런타임 상태·live 런타임 락도 운영 파일이다(2026-09-23 확인: 테스트 실행이
    # data/dashboard_runtime_state.json에 가짜 신호를 남기고 data/.live_runtime.lock을
    # 잡았다 — 같은 시각의 실제 live 실행은 '다른 런타임 실행 중'으로 중단된다).
    _isolate_session_path("QUANT_DASHBOARD_STATE_PATH", prefix="quant_test_dash_", filename="dashboard_runtime_state.json")
    _isolate_session_path("QUANT_RUNTIME_LOCK_DIR", prefix="quant_test_lock_")

    # 사용자가 명시적으로 DB 경로를 지정했다면 존중한다.
    if os.environ.get("QUANT_DB_PATH"):
        return

    tmpdir = tempfile.mkdtemp(prefix="quant_test_db_")
    os.environ["QUANT_DB_PATH"] = str(Path(tmpdir) / "test_quant_trader.db")

    # 이미 로드되었을 수 있는 Config 싱글톤과 엔진 글로벌을 리셋하여
    # 다음 접근 시 격리된 임시 DB로 다시 빌드되도록 한다.
    try:
        from config.config_loader import Config
        Config._instance = None
    except Exception:
        pass
    try:
        import database.models as _m
        _m._engine = None
        _m._ScopedSession = None
        _m._SessionFactory = None
        # 격리된 임시 DB에 스키마를 생성해 둔다. 일부 evidence/report 함수는
        # init_database()를 호출하지 않는 테스트에서도 trade_history 등을 조회하므로,
        # 스키마가 없으면 "no such table" 오류가 난다. (기존엔 운영 DB에 테이블이
        # 우연히 존재해 통과하던 latent 결합을 격리하면서 드러난 부분.)
        _m.init_database()
    except Exception:
        pass

    atexit.register(lambda: shutil.rmtree(tmpdir, ignore_errors=True))


# ---------------------------------------------------------------------------
# 운영 추적 파일 일괄 격리 (DB 격리와 같은 원리, reports/ 오염 방지)
#
# 섹터 맵 캐시(reports/sector_map_cache.json)는 git 추적되는 운영 캐시인데
# (상관관계 리스크 체크가 소비), 개별 테스트가 monkeypatch를 잊으면 테스트
# 데이터가 운영 캐시를 덮어쓴다 — 백업 오염(2026-06-11 발견)과 동형의 경로.
# autouse로 전 테스트에서 임시 경로로 강제한다.
# ---------------------------------------------------------------------------
import pytest


@pytest.fixture(autouse=True)
def _isolate_sector_map_cache(tmp_path, monkeypatch):
    try:
        import core.data_collector as _dc
        monkeypatch.setattr(_dc, "SECTOR_MAP_CACHE_PATH", tmp_path / "sector_map_cache.json")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 전역 거래 HALT 격리 (DB·캐시 격리와 같은 원리)
#
# HALT는 OperationEvent에 append-only로 쌓이고 '최신 이벤트가 이긴다'. 테스트 세션은
# 임시 DB 하나를 공유하므로, 한 테스트가 켠 HALT는 정리하지 않으면 그 뒤 모든 테스트의
# 신규 BUY를 막는다. 실제로 CI에서 live SELL 체결 미확인 테스트가 켠 HALT가 뒤따르는
# 매수 테스트들로 번져 무더기 실패를 만들었다(2026-08-26).
#
# 개별 테스트의 규율(각자 clear 호출)에 맡기면 새 테스트가 추가될 때마다 다시 샌다 —
# 공용 인프라에서 강제한다(standing lesson: 격리는 공용 인프라에 둔다).
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolate_global_trading_halt():
    yield
    try:
        from database.models import OperationEvent, get_session
        from database.repositories import TRADING_HALT_CLEARED, TRADING_HALT_SET

        session = get_session()
        try:
            leaked = (
                session.query(OperationEvent)
                .filter(
                    OperationEvent.event_type.in_(
                        (TRADING_HALT_SET, TRADING_HALT_CLEARED)
                    )
                )
                .count()
            )
            if leaked:
                session.query(OperationEvent).filter(
                    OperationEvent.event_type.in_(
                        (TRADING_HALT_SET, TRADING_HALT_CLEARED)
                    )
                ).delete(synchronize_session=False)
                session.commit()
        finally:
            session.close()
    except Exception:
        # 스키마 미생성 등으로 정리에 실패해도 테스트 결과를 바꾸지 않는다.
        pass



# ---------------------------------------------------------------------------
# 연구 증거·런타임 원장 격리
#
# paper_evidence/paper_runtime/paper_pilot은 reports/ 아래 상대 경로에 원장을 쓴다.
# 개별 테스트가 경로를 바꾸는 걸 잊으면 운영 원장에 테스트 기록이 쌓인다 —
# 2026-09-23 확인: 테스트 실행이 reports/paper_evidence/daily_evidence_scoring.jsonl에
# execution_backed=True인 '실제 paper' 기록을 남기고 pilot_audit.jsonl을 늘렸다.
# 먼저 임시 경로로 돌려 두고, 경로를 직접 지정하는 테스트는 그 위에 덮어쓴다.
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolate_research_ledgers(tmp_path_factory, monkeypatch):
    base = tmp_path_factory.mktemp("ledgers")
    targets = (
        ("core.paper_evidence", "EVIDENCE_DIR", base / "paper_evidence"),
        ("core.paper_evidence", "PROMOTION_DIR", base / "promotion"),
        ("core.evidence_collector", "EVIDENCE_DIR", base / "paper_evidence"),
        ("core.paper_runtime", "RUNTIME_DIR", base / "paper_runtime"),
        ("core.paper_runtime", "APPROVED_STRATEGIES_PATH", base / "approved_strategies.json"),
        ("core.paper_preflight", "RUNTIME_DIR", base / "paper_runtime"),
        ("core.paper_pilot", "RUNTIME_DIR", base / "paper_runtime"),
        ("core.paper_pilot", "PILOT_AUTH_FILE", base / "paper_runtime" / "pilot_authorizations.jsonl"),
        ("core.paper_pilot", "PILOT_AUDIT_FILE", base / "paper_runtime" / "pilot_audit.jsonl"),
    )
    for module_name, attr, path in targets:
        try:
            module = __import__(module_name, fromlist=[attr])
        except Exception:
            continue
        if hasattr(module, attr):
            monkeypatch.setattr(module, attr, path)
    yield


# ---------------------------------------------------------------------------
# 정규장 봉 확인 요청 차단 (core/regular_session.py)
#
# 2026-09-14 이후 날짜가 든 가짜 일봉을 쓰는 테스트가 확인용 시세를 실제로 조회하지 않게 한다.
# 연속 실패 횟수는 모듈에 남으므로 테스트마다 0으로 되돌린다. 필요한 테스트는 직접 덮어쓴다.
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolate_regular_session_lookup(monkeypatch):
    import core.regular_session as regular_session

    def refuse(symbol, day):
        raise RuntimeError("테스트에서는 정규장 시세를 조회하지 않는다")

    monkeypatch.setattr(regular_session, "fetch_regular_bars", refuse)
    monkeypatch.setattr(regular_session, "fetch_regular_price", refuse)
    monkeypatch.setattr(regular_session, "_failures", 0)
    monkeypatch.setattr(regular_session, "_failed_at", 0.0)
