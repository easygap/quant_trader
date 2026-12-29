"""할 일과 계좌 상태. 계좌가 지금 왜 이렇게 움직이는지, 언제까지 무엇을 해야 하는지 모은다.

2026년 11월 23일부터 12월 10일까지 대형주 계좌의 한 종목 자리가 13거래일 동안 비어 있었다.
'비중 미달'은 아침마다 떠 있었지만 며칠째인지, 언제까지 고쳐야 하는지는 어디에도 없었다.
운용사는 정해 둔 비중에서 벗어나면 며칠 안에 고칠지, 평소 규칙을 벗어난 예외가 언제 끝나는지를
장부에 적고 기한이 지나면 급을 올린다.

읽기만 한다. 주문·비중·설정을 바꾸지 않고, 네트워크도 쓰지 않는다.
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping

from core.holding_watch import blocked_symbols, still_held

ROOT = Path(__file__).resolve().parents[1]
KINDS = {"owner": "직접 할 일", "check": "확인할 일", "exception": "임시 설정", "defect": "알려진 문제"}
RESEARCH = {"failed": "탈락", "waiting": "대기", "shelved": "보류", "adopted": "채택"}
STAGES = {"review": "점검", "warn": "손절 임박", "stop": "손절 기준 도달"}
CALENDAR_DAYS = 21


def _date(value: Any) -> date:
    return value if type(value) is date else date.fromisoformat(str(value)[:10])


def load_desk_config(path: str | Path | None = None) -> dict:
    from config.config_loader import load_yaml

    config = load_yaml(str(path or ROOT / "config" / "operations_desk.yaml"))
    validate_config(config)
    return config


def validate_config(config: Any) -> None:
    if not isinstance(config, dict) or config.get("version") != 1:
        raise ValueError("operations_desk.yaml의 version은 1이어야 합니다")
    for key in ("soon_days", "drift_notice_sessions", "drift_deadline_sessions", "note_valid_days"):
        if type(config.get(key)) is not int or config[key] < 1:
            raise ValueError(f"{key}는 1 이상의 정수여야 합니다")
    seen = set()
    for item in config.get("items") or []:
        if not item.get("id") or item["id"] in seen or item.get("kind") not in KINDS or not item.get("title") or not item.get("detail"):
            raise ValueError(f"할 일 {item.get('id')!r}의 id, kind, title, detail을 확인하세요")
        if _date(item["since"]) > _date(item["due"]):
            raise ValueError(f"{item['id']}: 기한이 시작일보다 빠릅니다")
        if item["kind"] == "exception" and not item.get("revert"):
            raise ValueError(f"{item['id']}: 임시 설정(exception)에는 되돌리는 방법(revert)을 적어야 합니다")
        if item.get("done"):
            _date(item["done"])
        seen.add(item["id"])
    for entry in config.get("research") or []:
        if not entry.get("id") or entry["id"] in seen or entry.get("status") not in RESEARCH or not entry.get("title") \
                or not entry.get("finding") or not entry.get("next"):
            raise ValueError(f"연구 {entry.get('id')!r}의 id, status, title, finding, next를 확인하세요")
        _date(entry["registered"])
        if entry["status"] in {"failed", "adopted", "shelved"}:
            _date(entry["decided"])
        seen.add(entry["id"])
    for event in config.get("events") or []:
        _date(event["date"])
        if not event.get("title"):
            raise ValueError("일정에는 title이 필요합니다")
    for note in config.get("holding_notes") or []:
        _date(note["date"])
        if not note.get("symbol") or not note.get("why"):
            raise ValueError("점검 기록에는 symbol과 why가 필요합니다")


# ------------------------------------------------------------------
# 계산(순수 함수)
# ------------------------------------------------------------------

def _due(day: date, today: date, soon: int) -> dict:
    left = (day - today).days
    return {"due": day.isoformat(), "days_left": left, "state": "overdue" if left < 0 else "soon" if left <= soon else "open"}


def _day_gap(valuation: Mapping[str, Any], basket: Mapping[str, Any], blocked: Mapping[str, Any]) -> dict | None:
    """그날 주식 비중이 설계와 얼마나 달랐고, 그 가운데 지금 고칠 수 있는 몫이 얼마인가(총자산 대비 비율)."""
    context = valuation.get("context") or {}
    equity = next((a for a in (context.get("allocation") or {}).get("assets") or [] if a.get("asset") == "equity"), None)
    total = float(valuation.get("total_value") or 0)
    if not equity or total <= 0:
        return None
    defensive = ((basket.get("overlays") or {}).get("defensive_symbol")) or None
    weights = {str(s): float(w) for s, w in (basket.get("holdings") or {}).items() if str(s) != str(defensive)}
    prices = {str(p["symbol"]): float(p["price"]) for p in context.get("positions") or [] if p.get("price")}
    held = {str(p["symbol"]): float(p["quantity"]) * float(p["price"]) / total for p in context.get("positions") or [] if p.get("price")}
    share = sum(weights.values()) or 1.0
    short = {s: max(0.0, equity["target"] * w / share - held.get(s, 0.0)) for s, w in weights.items()}
    gap = float(equity["gap"])
    fixable = gap if gap > 0 else -min(-gap, sum(v for s, v in short.items() if s not in blocked))
    rule = basket.get("rebalance") or {}
    # 1주가 비싸면 반 주보다 작은 차이는 사고팔아도 줄지 않는다.
    lots = [max(1, math.ceil(float(rule.get("min_trade_amount") or 0) / prices[s])) * prices[s] for s in weights if s in prices]
    limit = max(float(rule.get("deployment_band") or 0.03), min(lots, default=0.0) / 2 / total)
    return {"stock": float(equity["actual"]), "gap": gap, "fixable": fixable, "limit": limit,
            "empty": sorted((s for s, v in short.items() if s not in blocked and s not in held), key=str),
            "waiting": sorted(s for s in blocked if short.get(s, 0) > 0)}


def weight_drift(valuations: Iterable[Mapping[str, Any]], basket: Mapping[str, Any], trades: Iterable[Mapping[str, Any]], *,
                 today: date) -> dict | None:
    """주식 비중이 허용 범위를 벗어난 채 며칠째인가(거래일).

    손절한 종목은 정해진 기간 다시 사지 않으므로 그 몫은 비어 있는 것이 정상이다. 그 몫을 빼고도
    범위를 벗어난 날만 센다. 2026년 11월에는 재매수 금지로 빈 자리와 주문이 막혀 못 채운 자리가
    한 숫자로 보여 6주 동안 구분되지 않았다. 판정이 빠진 날은 세지 않고 건너뛴다.
    """
    trades = list(trades)
    by_day: dict[str, dict | None] = {}
    for v in sorted((v for v in valuations if v.get("kind") != "close"), key=lambda v: str(v.get("measured_at") or v["date"])):
        day = str(v["date"])[:10]
        if day <= today.isoformat():
            by_day[day] = _day_gap(v, basket, blocked_symbols(basket, trades, date.fromisoformat(day))) or by_day.get(day)
    known = [(d, g) for d, g in sorted(by_day.items(), reverse=True) if g]
    if not known:
        return None
    latest = known[0][1]
    sessions, since = 0, None
    for day, gap in known:
        if abs(gap["fixable"]) <= gap["limit"]:
            break
        sessions, since = sessions + 1, day
    return {"as_of": known[0][0], "stock_pct": round(latest["stock"] * 100, 1), "gap_pct": round(latest["gap"] * 100, 1),
            "fixable_pct": round(latest["fixable"] * 100, 1),
            "limit_pct": round(latest["limit"] * 100, 1), "out_of_range": abs(latest["gap"]) > latest["limit"],
            "sessions": sessions, "since": since, "empty": latest["empty"], "waiting": latest["waiting"]}


def stance(basket: Mapping[str, Any], overlay: Mapping[str, Any] | None, design_fraction: float | None,
           stock_weight: float | None = None) -> dict:
    """이 계좌가 지금 시장에서 하는 일과, 무엇이 바뀌면 달라지는지.

    stock_weight는 지금 실제 주식 비중이다. 비중을 줄인 계좌가 손실 조건에서 벗어나려면 지수가
    얼마나 올라야 하는지 셈하는 데 쓴다.
    """
    from core.basket_risk import basket_risk_config, stop_basis
    from core.risk_overlays import parse_overlay_config

    cfg = parse_overlay_config(dict(basket))
    changes: list[str] = []
    if not cfg.any_enabled:
        share = f"주식 비중 {design_fraction:.0%}를" if design_fraction else "정해 둔 비중을"
        stop = basket_risk_config(dict(basket))["stop_loss_pct"]
        if stop:
            fall = (f"매수 후 KODEX 200보다 {stop:.0%} 넘게 밀린" if stop_basis(dict(basket))[0] == "relative"
                    else f"매수가 대비 {stop:.0%} 넘게 빠진")
            changes.append(f"{fall} 종목이 나오면 그 종목만 손절합니다.")
        return {"now": f"시장이 오르든 내리든 {share} 유지합니다.", "why": [], "changes": changes, "scale": 1.0}
    if not overlay:
        return {"now": "아직 판단 기록이 없습니다.", "why": [], "changes": [], "scale": None}

    scale = float(overlay.get("scale", 1.0))
    if scale < 1.0:
        share = "절반으로" if abs(scale - 0.5) < 1e-9 else f"원래의 {scale:.0%}로"
        now = f"주식 비중을 {share} 줄이고 나머지는 CD금리 ETF에 넣어 뒀습니다."
    else:
        now = "원래 주식 비중을 그대로 유지하고 있습니다."
    why = []
    rel, dd = overlay.get("trend_rel_to_ma"), overlay.get("drawdown")
    if cfg.trend.enabled and rel is not None:
        name = {"KS200": "코스피200"}.get(cfg.trend.index_symbol, cfg.trend.index_symbol)
        why.append(f"{name} 지수가 {cfg.trend.ma_days}일선보다 {abs(rel):.1%} {'아래' if rel < 0 else '위'}에 있습니다.")
        if overlay.get("trend_below"):
            changes.append(f"지수가 여기서 {(1 + cfg.trend.band) / (1 + rel) - 1:.1%} 오르면 추세 조건이 풀립니다. "
                           f"{cfg.trend.ma_days}일선이 내려오면 덜 올라도 됩니다.")
        else:
            changes.append(f"지수가 여기서 {1 - (1 - cfg.trend.band) / (1 + rel):.1%} 빠지면 주식 비중을 줄입니다.")
    if cfg.drawdown.enabled and dd is not None:
        why.append(f"계좌는 고점 대비 {abs(dd):.1%} 빠졌습니다.")
        if overlay.get("drawdown_active"):
            need = (1 + cfg.drawdown.release) / (1 + dd) - 1
            line = f"계좌가 여기서 {need:.1%} 회복하면 낙폭 조건이 풀립니다."
            if stock_weight and 0 < stock_weight < 1:
                line += f" 지금 주식 비중이 {stock_weight:.0%}라 지수로는 {need / stock_weight:.0%}쯤 올라야 하는 폭입니다."
            changes.append(line)
        else:
            changes.append(f"계좌가 고점 대비 {abs(cfg.drawdown.trigger):.0%} 빠지면 주식 비중을 줄입니다.")
    if overlay.get("trend_below") and overlay.get("drawdown_active"):
        changes.append("두 조건이 다 풀려야 원래 비중으로 돌아갑니다.")
    return {"now": now, "why": why, "changes": changes, "scale": scale}


def upcoming(events: Iterable[Mapping[str, Any]], holidays: set[str], today: date, days: int = CALENDAR_DAYS) -> list[dict]:
    """앞으로 며칠 안의 휴장일, 늦게 여는 날, 등록해 둔 일정."""
    from core.krx_session import _SPECIAL_SESSIONS

    last = today + timedelta(days=days)
    rows = [{"date": d, "title": "휴장", "detail": ""} for d in holidays
            if today <= _date(d) <= last and _date(d).weekday() < 5]
    rows += [{"date": d.isoformat(), "title": f"{opening:%H시} 개장".lstrip("0"), "detail": f"{closing:%H:%M} 마감"}
             for d, (opening, closing) in _SPECIAL_SESSIONS.items() if today <= d <= last]
    rows += [{"date": _date(e["date"]).isoformat(), "title": e["title"], "detail": e.get("detail", "")}
             for e in events if today <= _date(e["date"]) <= last]
    return sorted(rows, key=lambda r: r["date"])


def build_desk(config: Mapping[str, Any], *, today: date, holidays: set[str], accounts: list[Mapping[str, Any]],
               board: Mapping[str, Any] | None = None) -> dict:
    """화면과 주간 보고에 쓰는 할 일, 계좌 상태, 일정.

    accounts: {key, name, basket(설정), overlay, design_fraction, valuations, trades, missing_deposits}.
    board: core.market_board가 저장한 자료(종목별 점검표가 들어 있다).
    """
    soon = config["soon_days"]
    todos: list[dict] = []
    items = config.get("items") or []
    for item in items:
        if item.get("done") or item["kind"] == "exception" or _date(item["since"]) > today + timedelta(days=soon):
            continue
        if item["kind"] == "defect" and (_date(item["due"]) - today).days > soon:
            continue                                                     # 기한이 먼 결함은 결함 목록에만 둔다
        todos.append({"id": item["id"], "kind": item["kind"], "title": item["title"], "detail": item["detail"],
                      **_due(_date(item["due"]), today, soon)})
    exceptions = []
    for item in items:
        if item["kind"] != "exception" or item.get("done"):
            continue
        row = {"id": item["id"], "title": item["title"], "detail": item["detail"], "since": _date(item["since"]).isoformat(),
               "revert": item["revert"], **_due(_date(item["due"]), today, soon)}
        exceptions.append(row)
        if row["state"] != "open":
            todos.append({"id": item["id"], "kind": "exception", "title": f"임시 설정 재검토: {item['title']}",
                          "detail": f"되돌리는 방법: {item['revert']}.", **{k: row[k] for k in ("due", "days_left", "state")}})

    notes = config.get("holding_notes") or []
    watch = (board or {}).get("holdings") or {}
    rows = []
    for account in accounts:
        name = account["name"]
        drift = weight_drift(account.get("valuations") or [], account["basket"], account.get("trades") or [], today=today)
        labels = account["basket"].get("holding_names") or {}
        if drift:
            drift["empty"] = [labels.get(s, s) for s in drift["empty"]]
            drift["waiting"] = [labels.get(s, s) for s in drift["waiting"]]
        if drift and drift["sessions"] >= config["drift_notice_sessions"]:
            limit, gap = config["drift_deadline_sessions"], drift["fixable_pct"]
            todos.append({
                "id": f"drift:{account['key']}", "kind": "check", "due": None, "days_left": limit - drift["sessions"],
                "state": "overdue" if drift["sessions"] > limit else "soon",
                "title": f"{name}: 주식 비중이 {drift['sessions']}거래일째 목표보다 {abs(gap):.1f}%p {'높습니다' if gap > 0 else '모자랍니다'}",
                "detail": f"{limit}거래일이 지나도 차이가 {drift['limit_pct']:.0f}%p 안으로 줄지 않으면 주문이 막힌 건 아닌지 확인하세요."
                          + (f" 아직 못 산 종목: {', '.join(drift['empty'])}." if gap < 0 and drift["empty"] else "")})
        missing = account.get("missing_deposits") or []
        if missing:
            months = ", ".join(f"{int(m['month'][5:])}월" for m in missing)
            todos.append({"id": f"deposit:{account['key']}", "kind": "owner", "due": None, "days_left": None, "state": "open",
                          "title": f"{name}: {months} 적립금 기록이 없습니다",
                          "detail": f"계획한 금액에서 {sum(m['shortfall'] for m in missing):,.0f}원이 모자랍니다. 실제로 넣었다면 기록해야 수익률이 맞게 나옵니다."})
        checks = watch.get(account["key"]) or {}
        # 점검표는 전날 장 마감 뒤에 만든다. 오늘 아침에 판 종목이 아직 남아 있을 수 있다.
        holdings = []
        for row in still_held(checks.get("holdings") or [], account.get("trades") or []):
            note = next((n for n in reversed(notes) if str(n["symbol"]) == row["symbol"]
                         and 0 <= (today - _date(n["date"])).days <= config["note_valid_days"]), None)
            holdings.append({**row, "note": {**{k: str(v) for k, v in note.items()}} if note else None})
            if row["stage"] == "ok":
                continue
            if row["stage"] == "review" and note:
                continue
            compared = row["market_pct"] is not None                     # 매수가 기준으로 손절하는 계좌는 시장과 비교하지 않는다
            if row["stage"] == "stop":
                detail = "종가가 손절 기준에 닿았습니다. 다음 실행 때 장중 가격으로 다시 확인하고 팔지 결정합니다."
            elif compared:
                detail = (f"매수 후 수익률은 {row['return_pct']:+.1f}%, 같은 기간 KODEX 200은 {row['market_pct']:+.1f}%입니다. "
                          f"여기서 시장보다 {abs(row['room_pct']):.1f}% 더 밀리면 자동으로 손절합니다.")
            else:
                detail = f"여기서 {abs(row['room_pct']):.1f}% 더 빠지면 자동으로 손절합니다."
            measured = f"{'시장 대비' if compared else '매수 후'} {row['relative_pct']:+.1f}%"
            day = row.get("as_of") or checks["as_of"]                    # 시세를 못 받은 종목은 앞서 계산한 날짜가 붙어 온다
            if (board or {}).get("status") == "stale" or day != checks["as_of"]:
                measured = f"{_korean_date(day)} 종가 기준 {measured}"
            todos.append({"id": f"watch:{row['symbol']}", "kind": "check", "due": None, "days_left": None,
                          "state": "open" if row["stage"] == "review" else "soon",
                          "title": f"{row['name']}: {STAGES[row['stage']]} ({measured})",
                          "detail": detail + ("" if row["stage"] == "stop" else " 왜 부진한지, 처음 산 이유가 아직 맞는지 확인해서 적어 두세요.")})
        rows.append({"key": account["key"], "name": name,
                     "stance": stance(account["basket"], account.get("overlay"), account.get("design_fraction"),
                                      drift["stock_pct"] / 100 if drift else None),
                     "drift": drift, "holdings": holdings, "holdings_as_of": checks.get("as_of"), "stop_pct": checks.get("stop_pct"),
                     "reentry": checks.get("reentry") or [], "issues": checks.get("issues") or []})

    order = {"overdue": 0, "soon": 1, "open": 2}
    todos.sort(key=lambda t: (order[t["state"]], t["days_left"] if t["days_left"] is not None else 999, t["id"]))
    defects = [{"id": i["id"], "title": i["title"], "detail": i["detail"], "since": _date(i["since"]).isoformat(),
                "done": _date(i["done"]).isoformat() if i.get("done") else None, **_due(_date(i["due"]), today, soon)}
               for i in items if i["kind"] == "defect"]
    research = [{"id": r["id"], "title": r["title"], "status": r["status"], "label": RESEARCH[r["status"]], "finding": r["finding"],
                 "next": r["next"], "registered": _date(r["registered"]).isoformat(),
                 "decided": _date(r["decided"]).isoformat() if r.get("decided") else None}
                for r in config.get("research") or []]
    return {"status": "ready", "today": today.isoformat(), "todos": todos, "accounts": rows, "exceptions": exceptions,
            "defects": defects, "research": research, "calendar": upcoming(config.get("events") or [], holidays, today)}


# ------------------------------------------------------------------
# 알림 문구
# ------------------------------------------------------------------

def _korean_date(value: str) -> str:
    day = _date(value)
    return f"{day.month}월 {day.day}일"


def daily_lines(desk: Mapping[str, Any], account_key: str, *, general: bool = False) -> list[str]:
    """그날 바로 봐야 할 것만: 이 계좌의 손절 전 점검과 풀리지 않는 비중 차이, 기한이 내일까지인 확인 일정.

    사람이 처리해야 하는 일(인증키 등)은 매일 울리면 무뎌지므로 주간 보고에만 넣는다.
    """
    own = {f"watch:{row['symbol']}" for account in desk.get("accounts") or [] if account["key"] == account_key
           for row in account["holdings"]} | {f"drift:{account_key}"}
    return [todo["title"] for todo in desk.get("todos") or []
            if todo["id"] in own or (general and todo["kind"] == "check" and todo["due"] and todo["days_left"] <= 1)]


def weekly_fields(desk: Mapping[str, Any], *, days: int = 14) -> list[dict]:
    """주간 보고에 넣을 계좌 상태, 할 일, 일정."""
    stances = [f"{account['name']}: {account['stance']['now']}" for account in desk.get("accounts") or []]
    todos = []
    for todo in desk.get("todos") or []:
        if todo["state"] == "overdue":
            todos.append(f"[기한 지남] {todo['title']}")
        elif not todo["due"]:
            todos.append(todo["title"])
        elif todo["days_left"] <= days:
            todos.append(f"{_korean_date(todo['due'])}까지: {todo['title']}")
    calendar = [f"{_korean_date(row['date'])} {row['title']}" for row in desk.get("calendar") or []
                if (_date(row["date"]) - _date(desk["today"])).days <= days]
    return [{"name": name, "value": "\n".join(lines)[:1000], "inline": False}
            for name, lines in (("⚖️ 계좌 상태", stances), ("📌 할 일", todos), ("🗓 일정", calendar)) if lines]


# ------------------------------------------------------------------
# 읽기
# ------------------------------------------------------------------

def read_accounts(mode: str = "paper", *, today: date) -> list[dict]:
    """켜 둔 계좌의 설정·위험 관리 상태·평가 기록을 DB와 상태 파일에서 읽는다."""
    from config.config_loader import Config
    from core.basket_deploy import effective_stock_fraction
    from core.basket_observability import read_basket_diagnostics
    from core.basket_rebalancer import BasketRebalancer, rebalance_live_strategy_id
    from core.risk_overlays import load_overlay_state, parse_overlay_config
    from database.repositories import get_portfolio_valuations, get_trade_history

    config = Config.get()
    baskets = BasketRebalancer._load_baskets_config()
    rows = []
    for name in BasketRebalancer.get_enabled_baskets():
        basket = baskets.get(name) or {}
        key = rebalance_live_strategy_id(name)
        contribution = read_basket_diagnostics(basket, key, config.risk_params, mode, today)["contribution_status"]
        rows.append({
            "key": key, "name": basket.get("name") or name, "basket": basket,
            "overlay": load_overlay_state(name, mode=mode) if parse_overlay_config(basket).any_enabled else None,
            "design_fraction": effective_stock_fraction(basket, config.risk_params),
            "valuations": get_portfolio_valuations(key, mode)[-120:],
            "missing_deposits": [m for m in contribution.get("months") or [] if m["due"] and m["shortfall"]],
            "trades": [{field: getattr(t, field) for field in ("id", "executed_at", "symbol", "action", "quantity", "price", "reason")}
                       for t in get_trade_history(mode=mode, account_key=key)],
        })
    return rows


def read_desk(mode: str = "paper", *, today: date | None = None) -> dict:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from core.krx_session import read_krx_holidays
    from core.market_board import read_market_board

    today = today or datetime.now(ZoneInfo("Asia/Seoul")).date()
    return build_desk(load_desk_config(), today=today, holidays=read_krx_holidays(),
                      accounts=read_accounts(mode, today=today), board=read_market_board())
