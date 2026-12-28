"""Тикет в поддержку FunPay, если покупатель забыл подтвердить заказ.

Поля формы ищутся по подписям. Не нашли поле или вариант — ничего не отправляем.
"""
import asyncio
import logging
import os
import re
import time
from html import escape
from urllib.parse import urljoin

from bs4 import BeautifulSoup

import features
import orders
import store

log = logging.getLogger("tickets")
FUNPAY, SUPPORT = "https://funpay.com", "https://support.funpay.com"
# Если покупатель пишет такое, это спор, а не забывчивость: решает владелец
PROBLEM = re.compile(r"не работает|не могу|не получ|не подход|неверн|не приш|обман|скам|верни|возврат|"
                     r"проблем|бан|забанен|not work|refund|scam", re.I)


def norm(text):
    return " ".join(str(text).split()).strip(" *").casefold()


def label_of(form, field):
    node = form.find("label", attrs={"for": field.get("id")}) if field.get("id") else None
    node = node or field.find_parent("label")
    if node is None:
        box = field.find_parent(class_=re.compile("form-group|mb-3|field"))
        node = box.find("label") if box else None
    return norm(node.get_text(" ")) if node else ""


def pick(select, wanted):
    for option in select.find_all("option"):
        if wanted in norm(option.get_text()):
            return option.get("value", option.get_text(strip=True))
    raise ValueError(f"в форме нет варианта «{wanted}»")


def fill(html, nick, order_id, text):
    """(адрес отправки, поля). Чистая функция, без сети."""
    soup = BeautifulSoup(html, "html.parser")
    form = next((f for f in soup.find_all("form") if f.find("textarea")), None)
    if form is None:
        raise ValueError("форма заявки не найдена")
    data, found = {}, set()
    for field in form.find_all(["input", "select", "textarea"]):
        name, kind = field.get("name"), field.get("type", "")
        if not name or kind in ("file", "submit", "button"):
            continue
        label = label_of(form, field)
        if field.name == "textarea":
            data[name], _ = f"<p>{escape(text)}</p>", found.add("text")
        elif kind == "radio":
            if "продавец" in label:
                data[name] = field.get("value", "on")
                found.add("role")
        elif field.name == "select":
            if "тема" in label:
                data[name] = pick(field, "забыл подтвердить")
                found.add("theme")
            else:
                chosen = field.find("option", selected=True)
                data[name] = chosen.get("value", "") if chosen else ""
        elif "ник" in label or "логин" in label:
            data[name], _ = nick, found.add("nick")
        elif "номер заказа" in label:
            data[name], _ = order_id, found.add("order")
        else:
            data[name] = field.get("value", "")
    missing = {"nick", "order", "role", "theme", "text"} - found
    if missing:
        raise ValueError("не нашёл в форме поля: " + ", ".join(sorted(missing)))
    return form.get("action") or "", data


def open_form(acc):
    """Вход в поддержку через FunPay и страница формы «Проблема с заказом»."""
    def get(url):
        r = acc.http.get(url, timeout=30)
        r.raise_for_status()
        return r
    get(FUNPAY + "/support/sso?return_to=%2Ftickets%2Fnew")
    url = os.getenv("FUNPAY_TICKET_URL", "")
    if not url:
        start = BeautifulSoup(get(SUPPORT + "/tickets/new").text, "html.parser")
        number = next((o.get("value") for o in start.find_all("option")
                       if "проблема с заказом" in norm(o.get_text())), None)
        url = f"{SUPPORT}/tickets/create/{number}" if str(number).isdigit() else SUPPORT + "/tickets/create/1"
    r = get(url)
    return r.url, r.text


def message_text(order_id):
    return (f"Здравствуйте! Заказ #{order_id} выполнен, но покупатель не подтвердил его. "
            "Прошу проверить переписку и подтвердить заказ.")


