"""시세 조회용 연결 재사용.

requests는 새 연결마다 인증서 묶음 파일을 다시 읽는다. 이 PC에서는 그때마다 1.2~3초가 걸려서
(2026-12-22 확인) 종목이나 스레드가 늘어난 만큼 늦어졌다. 인증서를 메모리에 한 번만 올려 모든
연결이 같이 쓰고, 연결 자체도 스레드마다 하나씩 이어 쓴다. 인증서와 주소 검증은 그대로 한다.
"""
from __future__ import annotations

import os
import ssl
import threading
from pathlib import Path

import certifi
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.ssl_ import create_urllib3_context

_local = threading.local()
_lock = threading.Lock()
_contexts: dict[str, ssl.SSLContext] = {}
DEFAULT_TIMEOUT = 20


def _bundle() -> str:
    """requests가 고르는 것과 같은 인증서 묶음."""
    return os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or certifi.where()


def _context(path: str) -> ssl.SSLContext:
    with _lock:
        if path not in _contexts:
            context = create_urllib3_context()
            context.load_verify_locations(cadata=Path(path).read_text(encoding="utf-8"))
            _contexts[path] = context
        return _contexts[path]


class _SharedCertificates(HTTPAdapter):
    """미리 읽어 둔 인증서로 검증하는 연결. 다른 묶음을 지정한 요청은 원래 방식으로 넘긴다."""

    def __init__(self):
        self._path = _bundle()
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = _context(self._path)
        super().init_poolmanager(*args, **kwargs)

    def cert_verify(self, conn, url, verify, cert):
        if url.lower().startswith("https") and verify in (True, self._path) and not cert:
            conn.cert_reqs, conn.ca_certs, conn.ca_cert_dir = "CERT_REQUIRED", None, None
        else:
            super().cert_verify(conn, url, verify, cert)


def session() -> requests.Session:
    """이 스레드가 쓰는 연결. Session은 여러 스레드가 함께 쓰기에 안전하지 않아 따로 둔다."""
    current = getattr(_local, "session", None)
    if current is None:
        current = requests.Session()
        try:
            current.mount("https://", _SharedCertificates())
        except (OSError, ValueError):                     # 묶음 파일을 못 읽으면 원래 방식으로 연결한다
            pass
        _local.session = current
    return current


class _ReusingRequests:
    """FinanceDataReader의 requests 자리에 넣는 대역. get만 바꾸고 나머지는 그대로 넘긴다."""

    def get(self, url, **kwargs):
        kwargs.setdefault("timeout", DEFAULT_TIMEOUT)      # FDR은 제한 시간 없이 기다린다
        return session().get(url, **kwargs)

    def __getattr__(self, name):
        return getattr(requests, name)


def reuse_fdr_connections() -> bool:
    """FDR의 국내 일봉 조회(네이버)가 연결을 이어 쓰게 한다. 모듈 구조가 다르면 그대로 둔다."""
    try:
        from FinanceDataReader.naver import data as reader
    except ImportError:
        return False
    if getattr(reader, "requests", None) is not requests:
        return isinstance(getattr(reader, "requests", None), _ReusingRequests)
    reader.requests = _ReusingRequests()
    return True
