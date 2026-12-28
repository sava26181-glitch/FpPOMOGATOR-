"""Покупка аккаунта Fortnite на lzt.market + удобные фильтры + авто-режим."""
import asyncio, base64, json, logging, math, os, time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
import requests
from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup
import store
import features

API = "https://prod-api.lzt.market"
API_ALT = "https://api.lzt.market"

DEFAULT_FILTERS = {
    "pickaxes": ["Leviathan Axe"],
    "dances": ["Take the L"],
    "change_email": "yes",
    "daybreak": 20,
    "max": 500,
    "min_skins": 10,
    "markup": 40,
    "node": 248,
    "day_spend_limit": 1500,
    "day_buys_limit": 2,
    "seller_day_limit": 1,
    "dry_run": 0,
}

# ---------- HTTP ----------
@dataclass
class Http:
    session: requests.Session = field(default_factory=requests.Session)
    timeout: int = 90
    retries: int = 3
    backoff: Tuple[float, ...] = (0.7, 2.0, 4.0)

    def __post_init__(self):
        self.session.headers["Authorization"] = (
            "Bearer " + "".join(os.environ["LZT_TOKEN"].split())
        )
        self.session.headers["User-Agent"] = "Mozilla/5.0 lzt-bot/2.0"

    def call(self, method: str, path: str, base: str = API, **kw) -> Dict[str, Any]:
        url = base + path
        last: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                r = self.session.request(method, url, timeout=self.timeout, **kw)
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(self.backoff[min(attempt, len(self.backoff) - 1)])
                    last = RuntimeError(f"{method} {url} -> {r.status_code}")
                    continue
                if r.status_code in (401, 403):
                    raise RuntimeError(f"{method} {url} -> {r.status_code} (токен?)")
                try:
                    data = r.json()
                except ValueError:
                    raise RuntimeError(f"{method} {url}: не JSON ({r.status_code})")
                if not r.ok or data.get("errors"):
                    raise RuntimeError(
                        f"{method} {url} ({r.status_code}): {data.get('errors')}"[:400]
                    )
                return data
            except requests.RequestException as e:
                last = e
                time.sleep(self.backoff[min(attempt, len(self.backoff) - 1)])
        raise RuntimeError(f"HTTP fail: {last}")

http = Http()
lock = asyncio.Lock()

# ---------- конфиг ----------
def _load_json(key: str, default: Any) -> Any:
    raw = store.settings().get(key, json.dumps(default))
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return default
    return raw

def filters() -> Dict[str, Any]:
    saved = _load_json("lzt_filters", {})
    return {**DEFAULT_FILTERS, **saved}

def save_filters(f: Dict[str, Any]) -> None:
    store.set_setting("lzt_filters", json.dumps(f))

def _ids() -> Dict[str, str]:
    return _load_json("cosmetic_ids", {})

def cosmetic(name: str) -> str:
    cache = _ids()
    if name in cache:
        return cache[name]
    r = requests.get("https://fortnite-api.com/v2/cosmetics/br/search",
                     params={"name": name}, timeout=30)
    r.raise_for_status()
    cid = r.json()["data"]["id"].lower()
    cache[name] = cid
    store.set_setting("cosmetic_ids", json.dumps(cache))
    return cid

# ---------- поиск ----------
def build_params(f: Dict[str, Any], page: int = 1) -> Dict[str, Any]:
    p: Dict[str, Any] = {
        "pmax": f["max"],
        "smin": f["min_skins"],
        "currency": "rub",
        "order_by": "price_to_up",
        "daybreak": f["daybreak"],
        "page": page,
    }
    if f["change_email"] in ("yes", "no"):
        p["change_email"] = f["change_email"]
    pick = [cosmetic(x) for x in f.get("pickaxes", []) if x]
    dance = [cosmetic(x) for x in f.get("dances", []) if x]
    if pick:
        p["pickaxe[]"] = pick
    if dance:
        p["dance[]"] = dance
    return p

def search(f: Dict[str, Any], page: int = 1) -> List[Dict[str, Any]]:
    errors: List[str] = []
    for base in (API, API_ALT):
        for path in ("/fortnite", "/epicgames"):
            try:
                data = http.call("GET", path, base=base, params=build_params(f, page))
                return data.get("items", []) or []
            except RuntimeError as e:
                msg = str(e)
                errors.append(msg)
                if "(404)" in msg:
                    continue
                if "(401)" in msg or "(403)" in msg:
                    raise
    raise RuntimeError("search fail:\n" + "\n".join(errors))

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

