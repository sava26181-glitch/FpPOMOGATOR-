"""Покупка аккаунта Fortnite на lzt.market по вашему подтверждению и выставление лота."""
import asyncio, base64, json, logging, math, os
import requests
from aiogram import F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup
import store
import features

API = "https://prod-api.lzt.market"
ORIGINS = ["personal"]  # только личные аккаунты: брут, фишинг и стиллер не покупаются
DEFAULT = {"max": 500, "skins": 10, "markup": 40, "node": 248, "limit": 1500}
lock = asyncio.Lock()

def cfg():
    return {**DEFAULT, **json.loads(store.settings().get("autobuy", "{}"))}

def lzt(method, path, **kw):
    r = requests.request(method, kw.pop("base", API) + path, timeout=90,
                         headers={"Authorization": "Bearer " + "".join(os.environ["LZT_TOKEN"].split())}, **kw)
    try:
        data = r.json()
    except ValueError:
        raise RuntimeError(f"{method} {r.url.split('?')[0]}: ответ {r.status_code}, не JSON")
    if not r.ok or data.get("errors"):
        raise RuntimeError(f"{method} {r.url.split('?')[0]} ({r.status_code}): {data.get('errors')}"[:400])
    return data

WANTED = {"pickaxe[]": "Leviathan Axe", "dance[]": "Take the L"}
_ids = {}

def cosmetic(name):
    """ID предмета Fortnite по названию (fortnite-api.com)."""
    if name not in _ids:
        r = requests.get("https://fortnite-api.com/v2/cosmetics/br/search", params={"name": name}, timeout=30)
        r.raise_for_status()  # без ID не ищем: иначе фильтр пропадёт
        _ids[name] = r.json()["data"]["id"].lower()
    return _ids[name]

def search(params):
    """Пробует известные адреса поиска: при 404 берёт следующий."""
    errors = []
    for base in (API, "https://api.lzt.market"):
        for path in ("/fortnite", "/epicgames"):
            try:
                return lzt("GET", path, base=base, params=params)
            except (RuntimeError, requests.RequestException) as e:
                errors.append(str(e))
                if "(404)" not in str(e) and not isinstance(e, requests.RequestException):
                    raise
    raise RuntimeError("\n".join(errors))

def find():
    c = cfg()
    items = search({"pmax": c["max"], "smin": c["skins"], "currency": "rub",
                                            "origin[]": ORIGINS, "order_by": "price_to_up",
                                            "change_email": "yes", "daybreak": 20,
                                            **{k: [cosmetic(v)] for k, v in WANTED.items()}}).get("items", [])
    return [i for i in items if i.get("item_origin") in ORIGINS][:5]

def image(item_id):
    """Картинка инвентаря с lzt, загруженная на FunPay. Возвращает id файла."""
    raw = base64.b64decode(lzt("GET", f"/{item_id}/image", params={"type": "skins"})["base64"])
    acc = features.account()
    r = acc.http.post("https://funpay.com/file/addOfferImage", timeout=60, data={"file_id": "0"},
                      headers={"x-requested-with": "XMLHttpRequest"},
                      files={"file": ("skins.png", raw, "image/png")})
    r.raise_for_status()
    return r.json()["fileId"]

def deals():
    """Подходящие под критерии аккаунты: самые дешёвые первыми."""
    c, result = cfg(), []
    for i in find():
        cost = math.ceil(i["price"])
        if not store.settings().get(f"buy:{i['item_id']}"):
            result.append((i, cost, math.ceil(cost * (1 + c["markup"] / 100))))
    return result

async def auto_loop(say, create_lot):
    """Покупает лучший вариант сам: не больше 2 в день и в пределах лимита."""
    while True:
        await asyncio.sleep(600)
        try:
            settings = await asyncio.to_thread(store.settings)
            key = "autocount:" + features.today()
            count = int(settings.get(key, 0))
            if settings.get("auto") != "1" or count >= 2:
                continue
            async with lock:
                for i, cost, sell in await asyncio.to_thread(deals):
                    if float(settings.get("spent:" + features.today(), 0)) + cost > cfg()["limit"]:
                        continue
                    await asyncio.to_thread(store.set_setting, key, str(count + 1))
                    item = await asyncio.to_thread(buy, i["item_id"], cost)
                    result = await asyncio.to_thread(publish, item, cost, create_lot, sell)
                    await say(f"Автопокупка за {cost} ₽. {result}")
                    break
        except Exception as e:
            logging.exception("Автопокупка")
            await asyncio.to_thread(store.set_setting, "auto", "0")
            await say(f"Автопокупка выключена из-за ошибки: {e}\nПроверьте покупки на lzt.market.")

def secrets_line(item):
    login = item.get("loginData") or {}
    mail = item.get("emailLoginData") or {}
    if not login.get("login") or not login.get("password"):
        raise RuntimeError("lzt не вернул данные входа, проверьте покупку на сайте")
    line = f"Логин: {login['login']} Пароль: {login['password']}"
    if mail.get("login"):
        line += f" Почта: {mail['login']} Пароль почты: {mail.get('password', '')}"
    return line

