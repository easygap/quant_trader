"""Read-only research view; explicit refresh collects prices in a bounded child.

This module does not import the trading executor or initialize a database. Opening
the dashboard reads saved research; only a refresh request contacts data providers.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import time

from aiohttp import web
from loguru import logger

ROOT = Path(__file__).resolve().parent.parent


def get_research_desk_json() -> dict:
    from core.market_research import read_market_research
    from core.research_evidence import read_evidence_journal

    # A broken research file must not hide the other half of the desk.
    try:
        market = read_market_research()
    except Exception:
        logger.warning("시장 관찰 자료 읽기 실패")
        market = {"status": "unavailable", "issues": ["저장해 둔 시세를 읽지 못했습니다."]}
    try:
        evidence = read_evidence_journal()
    except Exception:
        logger.warning("투자 가설 자료 읽기 실패")
        evidence = {"status": "ATTENTION", "entries": [], "issues": ["투자 아이디어 메모를 읽지 못했습니다."]}
    return {"research_only": True, "market": market, "evidence": evidence}


def get_market_json() -> dict:
    """오늘의 시장과 할 일. 저장된 데이터와 DB만 읽고, 하나가 고장 나도 다른 하나는 보여 준다."""
    from core.market_board import read_market_board
    from core.operations_desk import read_desk
    from monitoring.web_dashboard import _active_ledger_mode

    try:
        market = read_market_board()
        market.pop("etf_sizes", None)
    except Exception:
        logger.warning("오늘의 시장 자료 읽기 실패")
        market = {"status": "unavailable", "issues": ["저장해 둔 시장 데이터를 읽지 못했습니다"]}
    try:
        desk = read_desk(_active_ledger_mode())
    except Exception:
        logger.opt(exception=True).warning("할 일 목록 읽기 실패")
        desk = {"status": "unavailable", "todos": [], "accounts": []}
    return {"research_only": True, "market": market, "desk": desk}


async def run_research_refresh() -> None:
    """Kill a stuck vendor fetch without blocking the web server or trading loop."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / "tools" / "market_research.py"),
        cwd=str(ROOT), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        code = await asyncio.wait_for(process.wait(), timeout=120)
        if code != 0:
            raise RuntimeError("market research collection failed")
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


class ResearchRefresh:
    def __init__(self):
        self.task = None
        self.completed = None

    async def _collect(self):
        await run_research_refresh()
        self.completed = time.monotonic()
        return await asyncio.to_thread(get_research_desk_json)

    def _finished(self, task):
        # Retrieve exceptions even if every browser disconnected in the meantime.
        if not task.cancelled():
            task.exception()
        if self.task is task:
            self.task = None

    async def refresh(self):
        if self.task is None:
            if self.completed is not None and time.monotonic() - self.completed < 30:
                return await asyncio.to_thread(get_research_desk_json)
            self.task = asyncio.create_task(self._collect())
            self.task.add_done_callback(self._finished)
        # Every concurrent tab receives the same success OR failure. Disconnecting
        # one client cannot kill the shared collection or queue repeated timeouts.
        return await asyncio.shield(self.task)

    async def close(self):
        task = self.task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


REFRESH_KEY = web.AppKey("research_refresh", ResearchRefresh)


async def handle_research(_request):
    return web.json_response(await asyncio.to_thread(get_research_desk_json))


async def handle_market(_request):
    return web.json_response(await asyncio.to_thread(get_market_json))


async def handle_refresh(request):
    from monitoring.web_dashboard import _is_local_origin

    if not _is_local_origin(request) or request.headers.get("X-Requested-With") != "quant-dashboard":
        return web.json_response({"error": "이 컴퓨터에서 연 화면에서만 새로 받을 수 있습니다."}, status=403)
    try:
        return web.json_response(await request.app[REFRESH_KEY].refresh())
    except asyncio.TimeoutError:
        return web.json_response({"error": "시간이 너무 걸려 멈췄습니다. 지금 보이는 시세의 날짜를 확인해 주세요."}, status=504)
    except Exception:
        logger.warning("시장 관찰 자료 갱신 실패")
        return web.json_response({"error": "시세를 받지 못했습니다. 잠시 후 다시 시도해 주세요."}, status=503)


def register_research_routes(app):
    app[REFRESH_KEY] = ResearchRefresh()
    async def close_research(application):
        await application[REFRESH_KEY].close()
    app.on_cleanup.append(close_research)
    app.router.add_get("/api/research", handle_research)
    app.router.add_get("/api/market", handle_market)
    app.router.add_post("/api/research/refresh", handle_refresh)