def submit(acc, order_id, dry=False):
    page_url, html = open_form(acc)
    action, data = fill(html, acc.username, order_id, message_text(order_id))
    target = urljoin(page_url, action)
    if not target.startswith(SUPPORT + "/"):
        raise ValueError("форма ведёт не на support.funpay.com")
    if dry:
        return target
    r = acc.http.post(target, data=data, timeout=45,
                      headers={"x-requested-with": "XMLHttpRequest", "referer": page_url})
    r.raise_for_status()
    try:
        answer = r.json()
        action_url = (answer.get("action") or {}).get("url", "")
    except (ValueError, AttributeError):
        action_url = r.url
    if not re.search(r"/tickets/\d+", action_url):
        raise ValueError("поддержка не подтвердила создание заявки, проверьте список заявок")
    return urljoin(SUPPORT, action_url)


# ---------- кому и когда ----------
def hours():
    return float(os.getenv("TICKET_AFTER_HOURS", "24"))


def enabled():
    return store.settings().get("tickets", "0") == "1"


def delivered(order):
    """Товар точно выдан: лот автобая или покупателю уже отправлен код."""
    return bool(order["deal_id"]) or orders.codes_sent(order["order_id"]) > 0


def complaint(acc, order):
    buyer = str(order["buyer_id"])
    if not buyer or not order["chat_id"]:
        return True  # переписку проверить нельзя
    for m in acc.history(int(order["chat_id"])):
        if str(m.get("author")) == buyer:
            text = BeautifulSoup(m.get("html") or "", "html.parser").get_text(" ")
            if PROBLEM.search(text):
                return True
    return False


def run(acc):
    """Один проход. Возвращает сообщения владельцу. Не больше одной заявки за раз."""
    notes, now = [], time.time()
    for order in orders.sync(acc, max_age=300):
        oid = order["order_id"]
        key = "ticket:" + oid
        if order["status"] != "paid" or store.settings().get(key):
            continue
        if now - order["paid_at"] < hours() * 3600 or not delivered(order):
            continue
        if complaint(acc, order):
            store.set_setting(key, "manual")
            notes.append(f"Заказ #{oid}: покупатель мог жаловаться, тикет не отправляю. Проверьте чат.")
            continue
        if acc.order_page(oid).status.name != "PAID":
            continue
        submit(acc, oid, dry=True)  # форма не совпала — отметку не ставим
        store.set_setting(key, "sending")  # вторую заявку по этому заказу не создадим
        try:
            link = submit(acc, oid)
        except Exception as exc:
            notes.append(f"Заказ #{oid}: результат отправки тикета неизвестен ({exc}). Проверьте заявки.")
        else:
            store.set_setting(key, "sent")
            notes.append(f"Отправил тикет по заказу #{oid}: {link}")
        break
    return notes


async def command(m, args):
    """/ticket on|off, /ticket test НОМЕР, /ticket НОМЕР."""
    args = args.split()
    try:
        if args[:1] in (["on"], ["off"]):
            await asyncio.to_thread(store.set_setting, "tickets", "1" if args[0] == "on" else "0")
        elif args:
            dry = args[0] == "test"
            oid = args[-1].lstrip("#").upper()
            if not re.fullmatch(r"[A-Z0-9]{8}", oid):
                raise ValueError("номер заказа — 8 символов")
            acc = await asyncio.to_thread(features.account)
            result = await asyncio.to_thread(submit, acc, oid, dry)
            if not dry:
                await asyncio.to_thread(store.set_setting, "ticket:" + oid, "sent")
            return await m.answer(("Форма совпала, ничего не отправлено: " if dry else "Тикет отправлен: ") + result,
                                  parse_mode=None)
        on = await asyncio.to_thread(enabled)
        await m.answer(f"Автотикет: {'включён' if on else 'выключен'}, через {hours():g} ч после оплаты.\n"
                       "/ticket on | off\n/ticket test НОМЕР — проверить форму\n/ticket НОМЕР — отправить сейчас",
                       parse_mode=None)
    except Exception as exc:
        await m.answer(f"Не получилось: {exc}"[:1000], parse_mode=None)


async def loop(send):
    while True:
        try:
            if await asyncio.to_thread(enabled):
                acc = await asyncio.to_thread(features.account)
                for note in await asyncio.to_thread(run, acc):
                    await send(note)
        except Exception as exc:
            log.warning("тикеты: %s: %s", type(exc).__name__, exc)
        await asyncio.sleep(1800)
