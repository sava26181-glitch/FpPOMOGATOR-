"""Вывод с FunPay в USDT TRC20: по кнопке или сам, с лимитами и без повторных заявок.

Поля запроса withdraw/withdraw сверены с FunPayCardinal (FunPayAPI/account.py, метод withdraw).
Адрес кошелька берётся только из переменной окружения: из чата и панели его не поменять.
"""
import asyncio
import hashlib
import logging
import os
import secrets
import threading
import time

import requests
from aiogram import F
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

import features
import store

log = logging.getLogger("withdraw")
DEFAULTS = {"threshold": 1500, "limit": 5000, "auto": False}
NEED_CONFIRMED = 3       # столько выводов должно дойти, прежде чем включится автомат
OFFER_TTL = 1800         # кнопка «Вывести» действует полчаса
MINIMUM = 200
# Ставки из формы FunPay от 28.12.2026; нужны только для предварительной оценки
FEE_FIXED, FEE_PART, RATE = 85, 0.06, 85.69
LZT_RUB_PER_USDT = 500 / 6.258489   # столько рублей зачислил LZT за 1 USDT в тот же день
FIELDS = ("id", "amount", "usdt", "status", "note", "created_at")
_lock = threading.Lock()


def init():
    store.db("create table if not exists fp_withdrawals (id text primary key, amount integer not null, "
             "usdt double precision not null default 0, status text not null, note text not null default '', "
             "created_at double precision not null)")
    store.db("alter table fp_withdrawals enable row level security")


# ---------- настройки и журнал ----------
def config():
    import autobuy
    return {**DEFAULTS, **autobuy.load("wd_config", {})}


def set_config(**changes):
    import autobuy
    cfg = config()
    for key in ("threshold", "limit"):
        if key in changes:
            value = int(changes[key] or 0)
            if value and value < MINIMUM:
                raise ValueError(f"Меньше {MINIMUM} ₽ выводить нельзя: сумму съест комиссия")
            cfg[key] = max(0, value)
    if "auto" in changes:
        if changes["auto"] and confirmed() < NEED_CONFIRMED:
            raise ValueError(f"Автомат включится после {NEED_CONFIRMED} выводов, получение которых вы подтвердите. "
                             f"Сейчас: {confirmed()}")
        cfg["auto"] = bool(changes["auto"])
    autobuy.save("wd_config", cfg)
    return cfg


def rows(where="1 = 1", args=()):
    return [dict(zip(FIELDS, r)) for r in
            store.db(f"select {', '.join(FIELDS)} from fp_withdrawals where {where} order by created_at desc", args)]


def mark(wid, status, note="", usdt=None):
    store.db("update fp_withdrawals set status = %s, note = %s where id = %s", (status, note, wid))
    if usdt is not None:
        store.db("update fp_withdrawals set usdt = %s where id = %s", (usdt, wid))


def confirmed():
    return store.db("select count(*) from fp_withdrawals where status = 'received'")[0][0]


def unresolved():
    """Заявки с неизвестным исходом: пока они есть, новых не создаём."""
    return rows("status in ('sending', 'unknown')")


def spent_today():
    # В сумму входит всё, что могло уйти, кроме явных отказов
    return sum(r["amount"] for r in rows("id like %s and status <> 'rejected'", (features.today() + "-%",)))


def estimate(amount):
    """Сколько USDT придёт, приблизительно: точную сумму FunPay сообщает в ответе."""
    return max(0.0, (amount - FEE_FIXED) * (1 - FEE_PART) / RATE)


# ---------- адрес ----------
ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def valid_address(address):
    """Проверка контрольной суммы TRC20: опечатка в одном символе не пройдёт."""
    if len(address) != 34 or not address.startswith("T") or any(c not in ALPHABET for c in address):
        return False
    number = 0
    for c in address:
        number = number * 58 + ALPHABET.index(c)
    try:
        raw = number.to_bytes(25, "big")
    except OverflowError:
        return False
    body, check = raw[:21], raw[21:]
    return raw[0] == 0x41 and hashlib.sha256(hashlib.sha256(body).digest()).digest()[:4] == check


def address():
    value = os.getenv("FUNPAY_WITHDRAW_ADDRESS", "").strip()
    if not value:
        raise ValueError("Не задана переменная FUNPAY_WITHDRAW_ADDRESS")
    if not valid_address(value):
        raise ValueError("FUNPAY_WITHDRAW_ADDRESS не похож на адрес TRC20: проверьте, скопирован ли он целиком")
    return value


def short(value):
    return f"{value[:4]}…{value[-4:]}"


# ---------- FunPay ----------
def balance():
    import stats
    current, _ = asyncio.run(stats.collect())
    return float(current.available_rub)


def allowed_amount(available):
    """(сумма, причина отказа) с учётом порога, дневного лимита и незавершённых заявок."""
    cfg = config()
    if unresolved():
        return 0, "есть заявка с неизвестным результатом, сначала проверьте её: /withdraw"
    amount = int(available)
    if cfg["limit"]:
        amount = min(amount, cfg["limit"] - spent_today())
    if amount < MINIMUM:
        return 0, f"доступно {available:.0f} ₽, сегодня уже выведено {spent_today()} ₽ из {cfg['limit']} ₽"
    return amount, ""


