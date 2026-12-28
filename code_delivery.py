"""Выдача кодов подтверждения покупателям FunPay через LZT Letters 2."""
import asyncio
import logging
import os
import re
import time

import requests

import letters2
import orders

log = logging.getLogger("codes")
COMMAND = re.compile(r"^\s*[!/]?\s*(?:код|code)(?:\s+#?([a-z0-9]{6,12}))?\s*[.!?]*\s*$", re.I)
WAIT = 900        # сколько ждём письмо
POLL = 20         # пауза между проверками одного ящика
MAX_CODES = 5     # кодов на один заказ
EARLY = 180       # письмо могло прийти чуть раньше, чем бот заметил оплату

FALLBACK = "Не получилось получить код автоматически. Продавец проверит заказ и ответит здесь."
_busy = set()     # заказы, по которым код уже ищется
_chats = set()    # чаты, где команда ещё проверяется


def is_command(text):
    return bool(COMMAND.match(str(text or "")))


def shared_allowed():
    return os.getenv("LETTERS_ALLOW_SHARED", "0").lower() in ("1", "true", "yes")


def account():
    import features
    return features.account()


async def _quiet(call, *args):
    """Уведомление не должно срывать выдачу."""
    try:
        await call(*args)
    except Exception:
        log.exception("уведомление не отправлено")


def _blocker(order):
    """Почему код по заказу выдавать нельзя (для продавца) или None."""
    if order["status"] != "paid":
        return f"статус заказа {order['status']}"
    if not order["mailbox_key"] or not order["mailbox_hash"]:
        return order["note"] or "почта заказа не определена"
    others = [] if shared_allowed() else orders.rivals(order)
    if others:
        return ("на этой почте есть другие оплаченные заказы: "
                + ", ".join("#" + o["order_id"] for o in others)
                + ". Нельзя понять, кому адресован код")
    return None


def find_letter(order):
    """Самый новый подходящий код: (дата, код) или None. Пароль живёт только внутри вызова."""
    letters = letters2.get_letters(orders.mailbox_of(order["mailbox_key"]), deadline=150)
    since = max(order["paid_at"] - EARLY, orders.last_sent_date(order["order_id"]))
    for date, code in letters2.extract_codes(letters, since, WAIT):
        if orders.claim_code(order, date, code) == "reserved":
            return date, code
        return None  # самое новое письмо уже выдано: более старые коды не действуют
    return None


async def _send_code(order, chat_id, code, reply):
    for attempt in range(3):
        try:
            return await reply(chat_id, f"Ваш код: {code}")
        except Exception as exc:
            log.warning("заказ %s: FunPay не принял код (%s)", order["order_id"], type(exc).__name__)
            if attempt == 2:
                raise RuntimeError("код найден, но FunPay не принял сообщение") from None
            await asyncio.sleep(2 * (attempt + 1))


async def _search(order, chat_id, reply, notify, until):
    """Ждёт письмо и отправляет код. Заказ перепроверяется перед самой отправкой."""
    order_id, error, reported = order["order_id"], None, False
    while True:
        found = None
        try:
            found = await asyncio.to_thread(find_letter, order)
            error = None
        except letters2.Letters2Error as exc:
            if exc.fatal:
                raise
            error = exc
            log.warning("заказ %s: %s", order_id, exc)
            if not reported:
                reported = True
                await _quiet(notify, f"Код по заказу #{order_id} пока не получен: {exc}. Продолжаю попытки.")
        if found:
            date, code = found
            try:
                order = await asyncio.to_thread(lambda: orders.verify_paid(account(), order_id))
            except requests.RequestException as exc:  # письмо закреплено за заказом, попробуем ещё раз
                error, found = RuntimeError(f"FunPay не отвечает ({type(exc).__name__})"), None
        if found:
            problem = await asyncio.to_thread(_blocker, order)
            if problem:
                raise RuntimeError(f"код не выдан: {problem}")
            await _send_code(order, chat_id, code, reply)
            await asyncio.to_thread(orders.mark_code_sent, order, date, code)
            log.info("заказ %s: код выдан", order_id)
            await _quiet(notify, f"Код по заказу #{order_id} выдан покупателю {order['buyer']}")
            return
        if time.time() + POLL >= until:
            break
        await asyncio.sleep(POLL)
    if error:
        raise error
    await reply(chat_id, "Свежего кода нет. Запросите его в Epic Games ещё раз и через минуту напишите !код")


