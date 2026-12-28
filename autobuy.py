"""LZT Market: поиск, покупка Fortnite-аккаунтов и лот на FunPay."""
import asyncio
import json
import logging
import os
import time
from datetime import date
from urllib.parse import parse_qsl, urlsplit

import requests
from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import store

log = logging.getLogger("autobuy")
BASES = ("https://api.lzt.market", "https://prod-api.lzt.market")
OWNER = int(os.environ["OWNER_ID"])
ALL_ORIGINS = ["personal", "resale", "stealer", "phishing", "brute", "other"]
DEFAULTS = {
    "pickaxes": [], "dances": [], "email": "yes", "days": 30, "max": 500,
    "skins": 1, "markup": 40, "node": "", "spend": 1000, "buys": 2,
    "seller": 1, "dry": 1, "extra": {}, "link": "",
    "origins": ALL_ORIGINS[:],
}

_buy_lock = asyncio.Lock()
_create_lot = None
_send = None
_shown = set()


class LZTError(Exception):
    pass


def load(key, default):
    data = store.settings() if callable(store.settings) else store.settings
    value = data.get(key)
    if value is None:
        return default
    return json.loads(value) if isinstance(value, str) else value


def save(key, value):
    store.set_setting(key, json.dumps(value, ensure_ascii=False))


def filters():
    f = {**DEFAULTS, **load("lzt_filters", {})}
    if not f.get("origins"):
        f["origins"] = ALL_ORIGINS[:]
    return f


def today():
    s = load("lzt_day", {})
    if s.get("date") != str(date.today()):
        s = {"date": str(date.today()), "spent": 0, "buys": 0, "sellers": {}}
    return s


def api(method, path, retry=True, **kw):
    headers = {"Authorization": f"Bearer {os.environ['LZT_TOKEN'].strip()}",
               "Accept": "application/json"}
    last = "нет ответа"
    for attempt in range(4 if retry else 1):
        base = BASES[attempt % 2] if retry else load("lzt_base", BASES[0])
        try:
            r = requests.request(method, base + path, headers=headers, timeout=60, **kw)
        except requests.RequestException as e:
            last = repr(e)
        else:
            try:
                data = r.json()
            except ValueError:
                data = {}
            errors = data.get("errors")
            if r.ok and not errors:
                save("lzt_base", base)
                return data
            last = f"{r.status_code} {base}{path}: {errors or r.text[:300]}"
            busy = "retry_request" in str(errors)
            if not (busy or r.status_code in (404, 429) or r.status_code >= 500):
                break
            if not retry and busy:
                for _ in range(10):
                    time.sleep(3)
                    r = requests.request(method, base + path, headers=headers, timeout=60, **kw)
                    data = r.json()
                    errors = data.get("errors")
                    if r.ok and not errors:
                        return data
                    last = f"{r.status_code}: {errors}"
                    if "retry_request" not in str(errors):
                        break
                break
        if retry:
            time.sleep(3 * (attempt + 1))
    raise LZTError(last)


def cosmetic_id(name, kind):
    cache = load("cosmetic_ids", {})
    key = f"{kind}:{name.lower()}"
    if key not in cache:
        r = requests.get("https://fortnite-api.com/v2/cosmetics/br/search",
                         params={"name": name, "type": kind}, timeout=30)
        if r.status_code != 200:
            raise LZTError(f"Не нашёл предмет: {name} (нужно английское название)")
        cache[key] = r.json()["data"]["id"].lower()
        save("cosmetic_ids", cache)
    return cache[key].removeprefix("eid_")


def safe(item, origins):
    origin = (item.get("item_origin") or "").lower()
    if origin == "resale":
        sub = (item.get("resale_item_origin") or "").lower()
        return sub in origins
    return origin in origins


