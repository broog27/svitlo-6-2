"""Перевіряє графік відключень за адресою на офіційному порталі
Тернопільобленерго (poweron.toe.com.ua) і пише в Telegram тільки тоді,
коли з'явилася нова інформація.

Запускається з GitHub Actions кожні 15 хвилин.
Адреса береться із секретів ADDRESS_STREET та ADDRESS_HOUSE.
"""

import base64
import hashlib
import json
import os
import re
import sys
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import sync_playwright

PORTAL = "https://poweron.toe.com.ua/"
CITY_QUERY = "Заліщики"
CITY_OPTION = "Заліщицька ОТГ"
CITY_NAME = "Заліщики"
KYIV = ZoneInfo("Europe/Kyiv")
STATE_FILE = Path(__file__).with_name("state.json")
DAYS = ["Понеділок", "Вівторок", "Середа", "Четвер", "П'ятниця", "Субота", "Неділя"]
DAYS_ON = ["понеділок", "вівторок", "середу", "четвер", "п'ятницю", "суботу", "неділю"]

ON, OFF, MAYBE = "on", "off", "maybe"
HALF_CODE = {"0": ON, "1": OFF, "10": MAYBE}

# Збирає з кожного графіка: дату, чергу і стан кожної години
EXTRACT_JS = r"""
() => {
  const out = [];
  for (const grid of document.querySelectorAll('[role="grid"]')) {
    let box = grid.parentElement, date = null, queue = null, asof = null;
    while (box && !date) {
      const m = box.innerText.match(/(\d{2}\.\d{2}\.\d{4})/);
      const q = box.innerText.match(/Черга\s*([\d.]+)/);
      const a = box.innerText.match(/станом на:?\s*([\d.]+\s+[\d:]+)/);
      if (m) { date = m[1]; queue = q ? q[1] : null; asof = a ? a[1] : null; }
      box = box.parentElement;
    }
    const cells = [];
    for (const c of grid.querySelectorAll('[role="gridcell"]')) {
      const img = c.querySelector('img');
      cells.push({
        label: c.getAttribute('aria-label') || c.getAttribute('title') || '',
        alt: img ? (img.getAttribute('alt') || '') : '',
        text: (c.innerText || '').replace(/\s+/g, ' ').trim(),
      });
    }
    out.push({date, queue, asof, cells});
  }
  return out;
}
"""


def cell_status(cell):
    """Повертає стан двох півгодин: (перша, друга) або None для клітинки часу."""
    for value in (cell["label"], cell["alt"], cell["text"]):
        if value == "light-on":
            return (ON, ON)
        if value == "light-off":
            return (OFF, OFF)
        m = re.search(r"(\d{1,2}):00\s*-\s*(\d+)/(\d+)", value or "")
        if m and m.group(2) in HALF_CODE and m.group(3) in HALF_CODE:
            return (HALF_CODE[m.group(2)], HALF_CODE[m.group(3)])
    return None


def parse_grid(cells):
    """48 півгодинних слотів зі станами або None, якщо не вдалося розібрати."""
    halves = []
    for cell in cells:
        if re.match(r"^\d{2} \d{2}\b", cell["text"]):
            continue  # клітинка з часом, а не зі станом
        st = cell_status(cell)
        if st:
            halves.extend(st)
    if len(halves) != 48:
        print(f"Не вдалося розібрати графік: {len(halves)} півгодин замість 48")
        print("Приклад клітинок:", cells[:4])
        return None
    return halves


def hhmm(slot):
    return "24:00" if slot >= 48 else f"{slot // 2:02d}:{'30' if slot % 2 else '00'}"


def outages(halves):
    """Список відключень: [початок, кінець, можливо_з, можливо_до]."""
    result = []
    i = 0
    while i < 48:
        if halves[i] != OFF:
            i += 1
            continue
        start = i
        while i < 48 and halves[i] == OFF:
            i += 1
        end = i
        ms = start
        while ms > 0 and halves[ms - 1] == MAYBE:
            ms -= 1
        me = end
        while me < 48 and halves[me] == MAYBE:
            me += 1
        result.append([hhmm(start), hhmm(end), hhmm(ms), hhmm(me)])
    return result