async def _run(order, chat_id, reply, notify, until):
    order_id = order["order_id"]
    if order_id in _busy:
        return
    _busy.add(order_id)
    try:
        await _search(order, chat_id, reply, notify, until)
    except Exception as exc:  # CancelledError сюда не попадает: после перезапуска поиск продолжится
        log.warning("заказ %s: %s: %s", order_id, type(exc).__name__, exc)
        await _quiet(notify, f"Не смог выдать код по заказу #{order_id}: {exc}"[:4000])
        await _quiet(reply, chat_id, FALLBACK)
    finally:
        _busy.discard(order_id)
    try:
        await asyncio.to_thread(orders.update, order_id, code_until=0)
    except Exception:
        log.exception("заказ %s: состояние не сохранено", order_id)


async def handle(chat_id, author_id, text, reply, notify):
    """Команда !код. True, если сообщение обработано."""
    match = COMMAND.match(str(text or ""))
    if not match:
        return False
    if chat_id in _chats:
        return True
    _chats.add(chat_id)
    try:
        order = await _pick(chat_id, author_id, match[1], reply, notify)
        if order is None:
            return True
        until = time.time() + WAIT
        await asyncio.to_thread(orders.update, order["order_id"], code_until=until, chat_id=str(chat_id))
        await _quiet(reply, chat_id, "Ищу код в письмах, это может занять до 15 минут, пришлю сам.")
    except Exception as exc:
        log.exception("команда !код")
        await _quiet(notify, f"Не смог проверить заказ в чате {chat_id} ({type(exc).__name__}): {exc}"[:4000])
        await _quiet(reply, chat_id, FALLBACK)
        return True
    finally:
        _chats.discard(chat_id)
    await _run(order, chat_id, reply, notify, until)
    return True


async def _pick(chat_id, author_id, wanted, reply, notify):
    """Находит оплаченный заказ именно этого покупателя или объясняет отказ."""
    await asyncio.to_thread(lambda: orders.sync(account(), 10))
    mine = await asyncio.to_thread(orders.of_buyer, author_id, chat_id)
    paid = [o for o in mine if o["status"] == "paid"]
    if not paid:
        await _quiet(notify, f"Просят код в чате {chat_id}, но оплаченного заказа этого покупателя нет")
        await reply(chat_id, "Не вижу оплаченного заказа в этом чате. Продавец проверит и ответит здесь.")
        return None
    if wanted:
        paid = [o for o in paid if o["order_id"].lower() == wanted.lower()]
        if not paid:
            await reply(chat_id, "Среди ваших оплаченных заказов такого номера нет. Проверьте номер заказа.")
            return None
    elif len(paid) > 1:
        # заказы без почты (другие товары) не мешают выбрать единственный подходящий
        paid = [o for o in paid if o["mailbox_hash"]] or paid[:1]
        if len(paid) > 1:
            numbers = ", ".join("#" + o["order_id"] for o in paid[:10])
            await reply(chat_id, f"У вас несколько оплаченных заказов: {numbers}. "
                                 "Напишите команду с номером, например: !код " + paid[0]["order_id"])
            return None
    order = paid[0]
    if order["order_id"] in _busy:
        await reply(chat_id, "Уже ищу код по этому заказу, пришлю сам.")
        return None
    order = await asyncio.to_thread(lambda: orders.verify_paid(account(), order["order_id"]))
    problem = await asyncio.to_thread(_blocker, order)
    if not problem and not order["chat_id"]:
        problem = "личный чат с покупателем не подтверждён"
    if problem:
        await _quiet(notify, f"Код по заказу #{order['order_id']} не выдан: {problem}")
        await reply(chat_id, FALLBACK)
        return None
    if await asyncio.to_thread(orders.codes_sent, order["order_id"]) >= MAX_CODES:
        await _quiet(notify, f"Покупатель по заказу #{order['order_id']} исчерпал {MAX_CODES} кодов")
        await reply(chat_id, "Лимит кодов исчерпан, продавец ответит здесь.")
        return None
    return order


async def resume(reply, notify):
    """После перезапуска продолжает поиски, которые не успели завершиться."""
    waiting = await asyncio.to_thread(orders.pending_codes)
    if waiting:
        log.info("продолжаю поиск кодов: %s", len(waiting))
    await asyncio.gather(*(_run(o, o["chat_id"], reply, notify, o["code_until"]) for o in waiting))