def link_params(link, origins):
    skip = ("origin[]", "currency", "page")
    params = [p for p in parse_qsl(urlsplit(link.strip()).query) if p[0] not in skip]
    if not params:
        raise LZTError("В ссылке нет фильтров. Настройте их на lzt.market и скопируйте адрес целиком.")
    return params + [("currency", "rub")] + [("origin[]", o) for o in origins]


def diagnose(f):
    if f["link"]:
        params = link_params(f["link"], f["origins"])
        found = api("GET", "/epicgames",
                    params=[p for p in params if p[0] != "origin[]"]).get("items", [])
        counts = {}
        for i in found:
            origin = i.get("item_origin", "?")
            if origin == "resale":
                origin = f"resale из {i.get('resale_item_origin') or 'неизвестно'}"
            counts[origin] = counts.get(origin, 0) + 1
        rows = [f"{k}: {v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])]
        return (f"По ссылке найдено {len(found)}, разрешённых среди них нет.\n" + "\n".join(rows)
                if found else "По ссылке ничего нет даже без фильтра происхождения.")
    steps = [("происхождение", [("currency", "rub")] + [("origin[]", o) for o in f["origins"]]),
             ("цена", [("pmax", f["max"])]), ("скины", [("smin", f["skins"])])]
    if f["days"]:
        steps.append(("отлёга", [("daybreak", f["days"])]))
    if f["email"] != "any":
        steps.append(("смена почты", [("change_email", f["email"])]))
    for key, kind, param in (("pickaxes", "pickaxe", "pickaxe[]"), ("dances", "emote", "dance[]")):
        for name in f[key]:
            cid = cosmetic_id(name, kind)
            steps.append((f"{name} ({cid})", [(param, cid)]))
    params, lines = [], []
    for label, extra in steps:
        params += extra
        data = api("GET", "/epicgames", params=params)
        count = data.get("totalItems", len(data.get("items", [])))
        lines.append(f"{label}: {count}")
        if not count:
            break
        time.sleep(3)
    return "Сколько аккаунтов остаётся:\n" + "\n".join(lines)


def search(f):
    origins = f["origins"]
    if f["link"]:
        found = api("GET", "/epicgames", params=link_params(f["link"], origins)).get("items", [])
        return [i for i in found if safe(i, origins)]
    params = [("currency", "rub"), ("order_by", "price_to_up")]
    params += [("origin[]", o) for o in origins]
    params += [("pmax", f["max"]), ("smin", f["skins"])]
    if f["days"]:
        params.append(("daybreak", f["days"]))
    if f["email"] != "any":
        params.append(("change_email", f["email"]))
    params += [("pickaxe[]", cosmetic_id(n, "pickaxe")) for n in f["pickaxes"]]
    params += [("dance[]", cosmetic_id(n, "emote")) for n in f["dances"]]
    return [i for i in api("GET", "/epicgames", params=params).get("items", []) if safe(i, origins)]


def price_of(item):
    return float(item.get("rub_price") or item["price"])


def check_limits(item, f):
    s = today()
    seller = str((item.get("seller") or {}).get("user_id"))
    price = price_of(item)
    if not safe(item, f["origins"]):
        return "происхождение не разрешено"
    if price > f["max"]:
        return "цена выше max"
    if s["spent"] + price > f["spend"]:
        return "дневной лимит денег"
    if s["buys"] >= f["buys"]:
        return "дневной лимит покупок"
    if s["sellers"].get(seller, 0) >= f["seller"]:
        return "лимит на продавца"
    if str(item["item_id"]) in load("lzt_bought", []):
        return "уже покупали"
    return None


def secret_text(data):
    if isinstance(data, dict):
        return data.get("raw") or f"{data.get('login', '')}:{data.get('password', '')}"
    return str(data or "—")


async def buy(item_id):
    async with _buy_lock:
        f = filters()
        item = (await asyncio.to_thread(api, "GET", f"/{item_id}"))["item"]
        reason = check_limits(item, f)
        if reason:
            return await _send(f"Пропуск {item_id}: {reason}")
        price = price_of(item)
        sell = round(price * (1 + f["markup"] / 100))
        if f["dry"]:
            return await _send(f"DRY-RUN: купил бы {item_id} за {price:.0f} ₽, выставил бы за {sell} ₽")
        s = today()
        seller = str((item.get("seller") or {}).get("user_id"))
        s["spent"] += price
        s["buys"] += 1
        s["sellers"][seller] = s["sellers"].get(seller, 0) + 1
        save("lzt_day", s)
        save("lzt_bought", load("lzt_bought", []) + [str(item_id)])
        try:
            res = await asyncio.to_thread(api, "POST", f"/{item_id}/fast-buy",
                                          retry=False, json={"price": item["price"]})
        except Exception as e:
            return await _send(f"Покупка {item_id} не подтверждена: {e}\n"
                               "Проверьте заказы на LZT вручную, повторно не покупаю.")
        bought = res.get("item", {})
        secret = (f"Аккаунт: {secret_text(bought.get('loginData'))}\n"
                  f"Почта: {secret_text(bought.get('emailLoginData'))}")
        deals = load("lzt_deals", [])[-29:]
        deals.append({"id": item_id, "buy": price, "sell": sell, "date": str(date.today())})
        save("lzt_deals", deals)
        await _send(f"Куплен {item_id} за {price:.0f} ₽\n{secret}")
        if not f["node"]:
            return await _send(f"Раздел FunPay не задан (/node). Выставьте вручную за {sell} ₽")
        skins = bought.get("epicgames_fortnite_skin_count") or item.get("epicgames_fortnite_skin_count", "?")
        items = "" if f["link"] else ", ".join(f["pickaxes"] + f["dances"])
        lot = {
            "раздел": str(f["node"]),
            "название": f"Fortnite | скинов: {skins} {items}".strip()[:100],
            "описание": f"Аккаунт Fortnite. Скинов: {skins}. {items}".strip(),
            "цена": str(sell),
            "количество": "1",
            "товары": " | ".join(secret.splitlines()),
            **f["extra"],
        }
        try:
            await asyncio.to_thread(_create_lot, lot)
            await _send(f"Лот на FunPay отправлен: {sell} ₽. Проверьте его.")
        except Exception as e:
            log.exception("create_lot")
            await _send(f"Не смог выставить лот: {e}"[:4000])


def card(item):
    origin = item.get("item_origin", "?")
    if origin == "resale":
        origin = f"resale/{item.get('resale_item_origin') or '?'}"
    text = (f"{item.get('title', '')[:100]}\n{price_of(item):.0f} ₽ · "
            f"скинов: {item.get('epicgames_fortnite_skin_count', '?')} · {origin}\n"
            f"https://lzt.market/{item['item_id']}/")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Купить", callback_data=f"lzt:{item['item_id']}")]])
    return text, kb


async def set_filter(m: Message, command: CommandObject):
    cmd, arg = command.command, (command.args or "").strip()
    f = filters()
    try:
        if cmd == "reset":
            f = dict(DEFAULTS)
        elif cmd in ("f", "dance") and arg:
            key = "pickaxes" if cmd == "f" else "dances"
            f[key] = [] if arg == "-" else [x.strip() for x in arg.split(",") if x.strip()]
        elif cmd == "email" and arg in ("yes", "no", "any"):
            f["email"] = arg
        elif cmd == "origins":
            if not arg or arg == "all":
                f["origins"] = ALL_ORIGINS[:]
            elif arg == "default":
                f["origins"] = ["personal", "resale"]
            elif arg == "none":
                f["origins"] = []
            else:
                picked = [x.strip().lower() for x in arg.split(",") if x.strip()]
                bad = [x for x in picked if x not in ALL_ORIGINS]
                if bad:
                    return await m.answer(f"Неизвестные origin: {bad}\nДоступно: {ALL_ORIGINS}")
                f["origins"] = picked
        elif cmd in ("days", "max", "skins", "markup", "dry") and arg:
            f[cmd] = max(0, int(arg))
        elif cmd == "node" and arg:
            f["node"] = arg
        elif cmd == "limits" and arg:
            f["spend"], f["buys"], f["seller"] = map(int, arg.split())
        elif cmd != "params":
            return await m.answer(
                "Примеры: /f Leviathan Axe · /dance Floss · /email yes · /days 30 · "
                "/max 500 · /limits 1000 2 1 · /dry 1 · /origins stealer,phishing,brute · "
                "/origins default · /origins all · /origins none · «-» очищает список")
    except ValueError:
        return await m.answer("Нужны числа. Например: /limits 1000 2 1")
    save("lzt_filters", f)
    await m.answer("\n".join(f"{k}: {v}" for k, v in f.items()))


async def find(m: Message):
    try:
        items = await asyncio.to_thread(search, filters())
    except Exception as e:
        return await m.answer(f"Ошибка поиска: {e}"[:4000])
    if not items:
        return await m.answer((await asyncio.to_thread(diagnose, filters()))[:4000])
    for item in items[:5]:
        text, kb = card(item)
        await m.answer(text, reply_markup=kb)


async def on_buy(c: CallbackQuery):
    global _send
    _send = lambda t: c.bot.send_message(OWNER, t[:4000])
    await c.answer("Проверяю…")
    try:
        await buy(int(c.data[4:]))
    except Exception as e:
        await c.message.answer(f"Ошибка: {e}"[:4000])


async def deals(m: Message):
    rows = [f"{d['date']} #{d['id']}: {d['buy']:.0f} → {d['sell']} ₽"
            for d in load("lzt_deals", [])]
    await m.answer("\n".join(rows) or "Покупок пока нет")


async def auto(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg in ("on", "off"):
        save("lzt_auto", arg == "on")
    s = today()
    await m.answer(f"Авто: {'вкл' if load('lzt_auto', False) else 'выкл'} (/auto on|off)\n"
                   f"Сегодня: {s['spent']:.0f} ₽, покупок {s['buys']}, "
                   f"dry={filters()['dry']}\nOrigins: {filters()['origins']}")


async def lot_field(m: Message, command: CommandObject):
    key, _, value = (command.args or "").partition(" ")
    f = filters()
    if key.startswith("fields["):
        if value.strip() in ("", "-"):
            f["extra"].pop(key, None)
        else:
            f["extra"][key] = value.strip()
        save("lzt_filters", f)
    await m.answer(f"Поля лота: {f['extra'] or 'нет'}\nЗадать: /lotfield fields[имя] значение")


def setup(dp, create_lot):
    global _create_lot
    _create_lot = create_lot
    mine = F.from_user.id == OWNER
    dp.message.register(set_filter, Command(
        "f", "dance", "email", "origins", "days", "max", "skins", "markup",
        "node", "dry", "limits", "reset", "params"), mine)
    dp.message.register(find, Command("find"), mine)
    dp.message.register(deals, Command("deals"), mine)
    dp.message.register(auto, Command("auto"), mine)
    dp.message.register(lot_field, Command("lotfield"), mine)
    dp.callback_query.register(on_buy, F.data.startswith("lzt:"), mine)


async def auto_loop(send, create_lot):
    global _send, _create_lot
    _send, _create_lot = send, create_lot
    while True:
        try:
            if load("lzt_auto", False):
                f = filters()
                for item in await asyncio.to_thread(search, f):
                    seen = f["dry"] and item["item_id"] in _shown
                    if not seen and check_limits(item, f) is None:
                        _shown.add(item["item_id"])
                        await buy(item["item_id"])
                        break
        except Exception as e:
            log.exception("auto")
            try:
                await send(f"Авто-режим: {e}"[:4000])
            except Exception:
                log.exception("send")
        await asyncio.sleep(600)