def fetch():
    street = os.environ["ADDRESS_STREET"].strip()
    house = os.environ["ADDRESS_HOUSE"].strip()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(locale="uk-UA")
        api_log = []

        def on_response(resp):
            if resp.request.resource_type in ("xhr", "fetch"):
                h = resp.headers
                # без параметрів і номерів, щоб у публічний журнал не потрапила адреса
                path = re.sub(r"\d+", "#", resp.url.split("?")[0].replace("https://", ""))
                api_log.append(f"{resp.status} {path} age={h.get('age', '-')} "
                               f"cache={h.get('cf-cache-status') or h.get('x-cache') or '-'}")
        page.on("response", on_response)

        # Сервер обленерго (Cloudflare) часом кілька хвилин віддає збережену копію
        # графіка. Унікальний параметр у запиті графіка змушує взяти свіжі дані.
        def fresh(route):
            url = route.request.url
            sep = "&" if "?" in url else "?"
            route.continue_(url=f"{url}{sep}_={int(datetime.now().timestamp())}")
        page.route(re.compile(r".*/api/a_gpv_g.*"), fresh)
        page.goto(PORTAL, wait_until="networkidle", timeout=60000)

        boxes = page.get_by_role("combobox")
        boxes.nth(0).click()
        boxes.nth(0).type(CITY_QUERY, delay=80)
        page.get_by_role("option").filter(has_text=CITY_OPTION).first.click()

        boxes.nth(1).click()
        boxes.nth(1).type(street, delay=80)
        page.get_by_role("option").filter(has_text=street).first.click()

        boxes.nth(2).click()
        boxes.nth(2).type(re.match(r"\d+", house).group(0), delay=80)
        page.get_by_role("option").filter(
            has_text=re.compile(rf"^\s*{re.escape(house)}\s*$")
        ).first.click()

        page.get_by_role("button", name="Знайти").click()
        try:
            page.wait_for_selector('[role="grid"]', timeout=30000)
        except Exception:
            text = page.inner_text("body")
            browser.close()
            if "не застосовуються графіки" in text:
                print("Графіки за адресою не застосовуються")
                return {"__no_schedule__": True}
            raise
        # Дочекатися, поки сторінка довантажить усі дані (не лише першу таблицю)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        page.wait_for_timeout(3000)
        raw = page.evaluate(EXTRACT_JS)
        if os.environ.get("DEBUG_API"):
            for line in api_log[-12:]:
                print("API:", line)
        browser.close()

    result = {}
    for item in raw:
        if not item["date"]:
            continue
        halves = parse_grid(item["cells"])
        if halves is None:
            continue
        key = datetime.strptime(item["date"], "%d.%m.%Y").date().isoformat()
        result[key] = {"queue": item["queue"], "outages": outages(halves)}
        print(f"{key}: черга {item['queue']} (станом на {item.get('asof')}): {result[key]['outages'] or 'без відключень'}")
    if raw and not result:
        raise RuntimeError("графіки на сторінці є, але жоден не вдалося розібрати")
    return result


def label(day):
    return f"{DAYS[day.weekday()]}, {day.strftime('%d.%m')}"


def label_on(day):
    return f"{DAYS_ON[day.weekday()]} {day.strftime('%d.%m')}"


def describe(entry):
    if not entry or not entry["outages"]:
        return "без відключень"
    return ", ".join(f"{s}–{e}" for s, e, _, _ in entry["outages"])


def day_block(day, entry):
    lines = [f"📅 {label(day)}"]
    if entry is None:
        lines.append("⏳ Графік ще не опублікований")
    elif not entry["outages"]:
        lines.append("✅ Відключень немає")
    else:
        for s, e, ms, me in entry["outages"]:
            start = s if ms == s else f"{ms}–{s}"
            end = e if me == e else f"{e}–{me}"
            lines.append(f"🔴 з {start} до {end}")
    return "\n".join(lines)


SUBS_FILE = Path(__file__).with_name("subscribers.enc")


