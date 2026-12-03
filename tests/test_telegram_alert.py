"""V2.18 incident fix: scripts/telegram_alert.py — the workflow failure
alert. Must work with the standard library only (no `requests`), because
it has to fire even when `pip install -r requirements.txt` fails.

Run: pytest tests/test_telegram_alert.py
"""
import io
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import telegram_alert


class FakeResponse:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _capture(monkeypatch, body):
    """Stub urlopen: record the request, answer with `body`."""
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["data"] = json.loads(req.data.decode("utf-8"))
        seen["timeout"] = timeout
        return FakeResponse(body)

    monkeypatch.setattr(telegram_alert.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_signal_generic_message(monkeypatch):
    seen = _capture(monkeypatch, {"ok": True, "result": {"message_id": 1}})
    body = telegram_alert.send_alert("tok", "111",
                                     telegram_alert.build_message("signal", False))
    assert body["ok"] is True
    assert seen["data"] == {"chat_id": "111",
                            "text": "⚠️ Gold Signal Bot V2.18 failed. GitHub Actions log দেখুন।"}
    assert seen["url"] == "https://api.telegram.org/bottok/sendMessage"


def test_signal_validation_message(monkeypatch):
    seen = _capture(monkeypatch, {"ok": True, "result": {"message_id": 2}})
    telegram_alert.send_alert("tok", "111",
                              telegram_alert.build_message("signal", True))
    assert seen["data"]["text"].startswith(
        "⚠️ Gold Signal Bot state validation failed")


def test_news_messages(monkeypatch):
    seen = _capture(monkeypatch, {"ok": True})
    telegram_alert.send_alert("tok", "111",
                              telegram_alert.build_message("news", False))
    assert seen["data"]["text"] == "⚠️ Gold News workflow failed. GitHub Actions log দেখুন।"
    telegram_alert.send_alert("tok", "111",
                              telegram_alert.build_message("news", True))
    assert seen["data"]["text"].startswith("⚠️ Gold News state validation failed")


def test_telegram_rejection_raises(monkeypatch):
    _capture(monkeypatch, {"ok": False, "error_code": 400,
                           "description": "Bad Request: chat not found"})
    with pytest.raises(RuntimeError, match="Telegram API rejected"):
        telegram_alert.send_alert("tok", "111", "test")


def test_main_no_token_skips_quietly(monkeypatch, capsys):
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert telegram_alert.main() == 0
    assert "not set" in capsys.readouterr().err


def test_main_sends_and_exits_zero(monkeypatch):
    _capture(monkeypatch, {"ok": True, "result": {"message_id": 3}})
    monkeypatch.setenv("TELEGRAM_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111")
    monkeypatch.setenv("ALERT_WORKFLOW", "news")
    monkeypatch.setenv("VALIDATION_FAILED", "false")
    assert telegram_alert.main() == 0


def test_main_send_failure_exits_one(monkeypatch):
    _capture(monkeypatch, {"ok": False, "description": "Forbidden"})
    monkeypatch.setenv("TELEGRAM_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111")
    monkeypatch.setenv("ALERT_WORKFLOW", "signal")
    assert telegram_alert.main() == 1


def test_old_broken_script_would_fail_to_compile():
    """Regression guard for the 2026-12-03 incident: the old inline alert
    (assignment inside requests.post() + missing comma) is a SyntaxError.
    The new script must always compile."""
    src = (Path(__file__).resolve().parent.parent / "scripts" /
           "telegram_alert.py").read_text(encoding="utf-8")
    compile(src, "telegram_alert.py", "exec")
    old = ('response = requests.post(\n'
           '    f"https://api.telegram.org/bot{token}/sendMessage",\n'
           '    text = ("x" if True else "y")\n'
           '    data={"chat_id": chat, "text": text},\n'
           '    timeout=20,\n)\n')
    with pytest.raises(SyntaxError):
        compile(old, "old-alert", "exec")