# ---------- дедуп по продавцу ----------
def today() -> str:
    return features.today()

def taken_today() -> Dict[str, int]:
    d = _load_json("auto_taken", {"date": "", "sellers": {}})
    if d.get("date") != today():
        return {}
    return d.get("sellers", {})

def mark_taken(seller: str) -> None:
    sellers = taken_today()
    sellers[seller] = sellers.get(seller, 0) + 1
    store.set_setting("auto_taken", json.dumps({"date": today(), "sellers": sellers}))

def deals() -> List[Tuple[Dict[str, Any], int, int]]:
    f = filters()
    sellers = taken_today()
    out: List[Tuple[Dict[str, Any], int, int]] = []
    for i in find(limit=20, pages=2):
        cost = math.ceil(float(i.get("price", 0)))
        if not cost:
            continue
        seller = str(i.get("seller_id") or i.get("seller") or "")
        if sellers.get(seller, 0) >= f["seller_day_limit"]:
            continue
        if store.settings().get(f"buy:{i['item_id']}"):
            continue
        sell = math.ceil(cost * (1 + f["markup"] / 100))
        out.append((i, cost, sell))
    return out[:10]

# ---------- покупка ----------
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
    if spent + price > f["day_spend_limit"]:
        raise RuntimeError(f"Лимит {f['day_spend_limit']} ₽: потрачено {spent:.0f}")
    if store.settings().get(f"buy:{item_id}"):
        raise RuntimeError("Этот аккаунт уже покупался")
    store.set_setting(key, str(spent + price))
    item = http.call("POST", f"/{item_id}/fast-buy", params={"price": price})["item"]
    store.set_setting(f"buy:{item_id}", secrets_line(item))
    seller = str(item.get("seller_id") or item.get("seller") or "")
    if seller:
        mark_taken(seller)
    return item

# ---------- лот ----------
def image(item_id: int) -> int:
    raw = base64.b64decode(http.call("GET", f"/{item_id}/image",
                                     params={"type": "skins"})["base64"])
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
        "раздел": str(f["node"]), "fields[type]": "Продажа",
        "название": f"Fortnite аккаунт, скинов: {skins}",
        "описание": (f"Аккаунт Fortnite с киркой {', '.join(f['pickaxes'])} и эмоцией "
                     f"{', '.join(f['dances'])}. Скинов: {skins}. "
                     "Данные для входа придут после оплаты."),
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
    return f"Лот отправлен на FunPay за {lot['цена']} ₽.{note}"

# ---------- авто-цикл ----------
async def auto_loop(say, create_lot) -> None:
    while True:
        await asyncio.sleep(600)
        try:
            f = await asyncio.to_thread(filters)
            settings = await asyncio.to_thread(store.settings)
            key = "autocount:" + today()
            count = int(settings.get(key, 0))
            if settings.get("auto") != "1" or count >= f["day_buys_limit"]:
                continue
            async with lock:
                dlist = await asyncio.to_thread(deals)
                if not dlist:
                    continue
                for i, cost, sell in dlist:
                    spent = float(settings.get("spent:" + today(), 0))
                    if spent + cost > f["day_spend_limit"]:
                        continue
                    if f.get("dry_run"):
                        await say(f"DRY: {i['item_id']} за {cost} ₽ → {sell} ₽")
                        break
                    await asyncio.to_thread(store.set_setting, key, str(count + 1))
                    item = await asyncio.to_thread(buy, int(i["item_id"]), cost)
                    result = await asyncio.to_thread(publish, item, cost, create_lot, sell)
                    await say(f"Автопокупка за {cost} ₽. {result}")
                    break
        except Exception as e:
            logging.exception("Автопокупка")
            await asyncio.to_thread(store.set_setting, "auto", "0")
            await say(f"Автопокупка выключена: {e}\nПроверьте lzt.market.")

# ---------- UI ----------
def btn(text: str, data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data)]
    ])