def _fernet():
    # Ключ шифрування виводиться з токена бота, тож список підписників
    # у публічному репозиторії ніхто сторонній прочитати не зможе.
    from cryptography.fernet import Fernet
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    key = base64.urlsafe_b64encode(hashlib.sha256(("svitlo:" + token).encode()).digest())
    return Fernet(key)


def load_subs():
    owner = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    data = {"ids": [], "offset": 0, "last": {}}
    if SUBS_FILE.exists():
        try:
            data = json.loads(_fernet().decrypt(SUBS_FILE.read_bytes()))
        except Exception as exc:
            print("Не вдалося прочитати список підписників:", type(exc).__name__)
            data["_broken"] = True  # не перезаписувати файл, щоб не втратити підписників
    data.setdefault("last", {})
    data.setdefault("pending", {})
    data.setdefault("info", {})
    for c in owner:
        if c not in data["ids"]:
            data["ids"].append(c)
    return data


def save_subs(data):
    if data.get("_broken"):
        print("Список підписників не збережено: файл пошкоджений")
        return
    SUBS_FILE.write_bytes(_fernet().encrypt(json.dumps(data).encode()))


def tg(method, **params):
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    wait = params.get("timeout", 0) if method == "getUpdates" else 0
    return requests.post(f"https://api.telegram.org/bot{token}/{method}", json=params, timeout=30 + wait)


BTN_SUB = "▶️ Підписатися"
BTN_UNSUB = "⏹ Відписатися"


def keyboard(button):
    return {"keyboard": [[{"text": button}]], "resize_keyboard": True, "is_persistent": True}


def send_one(chat_id, text, markup=None):
    """Повертає id повідомлення; None — Telegram відмовив (наприклад, бота заблоковано);
    False — тимчасовий збій, варто спробувати ще раз. Через обрив зв'язку не падає."""
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if markup:
        params["reply_markup"] = markup
    try:
        resp = tg("sendMessage", **params)
    except requests.RequestException as exc:
        # лише назва помилки: в її тексті є адреса запиту з токеном
        print("Не вдалося надіслати одному з отримувачів:", type(exc).__name__)
        return False
    if not resp.ok:
        print(f"Не вдалося надіслати одному з отримувачів: HTTP {resp.status_code}")
        return False if resp.status_code == 429 or resp.status_code >= 500 else None
    try:
        return resp.json()["result"]["message_id"]
    except Exception:
        return True


def send_schedule(subs, chat_id, text, markup=None):
    """Надсилає графік і видаляє попереднє повідомлення з графіком у цьому чаті,
    щоб у чаті завжди був лише актуальний графік."""
    last = subs.setdefault("last", {})
    old = last.get(chat_id)
    new = send_one(chat_id, text, markup)
    if new:
        subs["info"].setdefault(chat_id, {})["got"] = stamp()
    if isinstance(new, int) and not isinstance(new, bool):
        last[chat_id] = new
        if old and old != new:
            try:
                tg("deleteMessage", chat_id=chat_id, message_id=old)
            except Exception:
                pass  # старе повідомлення могло вже зникнути — не страшно
    return new


def stamp():
    return datetime.now(KYIV).strftime("%d.%m.%Y %H:%M")


def delivery_status(cid):
    """Чи може бот писати людині. Перевіряємо станом «друкує…»: повідомлення він не
    надсилає, а якщо бота заблоковано, Telegram відповідає 403."""
    try:
        r = tg("sendChatAction", chat_id=cid, action="typing")
    except requests.RequestException:
        return "❔ не вдалося перевірити, чи доходять повідомлення"
    if r.ok:
        return "✅ повідомлення доходять"
    if r.status_code == 403:
        return "🚫 заблокував(-ла) бота або видалив(-ла) акаунт"
    return "❔ не вдалося перевірити, чи доходять повідомлення"


