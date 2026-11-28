"""Telegram message to the admin when a member logs in."""
import threading

import app as app_module


class _InlineThread:
    def __init__(self, target, daemon=None):
        self.target = target

    def start(self):
        self.target()


def test_login_alert_sends_name_to_admin_chat(monkeypatch):
    sent = []
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123:SECRET')
    monkeypatch.setenv('TELEGRAM_ADMIN_CHAT_ID', '42')
    monkeypatch.setattr(threading, 'Thread', _InlineThread)
    monkeypatch.setattr(app_module.requests, 'post', lambda url, json, timeout: sent.append(json))
    app_module.notify_admin_of_login('sam')
    assert sent and sent[0]['chat_id'] == '42'
    assert 'sam logged in' in sent[0]['text']


def test_login_alert_does_nothing_without_chat_id(monkeypatch):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123:SECRET')
    monkeypatch.delenv('TELEGRAM_ADMIN_CHAT_ID', raising=False)
    monkeypatch.setattr(app_module.requests, 'post', lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    app_module.notify_admin_of_login('sam')
