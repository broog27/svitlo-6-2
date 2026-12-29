"""Тести бота на підставних даних.

Портал, Telegram і годинник підмінені: у мережу тести не ходять, секретів не потребують.
Усі значення (токен, адреса, id чатів) вигадані.

Запуск: python -m pytest tests
"""

import json
import socket
from datetime import datetime
from unittest.mock import MagicMock

import pytest
import requests

import check

OWNER, FRIEND = "1001", "1002"
MON, TUE = "2026-12-14", "2026-12-15"
MORNING = ["08:00", "11:00", "08:00", "11:00"]
EVENING = ["18:00", "21:00", "17:30", "21:30"]


def entry(*outages):
    return {"queue": "6.2", "outages": [list(o) for o in outages]}


class FakeClock(datetime):
    """Понеділок, 14.12.2026, 07:00 за Києвом."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 14, 7, 0, tzinfo=tz)


class FakeTelegram:
    """Відповідає замість api.telegram.org і запам'ятовує всі запити."""

    def __init__(self):
        self.calls = []
        self.updates = []
        self.fail = {}  # (метод, chat_id або None) -> код HTTP або виняток
        self.message_id = 100
        self.chats = {}  # chat_id -> профіль, який повертає getChat

    def post(self, url, json=None, timeout=None):
        assert url.startswith("https://api.telegram.org/bot")
        method = url.rsplit("/", 1)[1]
        self.calls.append((method, json))
        failure = self.fail.get((method, json.get("chat_id")))
        if isinstance(failure, Exception):
            raise failure
        resp = MagicMock(ok=failure is None, status_code=failure or 200)
        if method == "getUpdates":
            result = [u for u in self.updates if u["update_id"] >= json.get("offset", 0)]
        elif method == "sendMessage":
            self.message_id += 1
            result = {"message_id": self.message_id}
        elif method == "getChat":
            result = self.chats.get(json["chat_id"], {})
        else:
            result = True
        resp.json.return_value = {"ok": resp.ok, "result": result}
        return resp

    def sent(self, chat_id=None):
        return [p["text"] for m, p in self.calls
                if m == "sendMessage" and chat_id in (None, p["chat_id"])]

    def deleted(self):
        return [(p["chat_id"], p["message_id"]) for m, p in self.calls if m == "deleteMessage"]


