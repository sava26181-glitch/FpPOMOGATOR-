"""Покупка аккаунта Fortnite на lzt.market + простые фильтры + авто-режим."""
import asyncio, base64, json, logging, math, os, time
from typing import Any, Dict, List, Optional, Tuple
import requests
from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup
import store
import features

# Возможные базовые URL и пути для категории Fortnite
BASES = [
    "https://api.lzt.market",
    "https://prod-api.lzt.market",
]
PATHS = [
    "/fortnite",
    "/market/fortnite",
]

DEFAULTS = {
    "pickaxes": ["Leviathan Axe"],
    "dances": ["Take the L"],
    "email": "yes",        # yes | no | any
    "days": 40,            # отлёга: лот активен не позже N дней назад
    "max": 4000,           # цена до, ₽
    "skins": 10,           # скинов от
    "markup": 40,          # наценка, %
    "node": 248,           # раздел FunPay (только для публикации лота)
    "spend": 4000,         # лимит ₽/день
    "buys": 2,             # покупок/день
    "seller": 1,           # покупок с одного продавца/день
    "dry": 0,
}

def _j(key: str, default: Any) -> Any:
    raw = store.settings().get(key, json.dumps(default))
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return default
    return raw

def filters() -> Dict[str, Any]:
    return {**DEFAULTS, **_j("lzt_filters", {})}

def save(f: Dict[str, Any]) -> None:
    store.set_setting("lzt_filters", json.dumps(f))

def today() -> str:
    return features.today()

class Http:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers["Authorization"] = "Bearer " + "".join(os.environ["LZT_TOKEN"].split())
        self.s.headers["User-Agent"] = "Mozilla/5.0 lzt-bot"

    def call(self, method: str, url: str, **kw) -> Dict[str, Any]:
        last: Optional[Exception] = None
        for attempt in range(3):
            try:
                r = self.s.request(method, url, timeout=90, **kw)
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep((1, 2, 4)[attempt])
                    last = RuntimeError(f"{method} {url} -> {r.status_code}")
                    continue
                if r.status_code in (401, 403):
                    raise RuntimeError(f"{method} {url} -> {r.status_code} (токен?)")
                try:
                    data = r.json()
                except ValueError:
                    raise RuntimeError(f"{method} {url}: не JSON ({r.status_code})")
                if not r.ok or data.get("errors"):
                    raise RuntimeError(f"{method} {url} ({r.status_code}): {data.get('errors')}"[:400])
                return data
            except requests.RequestException as e:
                last = e
                time.sleep((1, 2, 4)[attempt])
        raise RuntimeError(f"HTTP fail: {last}")

http = Http()
lock = asyncio.Lock()

def cosmetic(name: str) -> str:
    cache = _j("cosmetic_ids", {})
    if name in cache:
        return cache[name]
    r = requests.get("https://fortnite-api.com/v2/cosmetics/br/search", params={"name": name}, timeout=30)
    r.raise_for_status()
    cid = r.json()["data"]["id"].lower()
    cache[name] = cid
    store.set_setting("cosmetic_ids", json.dumps(cache))
    return cid

def params_for(f: Dict[str, Any], page: int = 1) -> Dict[str, Any]:
    p: Dict[str, Any] = {
        "pmax": f["max"],
        "smin": f["skins"],
        "currency": "rub",
        "order_by": "price_to_up",
        "daybreak": f["days"],
        "page": page,
        "origin[]": "personal",
    }
    if f["email"] in ("yes", "no"):
        p["changeEmail"] = f["email"]
    if f["pickaxes"]:
        p["pickaxe[]"] = [cosmetic(x) for x in f["pickaxes"]]
    if f["dances"]:
        p["dance[]"] = [cosmetic(x) for x in f["dances"]]
    return p

def search(f: Dict[str, Any], page: int = 1) -> List[Dict[str, Any]]:
    errors = []
    for base in BASES:
        for path in PATHS:
            url = base + path
            try:
                data = http.call("GET", url, params=params_for(f, page))
                return data.get("items", []) or []
            except RuntimeError as e:
                errors.append(str(e))
    raise RuntimeError("search fail: " + " | ".join(errors)[:400])

def find(limit: int = 10, pages: int = 2) -> List[Dict[str, Any]]:
    f = filters()
    seen: Dict[str, Dict[str, Any]] = {}
    for page in range(1, pages + 1):
        try:
            items = search(f, page)
        except RuntimeError:
            if page == 1:
                raise
            break
        if not items:
            break
        for i in items:
            iid = str(i.get("item_id"))
            if iid and iid not in seen:
                seen[iid] = i
        if len(seen) >= limit:
            break
    return sorted(seen.values(), key=lambda x: x.get("price", 0))[:limit]

