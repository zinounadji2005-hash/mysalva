"""The dashboard's Test Telegram button: one POST, one real message to the
connected bot, and never a token in the response.

The endpoint sits behind DashboardGuard like every other /api route (the
no-token case is asserted here too), sends exactly one message, and reports
the Telegram API's own answer. Zero-noise stays untouched: this is an
explicit manual test, never a deal alert.
"""

from tests.test_dashboard_signals import client  # noqa: F401  (fixture)


def test_telegram_test_requires_the_dashboard_token(client):
    r = client.post("/api/telegram/test", headers={"Authorization": ""})
    assert r.status_code == 401


def test_telegram_test_says_so_when_no_bot_is_configured(client, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")
    data = client.post("/api/telegram/test").json()
    assert data["success"] is False
    assert "TELEGRAM_BOT_TOKEN" in data["message"]


def test_telegram_test_sends_one_message_and_never_echoes_the_token(client, monkeypatch):
    from sellbird.integrations import telegram

    sent = []

    class FakeNotifier:
        @classmethod
        def from_env(cls, env=None):
            return cls()

        def is_configured(self):
            return True

        async def send_message(self, text, *, parse_mode="HTML"):
            sent.append((text, parse_mode))
            return telegram.TelegramResult(ok=True, message_id="42")

    monkeypatch.setattr(telegram, "TelegramNotifier", FakeNotifier)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "SECRET-MUST-NOT-ECHO")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1001")

    data = client.post("/api/telegram/test").json()
    assert data == {"success": True,
                    "message": "Test message sent to your Telegram bot.",
                    "message_id": "42"}
    assert "SECRET-MUST-NOT-ECHO" not in str(data)
    assert len(sent) == 1, "exactly one message per press"
    text, parse_mode = sent[0]
    assert parse_mode == "HTML"
    assert "0XLOG SALVA test message" in text


def test_telegram_test_surfaces_a_telegram_api_failure(client, monkeypatch):
    from sellbird.integrations import telegram

    class FailingNotifier:
        @classmethod
        def from_env(cls, env=None):
            return cls()

        def is_configured(self):
            return True

        async def send_message(self, text, *, parse_mode="HTML"):
            return telegram.TelegramResult(ok=False, error="HTTP 429")

    monkeypatch.setattr(telegram, "TelegramNotifier", FailingNotifier)
    data = client.post("/api/telegram/test").json()
    assert data["success"] is False
    assert data["message"] == "HTTP 429"
