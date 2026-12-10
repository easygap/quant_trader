"""yfinance가 쓰는 curl_cffi가 한글이 들어간 경로의 인증서 파일을 못 여는 문제를 피한다.

curl_cffi는 certifi의 cacert.pem 경로를 libcurl에 그대로 넘기는데, Windows의 libcurl은
그 경로에 한글이 있으면 파일을 열지 못한다(curl: (77) error setting certificate verify
locations). 이 프로젝트는 `C:\\y2026\\99_개인폴더\\...` 아래에 있어서 yfinance 요청이 전부
실패했다. 실적일 조회도 그중 하나라 2026-10-29부터 6주 동안 대형주 계좌의 매수 41건이
'실적일 조회 불가'로 거부됐고, 주식 비중이 설계 60%에서 47%까지 내려갔다.

인증서 파일을 영문 경로에 복사하고 curl_cffi의 기본 경로를 그쪽으로 바꾼다. 검증을 끄지 않는다.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from loguru import logger

_ENV_DIR = "QUANT_CA_BUNDLE_DIR"
_applied: str | None = None


def _is_ascii(path: str) -> bool:
    try:
        path.encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def _candidate_dirs() -> list[Path]:
    dirs = []
    if os.environ.get(_ENV_DIR):
        dirs.append(Path(os.environ[_ENV_DIR]))
    dirs.append(Path(tempfile.gettempdir()) / "quant_trader_certs")
    for env in ("PROGRAMDATA", "PUBLIC"):
        if os.environ.get(env):
            dirs.append(Path(os.environ[env]) / "quant_trader_certs")
    return [d for d in dirs if _is_ascii(str(d))]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ascii_copy_of(source: str, dirs: list[Path] | None = None) -> str | None:
    """source를 영문 경로에 복사해 그 경로를 돌려준다. 이미 영문 경로면 그대로 돌려준다."""
    if _is_ascii(source):
        return source
    src = Path(source)
    if not src.is_file():
        return None
    want = _digest(src)
    for folder in dirs if dirs is not None else _candidate_dirs():
        target = folder / "cacert.pem"
        try:
            if not target.is_file() or _digest(target) != want:
                folder.mkdir(parents=True, exist_ok=True)
                tmp = folder / f"cacert.{os.getpid()}.tmp"
                shutil.copyfile(src, tmp)
                os.replace(tmp, target)
            return str(target)
        except OSError as exc:
            logger.debug("인증서 복사 실패 {}: {}", folder, exc)
    return None


def ensure_curl_ca_bundle() -> str | None:
    """curl_cffi 기본 인증서 경로가 영문 경로가 되게 한다. 바꾼(또는 이미 쓰던) 경로를 돌려준다."""
    global _applied
    try:
        import curl_cffi.curl as curl_module
    except Exception:
        return None
    current = str(getattr(curl_module, "DEFAULT_CACERT", "") or "")
    if not current or _is_ascii(current):
        return current or None
    if _applied and _is_ascii(_applied):
        curl_module.DEFAULT_CACERT = _applied
        return _applied
    copied = ascii_copy_of(current)
    if copied is None:
        logger.warning("curl 인증서 경로에 한글이 있어 영문 경로로 옮기려 했으나 실패했다: {}", current)
        return None
    curl_module.DEFAULT_CACERT = copied
    _applied = copied
    logger.debug("curl 인증서 파일을 영문 경로에서 읽는다: {}", copied)
    return copied