def taken() -> Dict[str, int]:
    d = _j("auto_taken", {"date": "", "sellers": {}})
    return d.get("sellers", {}) if d.get("date") == today() else {}

def mark(seller: str) -> None:
    s = taken()
    s[seller] = s.get(seller, 0) + 1
    store.set_setting("auto_taken", json.dumps({"date": today(), "sellers": s}))

def deals() -> List[Tuple[Dict[str, Any], int, int]]:
    f = filters()
    sellers = taken()
    out = []
    for i in find(limit=20, pages=2):
        cost = math.ceil(float(i.get("price", 0)))
        if not cost:
            continue
        seller = str(i.get("seller_id") or i.get("seller") or "")
        if sellers.get(seller, 0) >= f["seller"]:
            continue
        if store.settings().get(f"buy:{i['item_id']}"):
            continue
        out.append((i, cost, math.ceil(cost * (1 + f["markup"] / 100))))
    return out[:10]

def secrets_line(item: Dict[str, Any]) -> str:
    login = item.get("loginData") or {}
    mail = item.get("emailLoginData") or {}
    if not login.get("login") or not login.get("password"):
        raise RuntimeError("lzt не вернул данные входа")
    line = f"Логин: {login['login']} Пароль: {login['password']}"
    if mail.get("login"):
        line += f" Почта: {mail['login']} Пароль почты: {mail.get('password', '')}"
    return line

def buy(item_id: int, price: int) -> Dict[str, Any]:
    f = filters()
    key = "spent:" + today()
    spent = float(store.settings().get(key, 0))
    if spent + price > f["spend"]:
        raise RuntimeError(f"Лимит {f['spend']} ₽: потрачено {spent:.0f}")
    if store.settings().get(f"buy:{item_id}"):
        raise RuntimeError("Этот аккаунт уже покупался")
    store.set_setting(key, str(spent + price))
    # Для покупки используем тот же базовый URL, что и для поиска
    url = BASES[0] + PATHS[0] + f"/{item_id}/fast-buy"
    item = http.call("POST", url, params={"price": price})["item"]
    store.set_setting(f"buy:{item_id}", secrets_line(item))
    seller = str(item.get("seller_id") or item.get("seller") or "")
    if seller:
        mark(seller)
    return item

def image(item_id: int) -> int:
    url = BASES[0] + PATHS[0] + f"/{item_id}/image"
    raw = base64.b64decode(http.call("GET", url, params={"type": "skins"})["base64"])
    acc = features.account()
    r = acc.http.post("https://funpay.com/file/addOfferImage", timeout=60,
                      data={"file_id": "0"},
                      headers={"x-requested-with": "XMLHttpRequest"},
                      files={"file": ("skins.png", raw, "image/png")})
    r.raise_for_status()
    return r.json()["fileId"]

def publish(item: Dict[str, Any], price: int, create_lot, sell: Optional[int] = None) -> str:
    f = filters()
    skins = item.get("fortnite_skin_count", "?")
    lot = {
        "раздел": str(f["node"]),
        "fields[type]": "Продажа",
        "название": f"Fortnite аккаунт, скинов: {skins}",
        "описание": (f"Аккаунт Fortnite. Кирка: {', '.join(f['pickaxes']) or '—'}. "
                     f"Эмоция: {', '.join(f['dances']) or '—'}. Скинов: {skins}. "
                     "Данные придут после оплаты."),
        "цена": str(sell or math.ceil(price * (1 + f["markup"] / 100))),
        "количество": "1",
        "товары": store.settings()[f"buy:{item['item_id']}"],
    }
    note = ""
    try:
        lot["fields[images]"] = str(image(item["item_id"]))
    except Exception as e:
        note = f" Без картинки: {e}"
    create_lot(lot)
    return f"Лот отправлен за {lot['цена']} ₽.{note}"