@pytest.fixture(autouse=True)
def telegram(monkeypatch, tmp_path):
    def no_network(*args, **kwargs):
        raise AssertionError("тест спробував вийти в мережу")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(check, "sync_playwright", no_network)
    monkeypatch.setattr(check, "datetime", FakeClock)
    monkeypatch.setattr(check, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(check, "SUBS_FILE", tmp_path / "subscribers.enc")
    monkeypatch.setattr(check, "HEALTH_FILE", tmp_path / "health.json")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", OWNER)
    monkeypatch.setenv("ADDRESS_STREET", "Тестова")
    monkeypatch.setenv("ADDRESS_HOUSE", "1")

    fake = FakeTelegram()
    monkeypatch.setattr(requests, "post", fake.post)
    check.save_subs({"ids": [OWNER, FRIEND], "offset": 0, "last": {OWNER: 11, FRIEND: 12}})
    return fake


@pytest.fixture
def portal(monkeypatch):
    """portal(дані) — що поверне портал; portal(виняток) — портал не працює."""
    def set_result(result):
        def fetch():
            if isinstance(result, Exception):
                raise result
            return json.loads(json.dumps(result))
        monkeypatch.setattr(check, "fetch", fetch)
    return set_result


def save_state(state):
    check.STATE_FILE.write_text(json.dumps(state))


def load_state():
    return json.loads(check.STATE_FILE.read_text())


def load_health():
    return json.loads(check.HEALTH_FILE.read_text()) if check.HEALTH_FILE.exists() else {}


# --- Новий графік ---

def test_new_schedule_goes_to_everyone_and_replaces_old_message(telegram, portal):
    portal({MON: entry(MORNING, EVENING)})
    check.run_with_health()

    text = ("⚡ Заліщики, черга 6.2\n\n"
            "📅 Понеділок, 14.12\n"
            "🔴 з 08:00 до 11:00\n"
            "🔴 з 17:30–18:00 до 21:00–21:30\n\n"
            "ℹ️ З'явився графік на понеділок 14.12")
    assert telegram.sent(OWNER) == [text]
    assert telegram.sent(FRIEND) == [text]
    assert telegram.deleted() == [(OWNER, 11), (FRIEND, 12)]
    assert load_state() == {MON: entry(MORNING, EVENING)}
    assert check.load_subs()["last"] == {OWNER: 101, FRIEND: 102}


def test_schedule_for_tomorrow_is_announced(telegram, portal):
    save_state({MON: entry(MORNING)})
    portal({MON: entry(MORNING), TUE: entry()})
    check.run_with_health()

    [text] = telegram.sent(OWNER)
    assert "📅 Вівторок, 15.12\n✅ Відключень немає" in text
    assert "ℹ️ З'явився графік на вівторок 15.12" in text


def test_same_schedule_is_not_sent_again(telegram, portal):
    portal({MON: entry(MORNING)})
    check.run_with_health()
    check.run_with_health()

    assert len(telegram.sent(OWNER)) == 1


def test_past_outages_are_hidden(telegram, portal):
    portal({MON: entry(["02:00", "05:00", "02:00", "05:00"], MORNING)})
    check.run_with_health()

    [text] = telegram.sent(OWNER)
    assert "02:00" not in text
    assert "🔴 з 08:00 до 11:00" in text


# --- Змінений графік і скасування ---

def test_changed_schedule_shows_what_it_was(telegram, portal):
    save_state({MON: entry(MORNING)})
    portal({MON: entry(EVENING)})
    check.run_with_health()

    [text] = telegram.sent(OWNER)
    assert "🔴 з 17:30–18:00 до 21:00–21:30" in text
    assert "ℹ️ Змінився графік на понеділок 14.12 (було: 08:00–11:00)" in text
    assert load_state() == {MON: entry(EVENING)}


def test_one_outage_cancelled(telegram, portal):
    save_state({MON: entry(MORNING, EVENING)})
    portal({MON: entry(MORNING)})
    check.run_with_health()

    [text] = telegram.sent(OWNER)
    assert "🔴 з 08:00 до 11:00" in text
    assert "ℹ️ Скасовано відключення на понеділок 14.12: 18:00–21:00" in text


def test_all_outages_cancelled(telegram, portal):
    save_state({MON: entry(MORNING)})
    portal({MON: entry()})
    check.run_with_health()

    [text] = telegram.sent(OWNER)
    assert "✅ Більше відключень сьогодні немає" in text
    assert "ℹ️ Скасовано відключення на понеділок 14.12: 08:00–11:00" in text


# --- Графіків немає ---

def test_no_schedules_and_nothing_known_is_silent(telegram, portal):
    portal({"__no_schedule__": True})
    check.run_with_health()

    assert telegram.sent() == []
    assert load_state() == {}
    assert load_health() == {}


def test_no_schedules_cancels_todays_outages(telegram, portal):
    save_state({MON: entry(MORNING)})
    portal({"__no_schedule__": True})
    check.run_with_health()

    [text] = telegram.sent(OWNER)
    assert "Скасовано відключення на понеділок 14.12: 08:00–11:00" in text
    assert load_state() == {MON: entry()}


def test_no_schedules_cancels_tomorrows_outages(telegram, portal):
    save_state({MON: entry(), TUE: entry(MORNING)})
    portal({"__no_schedule__": True})
    check.run_with_health()

    assert any("вівторок 15.12" in text for text in telegram.sent(OWNER))


# --- Збій порталу ---

def test_portal_failure_keeps_state_and_does_not_bother_anyone(telegram, portal):
    save_state({MON: entry(MORNING)})
    portal(TimeoutError("портал не відповідає"))
    check.run_with_health()

    assert telegram.sent() == []
    assert load_state() == {MON: entry(MORNING)}
    assert load_health()["fails"] == 1


def test_owner_is_warned_once_and_told_about_recovery(telegram, portal):
    portal(TimeoutError("портал не відповідає"))
    for _ in range(check.ALERT_AFTER - 1):
        check.run_with_health()
    assert telegram.sent() == []

    check.run_with_health()
    check.run_with_health()
    [warning] = telegram.sent()
    assert warning.startswith("⚠️ Бот графіків не може отримати графік")
    assert telegram.sent(OWNER) == [warning]

    portal({})
    check.run_with_health()
    assert telegram.sent(FRIEND) == []
    assert "знову працює" in telegram.sent(OWNER)[-1]
    assert load_health() == {}


# --- Збій Telegram ---

def test_blocked_subscriber_does_not_stop_the_rest(telegram, portal):
    telegram.fail[("sendMessage", OWNER)] = 403
    portal({MON: entry(MORNING)})
    check.run_with_health()

    assert len(telegram.sent(FRIEND)) == 1
    assert telegram.deleted() == [(FRIEND, 12)]  # старе повідомлення власника лишається
    assert load_health() == {}


def test_failed_command_polling_does_not_stop_schedule(telegram, portal):
    telegram.fail[("getUpdates", None)] = 502
    portal({MON: entry(MORNING)})
    check.run_with_health()

    assert len(telegram.sent(OWNER)) == 1


def test_schedule_is_sent_after_connection_is_restored(telegram, portal):
    telegram.fail[("sendMessage", OWNER)] = requests.ConnectionError("немає зв'язку")
    portal({MON: entry(MORNING)})
    check.run_with_health()
    before = len(telegram.sent(OWNER))  # невдалі спроби

    telegram.fail.clear()
    check.run_with_health()
    assert len(telegram.sent(OWNER)) == before + 1
    assert telegram.sent(FRIEND)
    assert load_health() == {}


def test_schedule_is_resent_after_telegram_server_error(telegram, portal):
    telegram.fail[("sendMessage", FRIEND)] = 500
    portal({MON: entry(MORNING)})
    check.run_with_health()

    telegram.fail.clear()
    telegram.calls.clear()
    check.run_with_health()
    assert len(telegram.sent(FRIEND)) == 1


def test_interrupted_delivery_does_not_duplicate_messages(telegram, portal):
    telegram.fail[("sendMessage", FRIEND)] = requests.ConnectionError("немає зв'язку")
    portal({MON: entry(MORNING)})
    check.run_with_health()

    telegram.fail.clear()
    check.run_with_health()
    assert len(telegram.sent(OWNER)) == 1


# --- Команди ---

def update(number, chat_id, text):
    return {"update_id": number, "message": {"chat": {"id": int(chat_id), "type": "private"}, "text": text}}


def test_subscribe_and_unsubscribe(telegram, portal):
    portal({MON: entry(MORNING)})
    telegram.updates = [update(1, "1003", "/start"), update(2, FRIEND, "/stop"), update(3, OWNER, "/stop")]
    check.run_with_health()

    [welcome] = telegram.sent("1003")
    assert "🔴 з 08:00 до 11:00" in welcome
    assert "Ви підписалися" in welcome
    [goodbye] = telegram.sent(FRIEND)
    assert "Ви відписалися" in goodbye
    subs = check.load_subs()
    assert subs["ids"] == [OWNER, "1003"]  # власника не відписує
    assert subs["offset"] == 3


def command(update_id, chat_id, text):
    return {"update_id": update_id, "message": {"chat": {"id": int(chat_id), "type": "private"}, "text": text}}


def test_owner_sees_subscriber_details(telegram, portal, capsys):
    telegram.chats = {OWNER: {"first_name": "Власник"},
                      FRIEND: {"first_name": "Давній"},
                      "1003": {"first_name": "Нова", "username": "nova", "bio": "Живу\nтут"}}
    telegram.fail[("sendChatAction", FRIEND)] = 403
    telegram.updates = [command(1, "1003", "/start")]
    portal({MON: entry(MORNING)})
    check.run_with_health()
    telegram.calls.clear()
    telegram.updates = [command(2, OWNER, "/subscribers")]
    check.run_with_health()

    assert telegram.sent() == [
        "👥 Підписників: 3\n\n"
        "1. Власник — власник\n\n"
        "2. Давній\n📅 підписка: дата невідома\n📨 останній графік: 14.12.2026 07:00\n"
        "🚫 заблокував(-ла) бота або видалив(-ла) акаунт\n\n"
        "3. Нова (@nova)\n📝 Живу тут\n📅 підписка: 14.12.2026 07:00\n"
        "📨 останній графік: 14.12.2026 07:00\n✅ повідомлення доходять"]
    assert "nova" not in capsys.readouterr().out


def test_subscriber_list_is_only_for_owner(telegram, portal):
    telegram.updates = [command(1, FRIEND, "/subscribers")]
    portal({})
    check.run_with_health()

    assert telegram.sent() == []


def test_long_subscriber_list_is_split(telegram):
    ids = [OWNER] + [str(n) for n in range(2000, 2060)]
    telegram.chats = {i: {"first_name": f"Ім'я {i}", "bio": "б" * 70} for i in ids}
    check.send_subscribers({"ids": ids, "info": {}}, OWNER)

    texts = telegram.sent(OWNER)
    assert len(texts) > 1
    assert all(len(t) <= 4096 for t in texts)
    assert all("\n".join(texts).count(f"Ім'я {i}") == 1 for i in ids)


# --- Читання порталу (підставний браузер) ---

@pytest.fixture
def page(monkeypatch):
    playwright = MagicMock()
    monkeypatch.setattr(check, "sync_playwright", playwright)
    browser = playwright.return_value.__enter__.return_value.chromium.launch.return_value
    return browser.new_page.return_value


def grid(date, labels):
    cells = []
    for hour, name in enumerate(labels):
        cells.append({"label": "", "alt": "", "text": f"{hour:02d} {hour + 1:02d} : : 00 00"})
        cells.append({"label": name, "alt": "", "text": ""})
    return {"date": date, "queue": "6.2", "asof": "14.12.2026 06:55", "cells": cells}


def test_portal_table_is_parsed(page):
    labels = ["light-on"] * 24
    labels[8] = labels[9] = "light-off"
    labels[17] = "17:00 - 0/10"
    labels[18] = "light-off"
    labels[19] = "19:00 - 1/10"
    labels[23] = "light-off"
    page.evaluate.return_value = [grid("14.12.2026", labels), grid("15.12.2026", ["light-on"] * 24)]

    assert check.fetch() == {
        MON: entry(["08:00", "10:00", "08:00", "10:00"],
                   ["18:00", "19:30", "17:30", "20:00"],
                   ["23:00", "24:00", "23:00", "24:00"]),
        TUE: entry(),
    }


def test_unreadable_table_is_an_error(page):
    page.evaluate.return_value = [grid("14.12.2026", ["light-on"] * 23)]
    with pytest.raises(RuntimeError):
        check.fetch()


def test_portal_says_schedules_do_not_apply(page):
    page.wait_for_selector.side_effect = TimeoutError
    page.inner_text.return_value = "За цією адресою не застосовуються графіки"
    assert check.fetch() == {"__no_schedule__": True}


def test_portal_page_without_table_is_an_error(page):
    page.wait_for_selector.side_effect = TimeoutError
    page.inner_text.return_value = "Сервіс тимчасово недоступний"
    with pytest.raises(TimeoutError):
        check.fetch()