def fmt_filters(f: Dict[str, Any]) -> str:
    return (
        f"⚙️ Фильтры lzt:\n"
        f"Кирки: {', '.join(f['pickaxes']) or '—'}\n"
        f"Эмоции: {', '.join(f['dances']) or '—'}\n"
        f"Смена почты: {f['change_email']}\n"
        f"Отлёга: {f['daybreak']} дн.\n"
        f"Цена до: {f['max']} ₽\n"
        f"Скинов от: {f['min_skins']}\n"
        f"Наценка: {f['markup']}%\n"
        f"Раздел: {f['node']}\n"
        f"Лимит/день: {f['day_spend_limit']} ₽, покупок: {f['day_buys_limit']}\n"
        f"С продавца/день: {f['seller_day_limit']}\n"
        f"Dry-run: {'да' if f['dry_run'] else 'нет'}"
    )

def setup(dp, create_lot) -> None:
    @dp.message(Command("filters"))
    async def show_filters(m: Message):
        await m.answer(fmt_filters(await asyncio.to_thread(filters)))

    @dp.message(Command("pickaxe"))
    async def pickaxe(m: Message):
        parts = m.text.split()[1:]
        f = await asyncio.to_thread(filters)
        if not parts or parts[0] == "list":
            return await m.answer("Кирки: " + (", ".join(f["pickaxes"]) or "—"))
        op = parts[0].lower()
        name = " ".join(parts[1:]).strip()
        if op == "add" and name:
            if name not in f["pickaxes"]:
                f["pickaxes"].append(name)
        elif op == "remove" and name:
            f["pickaxes"] = [x for x in f["pickaxes"] if x.lower() != name.lower()]
        elif op == "clear":
            f["pickaxes"] = []
        elif op == "set":
            f["pickaxes"] = [name] if name else []
        else:
            return await m.answer("Формат: /pickaxe add|remove|set|clear|list [название]")
        await asyncio.to_thread(save_filters, f)
        await m.answer(fmt_filters(f))

    @dp.message(Command("dance"))
    async def dance(m: Message):
        parts = m.text.split()[1:]
        f = await asyncio.to_thread(filters)
        if not parts or parts[0] == "list":
            return await m.answer("Эмоции: " + (", ".join(f["dances"]) or "—"))
        op = parts[0].lower()
        name = " ".join(parts[1:]).strip()
        if op == "add" and name:
            if name not in f["dances"]:
                f["dances"].append(name)
        elif op == "remove" and name:
            f["dances"] = [x for x in f["dances"] if x.lower() != name.lower()]
        elif op == "clear":
            f["dances"] = []
        elif op == "set":
            f["dances"] = [name] if name else []
        else:
            return await m.answer("Формат: /dance add|remove|set|clear|list [название]")
        await asyncio.to_thread(save_filters, f)
        await m.answer(fmt_filters(f))

    @dp.message(Command("email"))
    async def email_mode(m: Message):
        parts = m.text.split()[1:]
        f = await asyncio.to_thread(filters)
        if parts and parts[0].lower() in ("yes", "no", "any"):
            f["change_email"] = parts[0].lower()
            await asyncio.to_thread(save_filters, f)
        await m.answer(f"Смена почты: {f['change_email']}\n/set yes | no | any")

    @dp.message(Command("daybreak"))
    async def daybreak(m: Message):
        parts = m.text.split()[1:]
        f = await asyncio.to_thread(filters)
        if parts and parts[0].isdigit():
            f["daybreak"] = int(parts[0])
            await asyncio.to_thread(save_filters, f)
        await m.answer(f"Отлёга: {f['daybreak']} дн.\n/daybreak N")

    @dp.message(Command("price"))
    async def price(m: Message):
        parts = m.text.split()[1:]
        f = await asyncio.to_thread(filters)
        if parts and parts[0].isdigit():
            f["max"] = int(parts[0])
            await asyncio.to_thread(save_filters, f)
        await m.answer(f"Цена до: {f['max']} ₽\n/price N")

    @dp.message(Command("skins"))
    async def skins(m: Message):
        parts = m.text.split()[1:]
        f = await asyncio.to_thread(filters)
        if parts and parts[0].isdigit():
            f["min_skins"] = int(parts[0])
            await asyncio.to_thread(save_filters, f)
        await m.answer(f"Скинов от: {f['min_skins']}\n/skins N")

    @dp.message(Command("markup"))
    async def markup(m: Message):
        parts = m.text.split()[1:]
        f = await asyncio.to_thread(filters)
        if parts and parts[0].isdigit():
            f["markup"] = int(parts[0])
            await asyncio.to_thread(save_filters, f)
        await m.answer(f"Наценка: {f['markup']}%\n/markup N")

    @dp.message(Command("node"))
    async def node(m: Message):
        parts = m.text.split()[1:]
        f = await asyncio.to_thread(filters)
        if parts and parts[0].isdigit():
            f["node"] = int(parts[0])
            await asyncio.to_thread(save_filters, f)
        await m.answer(f"Раздел FunPay: {f['node']}\n/node N")

    @dp.message(Command("limits"))
    async def limits(m: Message):
        parts = m.text.split()[1:]
        f = await asyncio.to_thread(filters)
        if len(parts) >= 3 and all(x.isdigit() for x in parts[:3]):
            f["day_spend_limit"], f["day_buys_limit"], f["seller_day_limit"] = map(int, parts[:3])
            await asyncio.to_thread(save_filters, f)
        await m.answer(
            f"Лимит/день: {f['day_spend_limit']} ₽\n"
            f"Покупок/день: {f['day_buys_limit']}\n"
            f"С продавца/день: {f['seller_day_limit']}\n"
            "/limits 1500 2 1"
        )

    @dp.message(Command("dry"))
    async def dry(m: Message):
        parts = m.text.split()[1:]
        f = await asyncio.to_thread(filters)
        if parts and parts[0].lower() in ("on", "off"):
            f["dry_run"] = 1 if parts[0].lower() == "on" else 0
            await asyncio.to_thread(save_filters, f)
        await m.answer(f"Dry-run: {'вкл' if f['dry_run'] else 'выкл'}\n/dry on | off")

    @dp.message(Command("reset_filters"))
    async def reset_filters(m: Message):
        await asyncio.to_thread(save_filters, DEFAULT_FILTERS)
        await m.answer("Фильтры сброшены.\n" + fmt_filters(DEFAULT_FILTERS))

    @dp.message(Command("deals"))
    async def best(m: Message):
        try:
            found = await asyncio.to_thread(deals)
        except Exception as e:
            return await m.answer(f"Ошибка: {e}")
        if not found:
            return await m.answer("Сейчас ничего нет.")
        for i, cost, sell in found[:5]:
            await m.answer(
                f"Покупка {cost} ₽ → продажа {sell} ₽\nhttps://lzt.market/{i['item_id']}",
                reply_markup=btn(f"Купить за {cost} ₽", f"ask:{i['item_id']}:{cost}"),
            )

    @dp.message(Command("find"))
    async def find_cmd(m: Message):
        try:
            items = await asyncio.to_thread(find, 10, 2)
        except Exception as e:
            return await m.answer(f"Ошибка lzt: {e}")
        if not items:
            return await m.answer("Ничего не найдено.")
        for i in items[:5]:
            price = math.ceil(float(i["price"]))
            await m.answer(
                f"Скинов: {i.get('fortnite_skin_count', '?')}, цена {price} ₽\n"
                f"https://lzt.market/{i['item_id']}",
                reply_markup=btn(f"Купить за {price} ₽", f"ask:{i['item_id']}:{price}"),
            )

    @dp.message(Command("auto"))
    async def toggle(m: Message):
        arg = m.text.split()[1:]
        if arg in (["on"], ["off"]):
            await asyncio.to_thread(store.set_setting, "auto", "1" if arg == ["on"] else "0")
        on = (await asyncio.to_thread(store.settings)).get("auto") == "1"
        await m.answer(f"Автопокупка {'ВКЛ' if on else 'выкл'}.\n/auto on | off")

    @dp.callback_query(F.data.startswith("ask:"))
    async def ask(c: CallbackQuery):
        await c.answer()
        data = c.data.replace("ask", "buy", 1)
        await c.message.edit_reply_markup(reply_markup=btn("Да, купить и выставить", data))

    @dp.callback_query(F.data.startswith("buy:"))
    async def purchase(c: CallbackQuery):
        await c.answer()
        await c.message.edit_reply_markup(reply_markup=None)
        _, item_id, price = c.data.split(":")
        async with lock:
            try:
                item = await asyncio.to_thread(buy, int(item_id), int(price))
                await c.message.answer("Куплено. Выставляю лот…")
                await c.message.answer(
                    await asyncio.to_thread(publish, item, int(price), create_lot)
                )
            except Exception as e:
                await c.message.answer(
                    f"Не получилось: {e}\nПроверьте покупки на lzt.market."
                )