async def auto_loop(say, create_lot) -> None:
    while True:
        await asyncio.sleep(600)
        try:
            f = await asyncio.to_thread(filters)
            st = await asyncio.to_thread(store.settings)
            key = "autocount:" + today()
            if st.get("auto") != "1" or int(st.get(key, 0)) >= f["buys"]:
                continue
            async with lock:
                dl = await asyncio.to_thread(deals)
                for i, cost, sell in dl:
                    spent = float(st.get("spent:" + today(), 0))
                    if spent + cost > f["spend"]:
                        continue
                    if f["dry"]:
                        await say(f"DRY: {i['item_id']} {cost} ₽ → {sell} ₽")
                        break
                    await asyncio.to_thread(store.set_setting, key, str(int(st.get(key, 0)) + 1))
                    item = await asyncio.to_thread(buy, int(i["item_id"]), cost)
                    res = await asyncio.to_thread(publish, item, cost, create_lot, sell)
                    await say(f"Автопокупка {cost} ₽. {res}")
                    break
        except Exception as e:
            logging.exception("auto")
            await asyncio.to_thread(store.set_setting, "auto", "0")
            await say(f"Автопокупка выключена: {e}")

def btn(text: str, data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=data)]])

def show(f: Dict[str, Any]) -> str:
    return (
        "⚙️ Фильтры\n"
        f"Кирка: {', '.join(f['pickaxes']) or '—'}\n"
        f"Эмоция: {', '.join(f['dances']) or '—'}\n"
        f"Смена почты: {f['email']}\n"
        f"Отлёга: ≤ {f['days']} дн.\n"
        f"Цена до: {f['max']} ₽\n"
        f"Скинов от: {f['skins']}\n"
        f"Наценка: {f['markup']}%\n"
        f"FunPay раздел лотов: {f['node']}\n"
        f"Лимит: {f['spend']} ₽ / {f['buys']} шт / продавец {f['seller']}\n"
        f"Dry-run: {'да' if f['dry'] else 'нет'}"
    )