def send(amount):
    """Одна заявка на вывод. Запрос к FunPay никогда не повторяется."""
    target = address()
    with _lock:
        possible, reason = allowed_amount(balance())
        if amount > possible:
            raise ValueError(reason or f"сейчас можно вывести не больше {possible} ₽")
        # Номер заявки занимается в базе: второй экземпляр сервера ту же не отправит
        wid = f"{features.today()}-{len(rows('id like %s', (features.today() + '-%',))) + 1}"
        if not store.db("insert into fp_withdrawals (id, amount, status, created_at) values (%s, %s, 'sending', %s) "
                        "on conflict (id) do nothing returning id", (wid, amount, time.time())):
            raise ValueError("другая заявка уже отправляется")
        try:
            acc = features.account()
        except Exception as exc:
            mark(wid, "rejected", "нет входа в FunPay")
            raise ValueError(f"FunPay недоступен ({type(exc).__name__}), заявка не отправлялась") from None
        try:
            r = acc.http.post("https://funpay.com/withdraw/withdraw", timeout=60,
                              headers={"accept": "*/*", "x-requested-with": "XMLHttpRequest"},
                              data={"csrf_token": acc.csrf, "currency_id": "rub", "ext_currency_id": "usdt_trc",
                                    "wallet": target, "amount_int": str(amount)})
            answer = r.json()
            code = r.status_code
        except (requests.RequestException, ValueError) as exc:
            answer, code = None, type(exc).__name__
        if isinstance(answer, dict) and answer.get("error"):
            note = str(answer.get("msg") or "без пояснения")[:300]
            mark(wid, "rejected", note)
        elif isinstance(answer, dict) and code == 200 and answer.get("amount_ext"):
            mark(wid, "sent", usdt=float(answer["amount_ext"]))
        else:
            note = str((answer or {}).get("msg") or "")[:200] if isinstance(answer, dict) else ""
            mark(wid, "unknown", note or f"непонятный ответ ({code})")
    return rows("id = %s", (wid,))[0]


# ---------- сообщения ----------
def _button(text, data):
    return InlineKeyboardButton(text=text, callback_data="wd:" + data)


def _keyboard(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[[b] for b in buttons])


async def say(text, **kw):
    import autobuy
    if autobuy._send:
        await autobuy._send(text, **kw)


def _check_buttons(row):
    return _keyboard(_button("USDT пришли", "ok:" + row["id"]), _button("Заявки на FunPay нет", "no:" + row["id"]))


async def report(row):
    if row["status"] == "sent":
        await say(f"Заявка на вывод отправлена: {row['amount']} ₽, к получению {row['usdt']:g} USDT. "
                  "Когда деньги придут, нажмите кнопку.", reply_markup=_keyboard(_button("USDT пришли", "ok:" + row["id"])))
    elif row["status"] == "rejected":
        await say(f"FunPay отклонил вывод {row['amount']} ₽: {row['note']}")
    else:
        await say(f"Результат вывода {row['amount']} ₽ неизвестен: {row['note']}.\nПроверьте список операций: "
                  "https://funpay.com/account/balance\nДо вашего ответа новых заявок не будет.",
                  reply_markup=_check_buttons(row))


async def offer(available=None):
    """Сообщение с кнопкой вывода. Каждая кнопка срабатывает один раз."""
    import autobuy
    target = address()
    available = await asyncio.to_thread(balance) if available is None else available
    amount, reason = await asyncio.to_thread(allowed_amount, available)
    if not amount:
        raise ValueError(reason)
    key = secrets.token_hex(4)
    await asyncio.to_thread(autobuy.save, "wd_offer", {"key": key, "amount": amount, "at": time.time()})
    await say(f"Можно вывести {amount} ₽.\nПридёт примерно {estimate(amount):.2f} USDT TRC20 на {short(target)}.",
              reply_markup=_keyboard(_button(f"Вывести {amount} ₽", "go:" + key)))


def take_offer(key):
    import autobuy
    with _lock:
        saved = autobuy.load("wd_offer", {})
        if saved.get("key") != key or time.time() - saved.get("at", 0) > OFFER_TTL:
            return 0
        autobuy.save("wd_offer", {})
        return saved["amount"]


