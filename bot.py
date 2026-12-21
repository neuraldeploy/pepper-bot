import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

TOKEN = os.environ["TG_TOKEN"].strip()
CHAT_ID = os.environ["TG_CHAT_ID"].strip()
MANUAL = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

# Правила уведомлений. Сработает любое из них.
# Формат: (минимум огоньков, минимальный возраст в минутах, максимальный возраст в минутах).
# Pepper пишет возраст приблизительно ("около 2 часов"), поэтому 59 исключает
# "около 1 часа", а 120 включает "около 2 часов".
RULES = [
    (160, 5, 30),     # быстрый старт: 160+ огоньков у сделки возрастом 5-30 минут
    (300, 0, 59),     # 300+ огоньков за первый час
    (450, 0, 120),    # 450+ огоньков за два часа
]

PAGES = [
    "https://www.pepper.ru/",
    "https://www.pepper.ru/new",
    "https://www.pepper.ru/hot",
]
STATE_FILE = "state.json"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9",
}

DEAL_RE = re.compile(r"/(?:deals|coupons)/[^/?#]+-(\d+)(?:[?#]|$)")
AGE_RE = re.compile(
    r"(?:около\s+)?(\d+)?\s*(секунд|минут|час|ден|дн|недел|месяц|год|лет)\w*\s+назад"
)
AGE_EXACT = re.compile(
    r"^\s*(?:(?:около\s+)?(?:\d+\s+)?(?:секунд|минут|час|ден|дн|недел|месяц|год|лет)\w*\s+назад"
    r"|только что)\s*$",
    re.I,
)
UNITS = {"секунд": 0, "минут": 1, "час": 60, "ден": 1440, "дн": 1440,
         "недел": 10080, "месяц": 43200, "год": 525600, "лет": 525600}
TEMP_EXACT = re.compile(r"^\s*(\d[\d\s\u00a0\u202f]*)°\s*$")
TEMP_ANY = re.compile(r"(\d[\d\s\u00a0\u202f]*)°")


def deal_id(href):
    m = DEAL_RE.search(href)
    return m.group(1) if m else None


def to_minutes(m):
    return int(m.group(1) or 1) * UNITS[m.group(2)]


def age_minutes(node):
    # сначала ищем отдельный элемент с возрастом, например "22 минуты назад"
    for s in node.find_all(string=AGE_EXACT):
        low = s.lower()
        if "только что" in low:
            return 0
        return to_minutes(AGE_RE.search(low))
    # запасной вариант: первая подходящая фраза в тексте карточки
    m = AGE_RE.search(node.get_text(" ", strip=True).lower())
    return to_minutes(m) if m else None


def temperature(node):
    for s in node.find_all(string=TEMP_EXACT):
        return int(re.sub(r"\D", "", TEMP_EXACT.match(s).group(1)))
    m = TEMP_ANY.search(node.get_text(" ", strip=True))
    return int(re.sub(r"\D", "", m.group(1))) if m else None


def parse(html):
    soup = BeautifulSoup(html, "html.parser")
    deals = {}
    for a in soup.find_all("a", href=True):
        did = deal_id(a["href"])
        if not did or did in deals:
            continue
        node = a
        for _ in range(8):
            node = node.parent
            if node is None:
                break
            ids = {deal_id(l["href"]) for l in node.find_all("a", href=True)} - {None}
            if len(ids) > 1:      # забрались слишком высоко: в блоке уже несколько сделок
                break
            text = node.get_text(" ", strip=True)
            if "°" in text and ("назад" in text or "только что" in text):
                temp, age = temperature(node), age_minutes(node)
                if temp is not None and age is not None:
                    title = max(
                        (x.get_text(" ", strip=True) for x in node.find_all("a", href=True)
                         if deal_id(x["href"]) == did),
                        key=len,
                    )
                    deals[did] = {
                        "id": did,
                        "title": title[:200],
                        "temp": temp,
                        "age": age,
                        "url": urljoin("https://www.pepper.ru", a["href"].split("?")[0]),
                    }
                break
    return deals


def matches(deal):
    return any(deal["temp"] >= t and lo <= deal["age"] <= hi for t, lo, hi in RULES)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, ValueError):
        state = {}
    state.setdefault("seen", {})
    return state


def send(text):
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": CHAT_ID, "text": text},
        timeout=30,
    )
    if not r.ok:
        print(f"Telegram ответил {r.status_code}: {r.text}")
    r.raise_for_status()


def main():
    state = load_state()
    now = int(time.time())
    found, failed = {}, 0

    for url in PAGES:
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            r.raise_for_status()
        except requests.RequestException as e:
            print(f"Ошибка при открытии {url}: {e}")
            failed += 1
            continue
        page = parse(r.text)
        print(f"{url}: распознано сделок {len(page)}")
        if not page:
            print(r.text[:3000])   # для диагностики
        found.update(page)

    if failed == len(PAGES):
        if MANUAL:
            try:
                send("⚠️ Не удалось открыть pepper.ru (возможно, блокировка). Подробности в логе Actions.")
            except requests.RequestException:
                pass
        sys.exit(1)

    # в лог пишем три самые горячие сделки, чтобы видеть, что бот считал
    for d in sorted(found.values(), key=lambda d: -d["temp"])[:3]:
        print(f"топ: {d['temp']}° · {d['age']} мин · {d['title'][:60]}")

    sent = send_errors = 0
    for d in found.values():
        if d["id"] in state["seen"]:
            continue
        if matches(d):
            try:
                send(f"🔥 {d['temp']}° · возраст около {d['age']} мин\n{d['title']}\n{d['url']}")
            except requests.RequestException:
                print("Не удалось отправить сообщение в Telegram: проверьте TG_TOKEN и TG_CHAT_ID")
                send_errors += 1
                continue
            state["seen"][d["id"]] = now
            sent += 1

    state["seen"] = {k: v for k, v in state["seen"].items() if now - v < 3 * 86400}
    state["heartbeat"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)

    if MANUAL:
        top = sorted(found.values(), key=lambda d: -d["temp"])[:3]
        lines = [
            f"✅ Бот работает. Распознано сделок: {len(found)}, отправлено уведомлений: {sent}.",
            "Ниже три самые горячие сделки на сайте сейчас. Это проверка, а не уведомления: "
            "под ваши правила они могут не подходить.",
        ]
        lines += [f"\n{d['temp']}° · {d['age']} мин · {d['title'][:60]}\n{d['url']}" for d in top]
        if not found:
            lines.append("⚠️ Ничего не распознано, пришлите лог запуска Claude.")
        try:
            send("\n".join(lines))
        except requests.RequestException:
            print("Не удалось отправить сообщение в Telegram: проверьте TG_TOKEN и TG_CHAT_ID")
            send_errors += 1

    if send_errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
