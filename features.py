"""Защита, главный экран, автоподнятие, отчёт."""
import asyncio, logging, os, re, time
from datetime import datetime, timedelta, timezone
import requests
import store

CHATS, EVENTS, hits, daily = {}, [], {}, {}
LINKS = ("funpay.com", "google.com", "mail.ru", "yandex.ru", "live.com", "microsoft.com", "rambler.ru", "epicgames.com")

def clean(text):
    """Убирает невидимые символы, коды и пароли перед отправкой в ИИ."""
    text = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]", "", text)[:600]
    text = re.sub(r"(?i)(парол\w*|password|pass|код\w*)(\s*[:=-]\s*)\S+", r"\1\2[скрыто]", text)
    return re.sub(r"\b\d{4,8}\b|\S+@\S+:\S+", "[скрыто]", text)

def limit(chat_id):
    """Не больше 6 сообщений в минуту с чата и 300 запросов к ИИ в сутки.

    Возвращает "minute", "day" или None. Отклонённые сообщения суточный лимит не тратят.
    """
    now, day = time.time(), time.strftime("%Y-%m-%d")
    for old in [k for k, v in hits.items() if now - v[-1] > 60]:
        del hits[old]
    for old in [k for k in daily if k != day]:
        del daily[old]
    recent = [t for t in hits.get(chat_id, []) if now - t < 60]
    if len(recent) >= 6:
        return "minute"
    if daily.get(day, 0) >= 300:
        return "day"
    hits[chat_id] = recent + [now]
    daily[day] = daily.get(day, 0) + 1
    return None

def allowed(chat_id):
    return limit(chat_id) is None

_told = {}

def once_a_day(chat_id):
    """True только при первом обращении за сутки."""
    day = time.strftime("%Y-%m-%d")
    if _told.get(chat_id) == day:
        return False
    _told[chat_id] = day
    return True

def unsafe(answer):
    """Ответ уводит за пределы FunPay или раскрывает настройки."""
    for host in re.findall(r"(?:https?://|www\.)([^/\s)]+)", answer.lower()):
        if not any(host == d or host.endswith("." + d) for d in LINKS):
            return True
    return bool(re.search(r"(?i)t\.me|@\w{4,}(?!\.)\b|телеграм|telegram|discord|дискорд|whatsapp|ватсап|"
                          r"(\+7|\b8)[\s(-]*\d{3}[\s)-]*\d{3}|sk-[\w-]{10,}|указания продавца|база знаний", answer))

def event(text):
    EVENTS.insert(0, f"{datetime.now(timezone(timedelta(hours=5))):%H:%M} · {text[:90]}")
    del EVENTS[8:]

def today(shift=0):
    return (datetime.now(timezone(timedelta(hours=5))) - timedelta(days=shift)).date().isoformat()

def add_sale(price):
    old = float(store.settings().get("sales:" + today(), 0))
    store.set_setting("sales:" + today(), str(old + price))

_cache = [0, None, None]

def home():
    import funpay_helper, stats
    if time.time() - _cache[0] > 300:
        try:
            balance, _ = asyncio.run(stats.collect())
            _cache[:] = [time.time(), str(balance.available_rub), None]
        except Exception as e:
            _cache[:] = [time.time(), None, str(e)[:100]]
    cfg = store.settings()
    return {"name": funpay_helper.STATUS["аккаунт"].split(" (")[0],
            "online": funpay_helper.STATUS["аккаунт"] != "не подключён",
            "balance": _cache[1], "bars": [float(cfg.get("sales:" + today(i), 0)) for i in range(6, -1, -1)],
            "events": EVENTS, "chats": [{"id": str(k), **v} for k, v in reversed(list(CHATS.items()))][:15]}

def account():
    import funpay_helper as h
    return h.Account(h.golden_key(), h.UA).get()

def reply(chat_id, text):
    import funpay_helper as h
    h.sent.add(text.strip())
    account().send_message(int(chat_id) if str(chat_id).isdigit() else chat_id, text)

def raise_lots():
    """Поднимает лоты разделов из настройки raise_nodes. Возвращает ответы FunPay."""
    acc, result = account(), []
    for node in re.findall(r"\d+", store.settings()["raise_nodes"]):
        button = acc.page(f"/lots/{node}/trade").select_one(".js-lot-raise")
        if not button:
            result.append(f"{node}: кнопка поднятия не найдена")
            continue
        try:  # сбой одного раздела не должен мешать остальным
            r = acc.http.post("https://funpay.com/lots/raise", timeout=20,
                              headers={"x-requested-with": "XMLHttpRequest"},
                              data={"game_id": button["data-game"], "node_id": button["data-node"]}).json()
            result.append(f"{node}: {r.get('msg') or ('нужно подтверждение на сайте' if r.get('modal') else 'отправлено')}")
        except (requests.RequestException, ValueError, KeyError) as e:
            result.append(f"{node}: ошибка {type(e).__name__}")
    return result or ["Укажите номера разделов в настройках"]

async def loop():
    tick = 0
    while True:
        try:
            cfg = await asyncio.to_thread(store.settings)
            if cfg["raise"] == "1" and tick % 20 == 0:
                for line in await asyncio.to_thread(raise_lots):
                    event("Поднятие " + line)
            now = datetime.now(timezone(timedelta(hours=5)))
            if cfg["report"] == "1" and now.hour == 21 and cfg.get("reported") != today():
                import funpay_helper
                # отметка в базе: перезапуск сервера не отправит отчёт второй раз
                await asyncio.to_thread(store.set_setting, "reported", today())
                total = float(cfg.get("sales:" + today(), 0))
                await asyncio.to_thread(funpay_helper.notify, f"Продажи за сегодня: {total:g} ₽")
        except Exception:
            logging.exception("Ошибка фоновых задач")
        tick += 1
        await asyncio.sleep(60)