def subscriber_block(subs, number, cid):
    name, bio = f"id {cid}", None
    try:
        r = tg("getChat", chat_id=cid)
        if r.ok:
            c = r.json().get("result", {})
            name = " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x) or name
            if c.get("username"):
                name += f" (@{c['username']})"
            bio = c.get("bio")
    except Exception:
        pass
    info = subs["info"].get(cid, {})
    if cid == owner_id():
        return f"{number}. {name} — власник"
    lines = [f"{number}. {name}"]
    if bio:
        lines.append("📝 " + " ".join(bio.split()))
    lines.append(f"📅 підписка: {info.get('since', 'дата невідома')}")
    if info.get("got"):
        lines.append(f"📨 останній графік: {info['got']}")
    lines.append(delivery_status(cid))
    return "\n".join(lines)


def send_subscribers(subs, chat_id):
    """Список підписників для власника. Ділимо на частини: Telegram приймає до 4096 символів."""
    text = f"👥 Підписників: {len(subs['ids'])}"
    for i, cid in enumerate(subs["ids"], 1):
        block = subscriber_block(subs, i, cid)
        if len(text) + len(block) > 3500:
            send_one(chat_id, text)
            text = block
        else:
            text += "\n\n" + block
    send_one(chat_id, text)


def process_updates(subs, wait=0):
    """Обробляє /start, /stop і /subscribers. Повертає список нових підписників.
    wait > 0 — чекати нових повідомлень до wait секунд (довге опитування)."""
    params = {"timeout": wait, "allowed_updates": ["message"]}
    if subs["offset"]:
        params["offset"] = subs["offset"] + 1
    resp = tg("getUpdates", **params)
    if not resp.ok:
        print("getUpdates: HTTP", resp.status_code)
        return []
    joined = []
    for upd in resp.json().get("result", []):
        subs["offset"] = max(subs["offset"], upd["update_id"])
        msg = upd.get("message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            continue
        cid = str(chat["id"])
        text = (msg.get("text") or "").strip().lower()
        if text.startswith("/subscribers"):
            if cid == owner_id():  # команда лише для власника
                send_subscribers(subs, cid)
            continue
        if text.startswith("/start") or "підписатися" in text and "від" not in text:
            if cid not in subs["ids"]:
                subs["ids"].append(cid)
                subs["info"][cid] = {"since": stamp()}
                joined.append(cid)
            elif cid not in joined:
                send_one(cid, "✅ Ви вже підписані на графіки.", keyboard(BTN_UNSUB))
        elif text.startswith("/stop") or "відписатися" in text:
            if cid in subs["ids"] and cid != owner_id():
                subs["ids"].remove(cid)
                subs.get("last", {}).pop(cid, None)
                subs.get("pending", {}).pop(cid, None)
                subs["info"].pop(cid, None)
                if cid in joined:
                    joined.remove(cid)
                send_one(cid, "🔕 Ви відписалися від графіків. Щоб підписатися знову, натисніть кнопку нижче.",
                         keyboard(BTN_SUB))
    if joined or not wait:
        print(f"Підписників: {len(subs['ids'])}, нових: {len(joined)}")
    return joined


WELCOME = "Ви підписалися на графіки. Повідомлення приходитимуть, коли графік з'явиться або зміниться."


def find_changes(days, before, current):
    """Чим графік current відрізняється від before, словами."""
    changes = []
    for day in days:
        key = day.isoformat()
        new = current.get(key)
        if new is None:
            continue
        old = before.get(key)
        when = label_on(day)
        if not isinstance(old, dict):
            changes.append(f"З'явився графік на {when}")
        elif old != new:
            removed = [o for o in old.get("outages", []) if o not in new["outages"]]
            if removed and all(o in old.get("outages", []) for o in new["outages"]):
                gone = ", ".join(f"{o[0]}–{o[1]}" for o in removed)
                changes.append(f"Скасовано відключення на {when}: {gone}")
            else:
                changes.append(f"Змінився графік на {when} (було: {describe(old)})")
    return changes


def send_welcome(subs, cid, days, current):
    """Перше повідомлення новому підписнику. Якщо Telegram недоступний, його
    надішле наступна перевірка (None у pending — людина ще нічого не отримала)."""
    text = build_message(days, days[0], current, [WELCOME], force=True)
    if send_schedule(subs, cid, text, keyboard(BTN_UNSUB)) is False:
        subs["pending"][cid] = None
    else:
        subs["pending"].pop(cid, None)


def build_message(days, today, current, notes, force=False):
    """Текст повідомлення або None, якщо показувати нічого.
    Сьогоднішні відключення, які вже минули, не показуємо."""
    queue = next((v["queue"] for v in current.values() if v.get("queue")), "?")
    now = datetime.now(KYIV).strftime("%H:%M")
    blocks = []

    today_changed = any(label_on(days[0]) in n for n in notes)
    entry = current.get(days[0].isoformat())
    if entry:
        left = [o for o in entry["outages"] if o[3] > now]
        if left:
            blocks.append(day_block(days[0], {**entry, "outages": left}))
        elif today_changed:
            # відключення на сьогодні скасували або вони вже минули — про це теж треба сказати
            blocks.append(f"📅 {label(days[0])}\n✅ Більше відключень сьогодні немає")

    tomorrow = current.get(days[1].isoformat())
    if tomorrow is not None:  # графік на завтра показуємо, лише коли він уже є
        blocks.append(day_block(days[1], tomorrow))

    today_shown = any(b.startswith(f"📅 {label(days[0])}") for b in blocks)
    shown = [n for n in notes if label_on(days[0]) not in n or today_shown]
    if not blocks:
        if not force:
            return None
        blocks.append(f"✅ До кінця дня ({label(days[0])}) відключень більше немає, графіка на {label_on(days[1])} ще немає")

    parts = [f"⚡ {CITY_NAME}, черга {queue}"] + blocks
    if shown:
        parts.append("\n".join(f"ℹ️ {n}" for n in shown))
    return "\n\n".join(parts)


def main():
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    today = datetime.now(KYIV).date()
    days = [today, today + timedelta(days=1)]

    subs = load_subs()
    subs_before = json.loads(json.dumps(subs))
    try:
        joined = process_updates(subs)
    except Exception as exc:  # збій Telegram не має зупиняти перевірку порталу
        print("Не вдалося отримати команди з Telegram:", type(exc).__name__)
        joined = []

    current = fetch()
    if current.pop("__no_schedule__", False):
        # Портал каже, що графіки зараз не застосовуються: відключень немає
        # ні сьогодні, ні завтра (для днів, графік на які вже був відомий)
        current = {}
        for day in days:
            prev = state.get(day.isoformat())
            if isinstance(prev, dict):
                current[day.isoformat()] = {"queue": prev.get("queue"), "outages": []}

    changes = find_changes(days, state, current)
    text = build_message(days, today, current, changes) if changes else None

    # pending — кому через збій Telegram не дійшло попереднє повідомлення:
    # {chat_id: графік, який людина бачила востаннє}. Їм пишемо, що змінилося відтоді.
    pending = subs["pending"]
    known = {k: v for k, v in {**state, **current}.items() if isinstance(v, dict)}
    seen = {d.isoformat(): state[d.isoformat()] for d in days if d.isoformat() in state}
    for cid in subs["ids"]:
        if cid in joined or cid in pending and pending[cid] is None:
            send_welcome(subs, cid, days, known)
        elif cid in pending:
            missed = find_changes(days, pending[cid], known)
            retry = build_message(days, today, known, missed) if missed else None
            if not retry or send_schedule(subs, cid, retry) is not False:
                del pending[cid]
        elif text and send_schedule(subs, cid, text) is False:
            pending[cid] = seen
    if pending:
        print(f"Не доставлено через збій Telegram: {len(pending)}, повторимо наступного разу")
    if text:
        print("Надіслано:", "; ".join(changes))
    else:
        print("Нових змін для показу немає" if changes else "Змін немає")

    if subs != subs_before:  # не перезаписуємо файл без потреби
        save_subs(subs)
    if current:
        state.update(current)
    cutoff = (today - timedelta(days=1)).isoformat()
    state = {k: v for k, v in sorted(state.items()) if k >= cutoff}
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")


HEALTH_FILE = Path(__file__).with_name("health.json")
ALERT_AFTER = 6  # 6 невдалих перевірок поспіль ≈ 30 хвилин


def owner_id():
    ids = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    return ids[0] if ids else None


def error_summary(exc):
    """Тип помилки й рядок check.py, де вона сталася. Сам текст помилки не друкуємо:
    Playwright і requests додають до нього селектори та URL з адресою, а журнал публічний."""
    lines = [f.lineno for f in traceback.extract_tb(exc.__traceback__)
             if Path(f.filename).name == Path(__file__).name]
    return type(exc).__name__ + (f" (check.py, рядок {lines[-1]})" if lines else "")


def run_with_health():
    health = json.loads(HEALTH_FILE.read_text()) if HEALTH_FILE.exists() else {}
    before = dict(health)
    now = datetime.now(KYIV).strftime("%d.%m %H:%M")
    try:
        main()
        sent = True
        if health.get("alerted") and owner_id():
            sent = send_one(owner_id(), f"✅ Бот графіків знову працює (з {now}). Проблему, що почалася {health.get('since')}, вирішено.")
        if sent is not False:  # інакше повідомимо про відновлення наступного разу
            health = {}
    except Exception as exc:  # не валимо workflow через тимчасову помилку
        print("Помилка:", error_summary(exc))
        health["fails"] = health.get("fails", 0) + 1
        health.setdefault("since", now)
        if health["fails"] >= ALERT_AFTER and not health.get("alerted") and owner_id():
            sent = send_one(owner_id(),
                "⚠️ Бот графіків не може отримати графік з порталу Тернопільобленерго "
                f"з {health['since']}. Поки це не вирішено, перевіряйте графік вручну.\n"
                f"Причина: {type(exc).__name__}")
            health["alerted"] = sent is not False
    if health != before:
        HEALTH_FILE.write_text(json.dumps(health, ensure_ascii=False) + "\n")


def listen(seconds):
    """Між перевірками порталу одразу відповідає на команди в Telegram."""
    import time
    deadline = time.time() + seconds
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    subs = load_subs()
    before = json.loads(json.dumps(subs))
    today = datetime.now(KYIV).date()
    days = [today, today + timedelta(days=1)]
    current = {k: v for k, v in state.items() if isinstance(v, dict)}
    while (left := deadline - time.time()) > 5:
        try:
            joined = process_updates(subs, wait=int(min(50, left - 2)))
        except Exception as exc:
            print("Очікування команд:", type(exc).__name__)
            time.sleep(10)
            continue
        for cid in joined:
            send_welcome(subs, cid, days, current)
        if subs != before:
            save_subs(subs)
            before = json.loads(json.dumps(subs))


def setup_bot():
    """Опис бота, який нові люди бачать до натискання «Старт», і меню команд."""
    calls = [
        ("setMyDescription", {"description":
            "⚡ Графік відключень світла: Заліщики, черга 6.2 (дані Тернопільобленерго).\n\n"
            "Натисніть «Старт» внизу — і бот надсилатиме графік, щойно він з'явиться або зміниться."}),
        ("setMyShortDescription", {"short_description": "Графік відключень світла: Заліщики, черга 6.2"}),
        ("setMyCommands", {"commands": [
            {"command": "start", "description": "Підписатися на графік"},
            {"command": "stop", "description": "Відписатися"},
        ]}),
    ]
    if owner_id():  # окреме меню для власника з командою /subscribers
        calls.append(("setMyCommands", {"scope": {"type": "chat", "chat_id": owner_id()}, "commands": [
            {"command": "start", "description": "Підписатися на графік"},
            {"command": "stop", "description": "Відписатися"},
            {"command": "subscribers", "description": "Список підписників (лише для вас)"},
        ]}))
    for method, params in calls:
        resp = tg(method, **params)
        print(method, "OK" if resp.ok else f"HTTP {resp.status_code}")


if __name__ == "__main__":
    if "--listen" in sys.argv:
        try:
            listen(int(sys.argv[sys.argv.index("--listen") + 1]))
        except Exception as exc:
            print("Очікування команд:", type(exc).__name__)
        sys.exit(0)
    if "--setup" in sys.argv:
        try:
            setup_bot()
        except Exception as exc:
            print("Налаштування бота:", type(exc).__name__)
        sys.exit(0)
    run_with_health()
    sys.exit(0)