def setup(dp, create_lot) -> None:
    async def _get() -> Dict[str, Any]:
        return await asyncio.to_thread(filters)

    @dp.message(Command("f"))
    async def f_show(m: Message):
        await m.answer(show(await _get()))

    @dp.message(Command("days"))
    async def days(m: Message):
        p = m.text.split()[1:]
        f = await _get()
        if p and p[0].isdigit():
            f["days"] = int(p[0])
            await asyncio.to_thread(save, f)
        await m.answer(f"Отлёга: ≤ {f['days']} дн.\n/days 40")

    @dp.message(Command("max"))
    async def maxp(m: Message):
        p = m.text.split()[1:]
        f = await _get()
        if p and p[0].isdigit():
            f["max"] = int(p[0])
            await asyncio.to_thread(save, f)
        await m.answer(f"Цена до: {f['max']} ₽\n/max 4000")

    @dp.message(Command("skins"))
    async def skins(m: Message):
        p = m.text.split()[1:]
        f = await _get()
        if p and p[0].isdigit():
            f["skins"] = int(p[0])
            await asyncio.to_thread(save, f)
        await m.answer(f"Скинов от: {f['skins']}\n/skins 10")

    @dp.message(Command("email"))
    async def email(m: Message):
        p = m.text.split()[1:]
        f = await _get()
        if p and p[0].lower() in ("yes", "no", "any"):
            f["email"] = p[0].lower()
            await asyncio.to_thread(save, f)
        await m.answer(f"Смена почты: {f['email']}\n/email yes | no | any")

    @dp.message(Command("pick"))
    async def pick(m: Message):
        p = m.text.split()[1:]
        f = await _get()
        if not p or p[0] == "list":
            return await m.answer("Кирки: " + (", ".join(f["pickaxes"]) or "—"))
        op = p[0].lower()
        name = " ".join(p[1:]).strip()
        if op == "add" and name and name not in f["pickaxes"]:
            f["pickaxes"].append(name)
        elif op == "rm":
            f["pickaxes"] = [x for x in f["pickaxes"] if x.lower() != name.lower()]
        elif op == "clear":
            f["pickaxes"] = []
        else:
            return await m.answer("/pick add Название | /pick rm Название | /pick clear | /pick list")
        await asyncio.to_thread(save, f)
        await m.answer("Кирки: " + (", ".join(f["pickaxes"]) or "—"))

    @dp.message(Command("dance"))
    async def dance(m: Message):
        p = m.text.split()[1:]
        f = await _get()
        if not p or p[0] == "list":
            return await m.answer("Эмоции: " + (", ".join(f["dances"]) or "—"))
        op = p[0].lower()
        name = " ".join(p[1:]).strip()
        if op == "add" and name and name not in f["dances"]:
            f["dances"].append(name)
        elif op == "rm":
            f["dances"] = [x for x in f["dances"] if x.lower() != name.lower()]
        elif op == "clear":
            f["dances"] = []
        else:
            return await m.answer("/dance add Название | /dance rm Название | /dance clear | /dance list")
        await asyncio.to_thread(save, f)
        await m.answer("Эмоции: " + (", ".join(f["dances"]) or "—"))

    @dp.message(Command("markup"))
    async def markup(m: Message):
        p = m.text.split()[1:]
        f = await _get()
        if p and p[0].isdigit():
            f["markup"] = int(p[0])
            await asyncio.to_thread(save, f)
        await m.answer(f"Наценка: {f['markup']}%\n/markup 40")

    @dp.message(Command("node"))
    async def node(m: Message):
        p = m.text.split()[1:]
        f = await _get()
        if p and p[0].isdigit():
            f["node"] = int(p[0])
            await asyncio.to_thread(save, f)
        await m.answer(f"FunPay раздел для лотов: {f['node']}\n/node 248 (это НЕ поиск)")

    @dp.message(Command("limits"))
    async def limits(m: Message):
        p = m.text.split()[1:]
        f = await _get()
        if len(p) >= 3 and all(x.isdigit() for x in p[:3]):
            f["spend"], f["buys"], f["seller"] = map(int, p[:3])
            await asyncio.to_thread(save, f)
        await m.answer(f"Лимит: {f['spend']} ₽ / {f['buys']} шт / продавец {f['seller']}\n/limits 4000 2 1")

    @dp.message(Command("dry"))
    async def dry(m: Message):
        p = m.text.split()[1:]
        f = await _get()
        if p and p[0].lower() in ("on", "off"):
            f["dry"] = 1 if p[0].lower() == "on" else 0
            await asyncio.to_thread(save, f)
        await m.answer(f"Dry-run: {'вкл' if f['dry'] else 'выкл'}\n/dry on | off")

    @dp.message(Command("reset"))
    async def reset(m: Message):
        await asyncio.to_thread(save, DEFAULTS)
        await m.answer("Сброшено.\n" + show(DEFAULTS))

    @dp.message(Command("params"))
    async def params(m: Message):
        f = await _get()
        await m.answer(json.dumps(params_for(f), ensure_ascii=False, indent=1)[:4000])

    @dp.message(Command("deals"))
    async def best(m: Message):
        try:
            found = await asyncio.to_thread(deals)
        except Exception as e:
            return await m.answer(f"Ошибка: {e}")
        if not found:
            return await m.answer("Ничего. " + show(await _get()))
        for i, cost, sell in found[:5]:
            await m.answer(f"Купить {cost} ₽ → продать {sell} ₽\nhttps://lzt.market/{i['item_id']}",
                           reply_markup=btn(f"Купить {cost} ₽", f"ask:{i['item_id']}:{cost}"))

    @dp.message(Command("find"))
    async def find_cmd(m: Message):
        try:
            items = await asyncio.to_thread(find, 10, 2)
        except Exception as e:
            return await m.answer(f"Ошибка lzt: {e}")
        if not items:
            return await m.answer("Ничего. " + show(await _get()))
        for i in items[:5]:
            price = math.ceil(float(i["price"]))
            await m.answer(f"Скинов: {i.get('fortnite_skin_count', '?')}, цена {price} ₽\nhttps://lzt.market/{i['item_id']}",
                           reply_markup=btn(f"Купить {price} ₽", f"ask:{i['item_id']}:{price}"))

    @dp.message(Command("auto"))
    async def auto(m: Message):
        p = m.text.split()[1:]
        if p in (["on"], ["off"]):
            await asyncio.to_thread(store.set_setting, "auto", "1" if p == ["on"] else "0")
        on = (await asyncio.to_thread(store.settings)).get("auto") == "1"
        await m.answer(f"Автопокупка {'ВКЛ' if on else 'выкл'}\n/auto on | off")

    @dp.callback_query(F.data.startswith("ask:"))
    async def ask(c: CallbackQuery):
        await c.answer()
        await c.message.edit_reply_markup(reply_markup=btn("Да, купить и выставить", c.data.replace("ask", "buy", 1)))

    @dp.callback_query(F.data.startswith("buy:"))
    async def buy_cb(c: CallbackQuery):
        await c.answer()
        await c.message.edit_reply_markup(reply_markup=None)
        _, item_id, price = c.data.split(":")
        async with lock:
            try:
                item = await asyncio.to_thread(buy, int(item_id), int(price))
                await c.message.answer("Куплено. Выставляю лот…")
                await c.message.answer(await asyncio.to_thread(publish, item, int(price), create_lot))
            except Exception as e:
                await c.message.answer(f"Не получилось: {e}")