async def on_button(c: CallbackQuery):
    import autobuy
    await c.answer()
    _, action, *rest = c.data.split(":")
    value = rest[0] if rest else ""
    try:
        if action == "go":
            amount = await asyncio.to_thread(take_offer, value)
            if not amount:
                return await say("Эта кнопка уже использована или устарела. Новая: /withdraw")
            await say(f"Отправляю заявку на {amount} ₽…")
            return await report(await asyncio.to_thread(send, amount))
        if action == "lzt":
            await asyncio.to_thread(autobuy.save, "lzt_auto", True)
            await asyncio.to_thread(autobuy.save, "lzt_paused", False)
            dry = " Включён тестовый режим: покупок не будет." if autobuy.filters()["dry"] else ""
            return await say("Автобай снова работает." + dry)
        row = (await asyncio.to_thread(rows, "id = %s", (value,)) or [None])[0]
        if not row or row["status"] not in ("sent", "unknown", "sending"):
            return await say("По этой заявке ответ уже получен")
        if action == "no":
            if row["status"] == "sent":
                return
            await asyncio.to_thread(mark, value, "rejected", "продавец не нашёл заявку на FunPay")
            return await say("Отметил: заявки нет, деньги не уходили.")
        await asyncio.to_thread(mark, value, "received")
        await topup(row)
    except Exception as exc:
        log.warning("вывод: %s: %s", type(exc).__name__, exc)
        await say(f"Не получилось: {exc}"[:1000])


async def topup(row):
    """Деньги дошли: подсказка по пополнению LZT. Счёт создаёт и оплачивает владелец."""
    usdt = row["usdt"] or estimate(row["amount"])
    count = await asyncio.to_thread(confirmed)
    left = "" if count < NEED_CONFIRMED else " Автоматический вывод можно включить: /withdraw auto on"
    await say(f"Подтверждённых выводов: {count}.{left}\n\nНа {usdt:g} USDT можно пополнить LZT примерно на "
              f"{int(usdt * LZT_RUB_PER_USDT)} ₽ через @CryptoBot: LZT → Пополнить баланс.\n"
              "Пришлите счёт командой /pay ссылка. После зачисления нажмите кнопку.",
              reply_markup=_keyboard(_button("LZT пополнен, продолжать покупки", "lzt")))


# ---------- команда, панель, цикл ----------
STATUS = {"sending": "отправляется", "sent": "отправлен", "received": "получен", "rejected": "отклонён",
          "unknown": "результат неизвестен"}


def state():
    cfg = config()
    try:
        target, problem = short(address()), ""
    except ValueError as exc:
        target, problem = "", str(exc)
    return {**cfg, "address": target, "problem": problem, "today": spent_today(), "confirmed": confirmed(),
            "need": NEED_CONFIRMED,
            "history": [{**r, "status": STATUS[r["status"]]} for r in rows()[:5]]}


async def command(m, args):
    args = args.lower().split()
    try:
        if args[:1] == ["auto"] and args[1:2] and args[1] in ("on", "off"):
            await asyncio.to_thread(lambda: set_config(auto=args[1] == "on"))
        elif args[:1] == ["limit"] and len(args) == 2 and args[1].isdigit():
            await asyncio.to_thread(lambda: set_config(limit=args[1]))
        elif len(args) == 1 and args[0].isdigit():
            await asyncio.to_thread(lambda: set_config(threshold=args[0]))
        s = await asyncio.to_thread(state)
        lines = [f"Порог: {s['threshold']} ₽, лимит в день: {s['limit'] or 'нет'}",
                 f"Автомат: {'включён' if s['auto'] else 'выключен'}, подтверждённых выводов {s['confirmed']}",
                 f"Кошелёк: {s['address'] or s['problem']}"]
        lines += [f"{r['id']}: {r['amount']} ₽, {r['status']}" for r in s["history"]]
        await m.answer("\n".join(lines) + "\n\n/withdraw 1500 — порог\n/withdraw limit 5000 — лимит в день\n"
                       "/withdraw auto on — автомат", parse_mode=None)
        for row in await asyncio.to_thread(unresolved):
            await report(row)
        if not args and not s["problem"]:
            await offer()
    except Exception as exc:
        await m.answer(f"Не получилось: {exc}"[:1000], parse_mode=None)


async def tick():
    """Раз в две минуты: предложить вывод или, если включён автомат, вывести."""
    import autobuy
    import json
    cfg = await asyncio.to_thread(config)
    cached = json.loads((await asyncio.to_thread(store.settings)).get("dash_cache", "{}")).get("balance")
    if not cfg["threshold"] or not cached or float(cached) < cfg["threshold"]:
        return
    if autobuy.load("wd_pause", "") == features.today():
        return
    if cfg["auto"]:
        available = await asyncio.to_thread(balance)
        amount, _ = await asyncio.to_thread(allowed_amount, available)
        if amount < cfg["threshold"]:
            return
        try:
            row = await asyncio.to_thread(send, amount)
        except ValueError as exc:
            await asyncio.to_thread(autobuy.save, "wd_pause", features.today())
            return await say(f"Автовывод на сегодня остановлен: {exc}")
        if row["status"] != "sent":  # отказ или неясность: до завтра больше не пробуем
            await asyncio.to_thread(autobuy.save, "wd_pause", features.today())
        return await report(row)
    if autobuy.load("wd_offered", "") != features.today():
        await asyncio.to_thread(autobuy.save, "wd_offered", features.today())
        try:
            await offer()
        except ValueError as exc:
            await say(f"Баланс {cached} ₽, но вывод недоступен: {exc}")


def setup(dp, mine):
    dp.callback_query.register(on_button, F.data.startswith("wd:"), mine)
