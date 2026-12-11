"""Перевіряє графік відключень для підчерги 6.2 (Тернопільобленерго)
і пише в Telegram тільки тоді, коли з'явилася нова інформація.

Джерело: bezsvitla.com.ua (бере дані з сайту Тернопільобленерго).
Запускається з GitHub Actions кожні 15 хвилин.
"""

import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

QUEUE = "6.2"
QUEUE_SLUG = "cherha-6-2"
CITY = "Заліщики"
KYIV = ZoneInfo("Europe/Kyiv")
URL = "https://bezsvitla.com.ua/ternopilska-oblast/grafik-na-{date}"
STATE_FILE = Path(__file__).with_name("state.json")

NOT_PUBLISHED = "not_published"
DAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]

INTERVAL_RE = re.compile(
    r"(\d{1,2}:\d{2})\s*[–—-]\s*(\d{1,2}:\d{2})\s*(Є світло|Без світла)"
)


def fetch_schedule(date_str):
    """Повертає список відключень [["06:30", "08:00"], ...],
    NOT_PUBLISHED, або None, якщо сторінку не вдалося прочитати."""
    try:
        resp = requests.get(
            URL.format(date=date_str),
            headers={"User-Agent": "svitlo-6-2-checker (personal use)"},
            timeout=30,
        )
    except requests.RequestException as exc:
        print(f"{date_str}: помилка запиту: {exc}")
        return None
    if resp.status_code != 200:
        print(f"{date_str}: HTTP {resp.status_code}")
        return None

    soup = BeautifulSoup(resp.text, "html.parser")

    # Картка потрібної підчерги: <article> з посиланням на /cherha-6-2
    article = None
    for link in soup.find_all("a", href=re.compile(rf"/{QUEUE_SLUG}(?:$|[/?#])")):
        article = link.find_parent("article")
        if article is not None:
            break
    if article is None:
        if "ще не опублікований" in soup.get_text(" "):
            print(f"{date_str}: графік ще не опублікований")
            return NOT_PUBLISHED
        print(f"{date_str}: картку черги {QUEUE} не знайдено")
        return None

    # Іконки «Є світло» / «Без світла» перетворюємо на текст
    for tag in article.find_all(True):
        label = tag.get("alt") or tag.get("aria-label") or tag.get("title")
        if label in ("Є світло", "Без світла"):
            tag.replace_with(f" {label} ")

    text = " ".join(article.get_text(" ").split())
    intervals = INTERVAL_RE.findall(text)
    if not intervals:
        print(f"{date_str}: не знайдено інтервалів у картці")
        return None

    result = [[start, end] for start, end, status in intervals if status == "Без світла"]
    print(f"{date_str}: черга {QUEUE}: {describe(result)}")
    return result


def describe(value):
    if value == NOT_PUBLISHED or value is None:
        return "графік ще не опублікований"
    if not value:
        return "відключень немає"
    return ", ".join(f"{s}–{e}" for s, e in value)


def label(day):
    return f"{DAYS[day.weekday()]} {day.strftime('%d.%m')}"


def day_block(title, day, value):
    lines = [f"📅 {title}, {label(day)}"]
    if value is None:
        lines.append("⏳ Немає даних")
    elif value == NOT_PUBLISHED:
        lines.append("⏳ Графік ще не опублікований")
    elif not value:
        lines.append("✅ Відключень немає")
    else:
        lines += [f"🔴 {s} – {e}" for s, e in value]
    return "\n".join(lines)


def send_telegram(text):
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    chat_id = os.environ["TELEGRAM_CHAT_ID"].strip()
    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        timeout=30,
    )
    resp.raise_for_status()


def main():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}

    today = datetime.now(KYIV).date()
    days = [today, today + timedelta(days=1)]

    current = {}
    changes = []
    for day in days:
        key = day.isoformat()
        value = fetch_schedule(key)
        current[key] = value
        if value is None or value == NOT_PUBLISHED:
            continue  # немає даних — нічого не повідомляємо
        old = state.get(key)
        when = "сьогодні" if day == today else "завтра"
        if old is None:
            changes.append(f"З'явився графік на {when}")
        elif old != value:
            changes.append(f"Змінився графік на {when} (було: {describe(old)})")

    if changes:
        parts = [
            f"⚡ {CITY}, черга {QUEUE}",
            day_block("Сьогодні", days[0], current[days[0].isoformat()]),
            day_block("Завтра", days[1], current[days[1].isoformat()]),
            "\n".join(f"ℹ️ {c}" for c in changes),
        ]
        send_telegram("\n\n".join(parts))
        print("Надіслано:", "; ".join(changes))
    else:
        print("Змін немає")

    # Оновлюємо стан тільки для дат з опублікованим графіком
    for key, value in current.items():
        if value is not None and value != NOT_PUBLISHED:
            state[key] = value
    cutoff = (today - timedelta(days=1)).isoformat()
    state = {k: v for k, v in sorted(state.items()) if k >= cutoff}
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # не валимо workflow через тимчасову помилку
        print("Помилка:", exc)
        sys.exit(0)