def buy(item_id, price):
    c = cfg()
    key = "spent:" + features.today()
    spent = float(store.settings().get(key, 0))
    if spent + price > c["limit"]:
        raise RuntimeError(f"Дневной лимит {c['limit']} ₽: уже потрачено {spent:.0f} ₽")
    if store.settings().get(f"buy:{item_id}"):
        raise RuntimeError("Этот аккаунт уже покупался")
    store.set_setting(key, str(spent + price))  # резерв до покупки
    item = lzt("POST", f"/{item_id}/fast-buy", params={"price": price})["item"]
    store.set_setting(f"buy:{item_id}", secrets_line(item))  # данные не потеряются
    return item

def publish(item, price, create_lot, sell=None):
    c = cfg()
    skins = item.get("fortnite_skin_count", "?")
    lot = {"раздел": str(c["node"]), "fields[type]": "Продажа",
           "название": f"Fortnite аккаунт, скинов: {skins}",
           "описание": f"Аккаунт Fortnite с киркой Левиафан и эмоцией Take the L. Скинов: {skins}. Данные для входа придут после оплаты.",
           "цена": str(sell or math.ceil(price * (1 + c["markup"] / 100))), "количество": "1",
           "товары": store.settings()[f"buy:{item['item_id']}"]}
    note = ""
    try:
        lot["fields[images]"] = str(image(item["item_id"]))
    except Exception as e:
        note = f" Без картинки: {e}"
    create_lot(lot)
    return f"Лот отправлен на FunPay за {lot['цена']} ₽.{note}"

def button(text, data):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=data)]])

def setup(dp, create_lot):
    @dp.message(Command("buycfg"))
    async def configure(m: Message):
        try:
            values = [int(x) for x in m.text.split()[1:]]
            if values:
                assert len(values) == 5 and min(values) >= 0
                await asyncio.to_thread(store.set_setting, "autobuy", json.dumps(dict(zip(DEFAULT, values))))
        except (ValueError, AssertionError):
            return await m.answer("Нужно 5 чисел: цена_до мин_скинов наценка% раздел лимит_в_день")
        c = await asyncio.to_thread(cfg)
        await m.answer(f"Цена до {c['max']} ₽, скинов от {c['skins']}, наценка {c['markup']}%, "
                       f"раздел {c['node']}, лимит {c['limit']} ₽ в день\nИзменить: /buycfg 500 10 40 248 1500")

    @dp.message(Command("deals"))
    async def best(m: Message):
        try:
            found = await asyncio.to_thread(deals)
        except Exception as e:
            return await m.answer(f"Ошибка: {e}")
        if not found:
            return await m.answer("По вашим критериям сейчас ничего нет.")
        for i, cost, sell in found[:3]:
            await m.answer(f"Покупка {cost} ₽ → продажа {sell} ₽\nhttps://lzt.market/{i['item_id']}",
                           reply_markup=button(f"Купить за {cost} ₽", f"ask:{i['item_id']}:{cost}"))

    @dp.message(Command("auto"))
    async def toggle(m: Message):
        arg = m.text.split()[1:]
        if arg in (["on"], ["off"]):
            await asyncio.to_thread(store.set_setting, "auto", "1" if arg == ["on"] else "0")
        on = (await asyncio.to_thread(store.settings)).get("auto") == "1"
        await m.answer(f"Автопокупка {'ВКЛЮЧЕНА' if on else 'выключена'}. /auto on или /auto off")

    @dp.message(Command("find"))
    async def search(m: Message):
        try:
            items = await asyncio.to_thread(find)
        except Exception as e:
            return await m.answer(f"Ошибка lzt: {e}")
        if not items:
            return await m.answer("Ничего не найдено. Измените /buycfg")
        for i in items:
            price = math.ceil(i["price"])
            await m.answer(f"Скинов: {i.get('fortnite_skin_count', '?')}, цена {price} ₽\n"
                           f"https://lzt.market/{i['item_id']}",
                           reply_markup=button(f"Купить за {price} ₽", f"ask:{i['item_id']}:{price}"))

    @dp.callback_query(F.data.startswith("ask:"))
    async def ask(c: CallbackQuery):
        await c.answer()
        data = c.data.replace("ask", "buy", 1)
        await c.message.edit_reply_markup(reply_markup=button("Да, купить и выставить", data))

    @dp.callback_query(F.data.startswith("buy:"))
    async def purchase(c: CallbackQuery):
        await c.answer()
        await c.message.edit_reply_markup(reply_markup=None)
        _, item_id, price = c.data.split(":")
        async with lock:
            try:
                item = await asyncio.to_thread(buy, int(item_id), int(price))
                await c.message.answer("Куплено. Выставляю лот…")
                await c.message.answer(await asyncio.to_thread(publish, item, int(price), create_lot))
            except Exception as e:
                await c.message.answer(f"Не получилось: {e}\nПроверьте покупки на lzt.market, "
                                       "прежде чем пробовать снова.")
