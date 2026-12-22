from core.notifier import Notifier


class _MockConfig:
    discord = {
        "enabled": True,
        "webhook_url": "https://example.invalid/webhook",
        "username": "테스트",
        "avatar_url": "",
    }
    _settings = {
        "email": {
            "enabled": True,
            "smtp_server": "smtp.example.com",
            "smtp_port": 587,
            "smtp_user": "sender@example.com",
            "alert_to": "ops@example.com",
        }
    }


class _FailingDiscord:
    # 실제 DiscordBot 인터페이스 반영: 활성+웹훅 설정 상태(전달 가능)에서의 '발송 실패'.
    # (비활성 콘솔 폴백과 구분 — 비활성은 실패 카운트가 오르지 않는다)
    enabled = True
    webhook_url = "https://example.invalid/webhook"

    def __init__(self):
        self.embeds = []

    def send_embed(self, title, description, color=0x4F9EF8, fields=None):
        self.embeds.append({
            "title": title,
            "description": description,
            "color": color,
            "fields": fields or [],
        })
        return False

    def send_message(self, text):
        raise AssertionError("send_message should not be used by embed helpers")

    def send_trade_alert(self, trade_info):
        raise AssertionError("send_trade_alert must go through Notifier fallback")

    def send_daily_report(self, report):
        raise AssertionError("send_daily_report must go through Notifier fallback")

    def send_signal_alert(self, symbol, signal_info):
        raise AssertionError("send_signal_alert must go through Notifier fallback")


def _notifier_with_failing_discord(monkeypatch):
    notifier = Notifier(_MockConfig())
    notifier.discord = _FailingDiscord()
    emails = []
    monkeypatch.setattr(
        notifier,
        "_send_email",
        lambda title, alert_level, body_text="", table_rows=None: emails.append({
            "title": title,
            "alert_level": alert_level,
            "body_text": body_text,
            "table_rows": table_rows or [],
        }) or True,
    )
    Notifier._discord_fail_count = 0
    Notifier._email_fail_count = 0
    Notifier._dual_critical_logged = False
    return notifier, emails


def test_trade_alert_uses_fallback_when_discord_embed_fails(monkeypatch):
    notifier, emails = _notifier_with_failing_discord(monkeypatch)

    notifier.send_trade_alert({
        "action": "BUY",
        "symbol": "005930",
        "price": 70000,
        "quantity": 3,
    })

    assert len(notifier.discord.embeds) == 1
    assert emails[0]["alert_level"] == "WARNING"
    assert Notifier._discord_fail_count == 1
    assert Notifier._email_fail_count == 0


def test_stop_loss_trade_alert_sends_critical_email(monkeypatch):
    notifier, emails = _notifier_with_failing_discord(monkeypatch)

    notifier.send_trade_alert({
        "action": "SELL",
        "symbol": "005930",
        "price": 65000,
        "quantity": 2,
        "pnl": -800000,
        "pnl_rate": -5.2,
    })

    assert notifier.discord.embeds[0]["title"] == "🔴 매도 체결"
    assert emails[0]["alert_level"] == "CRITICAL"
    assert Notifier._discord_fail_count == 1


def test_daily_report_uses_fallback_when_discord_embed_fails(monkeypatch):
    notifier, emails = _notifier_with_failing_discord(monkeypatch)

    notifier.send_daily_report({
        "total_value": 10_000_000,
        "cash": 2_000_000,
        "daily_return": -0.5,
        "cumulative_return": 1.2,
        "mdd": -3.0,
        "position_count": 2,
        "total_trades": 1,
    })

    assert notifier.discord.embeds[0]["title"] == "📊 일일 리포트"
    assert emails[0]["alert_level"] == "WARNING"
    assert Notifier._discord_fail_count == 1


def test_daily_report_v2_extra_fields_rendered(monkeypatch):
    """코스피 대비·주식 비중·검증 진행·비용·못 산 종목이 넘어오면 카드에 칸으로 나온다."""
    notifier, _ = _notifier_with_failing_discord(monkeypatch)
    notifier.send_daily_report({
        "total_value": 9_452_986, "cash": 3_887_986,
        "daily_return": -0.47, "cumulative_return": -5.47,
        "mdd": -10.69, "position_count": 9, "total_trades": 0,
        "benchmark_gap": "계좌 -5.47%, 코스피 +0.71% (차이 -6.18%p)",
        "deployment": "59% (목표 80%, 차이 -21.0%p)",
        "progress": "17/60거래일 (28%) · 기록률 94% · 2일까지 더 빠져도 통과",
        "cost": "누적 0.096% · 연환산 1.43% (참고)",
        "slot_warning": "1주 가격이 배정 금액보다 비싸서 못 산 종목 1개: 000660 (1주 2,424,000원, 배정 금액 756,239원)",
    })
    names = [f["name"] for f in notifier.discord.embeds[0]["fields"]]
    assert "📊 코스피 대비" in names
    assert "🎯 주식 비중" in names
    assert "📅 모의투자 검증" in names
    assert "💸 거래 비용" in names
    assert "⚠️ 못 산 종목" in names


def test_daily_report_omits_absent_v2_fields(monkeypatch):
    """v2 키가 없으면 기존 카드 그대로 — 부가 필드 미표시(하위 호환)."""
    notifier, _ = _notifier_with_failing_discord(monkeypatch)
    notifier.send_daily_report({
        "total_value": 10_000_000, "cash": 2_000_000,
        "daily_return": 0.1, "cumulative_return": 1.2, "mdd": -3.0,
        "position_count": 2, "total_trades": 1,
    })
    names = [f["name"] for f in notifier.discord.embeds[0]["fields"]]
    assert "📊 코스피 대비" not in names
    assert "⚠️ 못 산 종목" not in names


def test_daily_report_shows_dash_when_daily_return_unknown(monkeypatch):
    """계산하지 못한 일간 수익률(None)은 가짜 0.00%가 아니라 '—'로 나온다."""
    notifier, _ = _notifier_with_failing_discord(monkeypatch)
    notifier.send_daily_report({
        "total_value": 10_000_000, "cash": 2_000_000,
        "daily_return": None, "cumulative_return": 1.2, "mdd": -3.0,
        "position_count": 2, "total_trades": 0,
    })
    field = next(f for f in notifier.discord.embeds[0]["fields"] if f["name"] == "📈 하루 수익률")
    assert field["value"] == "—"


def test_signal_alert_uses_fallback_and_hold_is_silent(monkeypatch):
    notifier, emails = _notifier_with_failing_discord(monkeypatch)

    notifier.send_signal_alert("005930", {"signal": "HOLD", "score": 0, "close": 70000})
    assert notifier.discord.embeds == []
    assert emails == []

    notifier.send_signal_alert("005930", {"signal": "SELL", "score": -3, "close": 69000})

    assert notifier.discord.embeds[0]["title"] == "🔴 SELL 신호 감지"
    assert emails[0]["alert_level"] == "WARNING"
    assert Notifier._discord_fail_count == 1
