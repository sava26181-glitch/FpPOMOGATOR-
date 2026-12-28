"""LZT Market: поиск, покупка Fortnite-аккаунтов и лот на FunPay."""
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import base64
import io
import json
import logging
import os
import re
import tempfile
import time
from datetime import date, datetime, timedelta, timezone

from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import requests
from PIL import Image
from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import checker
import features
import store
import letters2
from purchase_validation import mail_problem

log = logging.getLogger("autobuy")
BASES = ("https://api.lzt.market",)  # официальный API host из документации
OWNER = int(os.environ["OWNER_ID"])  # ваш Telegram ID: только он может тратить деньги
DEFAULTS = {"pickaxes": [], "dances": [], "email": "yes", "days": 30, "max": 500,
            "skins": 1, "markup": 40, "node": "248", "spend": 1000, "buys": 2,
            "seller": 1, "dry": 1, "extra": {}, "link": ""}

_buy_lock = asyncio.Lock()
_publish_lock = asyncio.Lock()
_create_lot = None
_send = None
_shown = set()  # что авто-режим уже показал в dry-run
_background_tasks = set()  # удерживаем фоновые покупки до завершения


class LZTError(Exception):
    refused = False  # True: LZT сам отказал, операция точно не выполнена


# ---------- хранилище ----------
def load(key, default):
    data = store.settings() if callable(store.settings) else store.settings
    value = data.get(key)
    if value is None:
        return default
    return json.loads(value) if isinstance(value, str) else value


def save(key, value):
    store.set_setting(key, json.dumps(value, ensure_ascii=False))


def filters():
    return {**DEFAULTS, **load("lzt_filters", {})}


def today():
    # Render обычно работает в UTC; отчёты проекта ведутся по UTC+5.
    current_day = datetime.now(timezone(timedelta(hours=5))).date().isoformat()
    s = load("lzt_day", {})
    if s.get("date") != current_day:
        s = {"date": current_day, "spent": 0, "buys": 0, "sellers": {}}
    return s


# ---------- API ----------
def api(method, path, retry=True, **kw):
    """Вызов официального LZT API с конечными таймаутами и безопасными retry.

    retry_request повторяется тем же HTTP-запросом (как требует документация),
    но не более 100 раз. Обычные сетевые/429/5xx ошибки имеют отдельный
    небольшой лимит. Тела запросов и заголовки авторизации в логи не попадают.
    """
    token = os.environ.get("LZT_TOKEN", "").strip()
    if not token:
        raise LZTError("Не задан LZT_TOKEN")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    max_retry_request = min(100, max(1, int(os.getenv("LZT_RETRY_REQUEST_ATTEMPTS", "100"))))
    transient_attempts = 4 if retry else 1
    retry_request_count = 0
    transient_count = 0
    last = "нет ответа"
    base = BASES[0]

    while True:
        try:
            response = requests.request(method, base + path, headers=headers,
                                        timeout=(5, 25), **kw)
        except requests.RequestException as exc:
            last = f"сетевая ошибка {type(exc).__name__}"
            transient_count += 1
            if transient_count >= transient_attempts:
                raise LZTError(last) from exc
            time.sleep(min(2 ** (transient_count - 1), 5))
            continue

        try:
            payload = response.json()
        except ValueError as exc:
            raise LZTError(f"LZT вернул не JSON (HTTP {response.status_code})") from exc
        if not isinstance(payload, dict):
            raise LZTError(f"LZT вернул неожиданный формат JSON (HTTP {response.status_code})")

        errors = payload.get("errors")
        error_text = " ".join(map(str, errors)) if isinstance(errors, (list, tuple)) else str(errors or "")
        if response.ok and not errors:
            return payload

        last = f"HTTP {response.status_code}: {error_text or 'ошибка API'}"
        if "retry_request" in error_text.lower():
            retry_request_count += 1
            if retry_request_count >= max_retry_request:
                raise LZTError(f"LZT не завершил проверку после {retry_request_count} повторов")
            # Не меняем параметры: документация требует повторить тот же запрос.
            time.sleep(min(0.5 + retry_request_count * 0.1, 2.0))
            continue

        if response.status_code == 401:
            raise LZTError("LZT: неверный или просроченный API Token (HTTP 401)")
        refused = response.status_code in (400, 403, 404)
        if refused or response.status_code < 500 and response.status_code != 429:
            error = LZTError(last)
            error.refused = refused
            raise error

        transient_count += 1
        if transient_count >= transient_attempts:
            error = LZTError(last)
            error.refused = False
            raise error
        time.sleep(min(2 ** (transient_count - 1), 5))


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
    return cache[key].removeprefix("eid_")  # LZT ждёт эмоции без префикса


def safe(item):
    """Все происхождения допускаются."""
    return True


def link_params(link):
    """Фильтры из ссылки сайта: названия параметров совпадают с API."""
    skip = ("currency", "page")
    params = [p for p in parse_qsl(urlsplit(link.strip()).query) if p[0] not in skip]
    if not params:
        raise LZTError("В ссылке нет фильтров. Настройте их на lzt.market и скопируйте адрес целиком.")
    return params + [("currency", "rub")]


def build_params(f):
    """Фильтры из ссылки, поверх них то, что заполнено в полях ниже."""
    params = link_params(f["link"]) if f["link"] else [
        ("currency", "rub"), ("order_by", "price_to_up")]
    # Не берём объявления без передаваемых данных почты. Это фильтр наличия
    # email_login_data в карточке LZT, а не гарантия фактического входа в ящик.
    mine = {"pmax": f["max"], "smin": f["skins"], "daybreak": f["days"],
            "change_email": f["email"] if f["email"] != "any" else "",
            "email_login_data": "true"}
    mine = {k: v for k, v in mine.items() if v}
    params = [p for p in params if p[0] not in mine] + list(mine.items())
    for key, kind, param in (("pickaxes", "pickaxe", "pickaxe[]"), ("dances", "emote", "dance[]")):
        for name in f[key]:
            pair = (param, cosmetic_id(name, kind))
            if pair not in params:
                params.append(pair)
    return params


def collages(item_id):
    """Ваши коллажи из checker.py, сжатые в JPEG."""
    with tempfile.TemporaryDirectory() as tmp:
        result = []
        paths = checker.run(f"https://lzt.market/{item_id}/", tmp)
        for path in paths:
            picture = Image.open(Path(path)).convert("RGB")
            picture.thumbnail((2000, 4000))
            buf = io.BytesIO()
            picture.save(buf, "JPEG", quality=85)
            result.append(buf.getvalue())
        if "pickaxes" not in {Path(p).stem for p in paths}:
            try:  # своего коллажа кирок нет: берём картинку LZT
                data = api("GET", f"/{item_id}/image", retry=False, params={"type": "pickaxes"})
                result.append(base64.b64decode(data["base64"].split(",")[-1]))
            except Exception:
                log.warning("нет кирок для %s", item_id, exc_info=True)
        return result


def images(item_id):
    """Получает изображения быстро; тяжёлые коллажи включаются отдельно.

    checker.run может скачивать сотни иконок по 30 секунд каждая. Поэтому
    в торговом потоке он выключен по умолчанию и не должен задерживать лот.
    """
    if os.getenv("LZT_ENABLE_COLLAGES", "0").lower() in ("1", "true", "yes"):
        try:
            return collages(item_id)
        except Exception:
            log.warning("коллажи не получились для %s; использую изображения LZT", item_id,
                        exc_info=True)
    result = []
    for kind in ("skins", "pickaxes"):
        try:
            data = api("GET", f"/{item_id}/image", retry=False, params={"type": kind})
            encoded = data.get("base64")
            if encoded:
                result.append(base64.b64decode(encoded.split(",")[-1]))
        except Exception:
            log.warning("нет картинки %s для %s", kind, item_id)
    return result


def upload_images(pictures):
    """Загружает картинки на FunPay и возвращает их номера для лота."""
    acc, ids = features.account(), []
    for n, picture in enumerate(pictures[:3]):
        kind, ext = ("png", "png") if picture.startswith(b"\x89PNG") else ("jpeg", "jpg")
        try:
            r = acc.http.post(
                "https://funpay.com/file/addOfferImage", timeout=18,
                headers={"x-requested-with": "XMLHttpRequest", "x-csrf-token": acc.csrf},
                files={"file": (f"{n}.{ext}", picture, f"image/{kind}")},
                data={"file_id": "0"})
            ids.append(str(r.json()["fileId"]))
        except Exception:
            log.warning("FunPay не принял картинку %s", n, exc_info=True)
    return ids


def diagnose(f):
    """Добавляет фильтры по одному и показывает, на каком пропадают аккаунты."""
    if f["link"]:
        params = build_params(f)
        found = api("GET", "/epicgames", params=params).get("items", [])
        counts = {}
        for i in found:
            origin = i.get("item_origin", "?")
            if origin == "resale":
                origin = f"resale из {i.get('resale_item_origin') or 'неизвестно'}"
            counts[origin] = counts.get(origin, 0) + 1
        rows = [f"{k}: {v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])]
        if not found:
            return "По ссылке ничего нет."
        return f"По ссылке найдено {len(found)}.\n" + "\n".join(rows)
    steps = [("цена", [("currency", "rub"), ("pmax", f["max"])]),
             ("скины", [("smin", f["skins"])])]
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
        time.sleep(3)  # лимит поиска LZT
    return "Сколько аккаунтов остаётся:\n" + "\n".join(lines)


def search(f):
    params, result = build_params(f), []
    max_pages = min(3, max(1, int(os.getenv("LZT_SEARCH_PAGES", "3"))))
    for page in range(1, max_pages + 1):
        data = api("GET", "/epicgames", params=params + [("page", page)])
        result += [i for i in data.get("items", []) if safe(i)]
        if len(result) >= 40 or not data.get("hasNextPage"):
            break
        time.sleep(3)  # лимит поиска LZT
    return result


def price_of(item):
    return float(item.get("rub_price") or item["price"])


def check_limits(item, f):
    s = today()
    seller = str((item.get("seller") or {}).get("user_id"))
    price = price_of(item)
    if not safe(item):
        return "происхождение не подходит"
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


# ---------- покупка ----------
def buy_body(item):
    body = {"price": item["price"]}
    wallet = load("lzt_balance_id", 0)
    if wallet:
        body["balance_id"] = wallet  # с какого баланса LZT списывать
    return body


async def wallet_cmd(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg.isdigit():
        save("lzt_balance_id", int(arg))
        return await m.answer(f"Баланс для покупок: {arg}" if int(arg) else "Баланс для покупок: по умолчанию")
    try:
        data = await asyncio.to_thread(api, "GET", "/balance/exchange")
    except Exception as e:
        return await m.answer(f"Не смог получить балансы: {e}"[:4000])
    data.pop("system_info", None)
    await m.answer((f"Сейчас выбран: {load('lzt_balance_id', 0) or 'по умолчанию'}\n"
                    "Выбрать: /wallet ID (0: по умолчанию)\n\n"
                    + json.dumps(data, ensure_ascii=False, indent=1))[:4000], parse_mode=None)


def preflight_item(item_id, expected_price):
    """Run the non-purchasing validation sequence before confirm-buy."""
    from lzt_purchase import preflight_item as _preflight
    return _preflight(item_id, expected_price, api, price_of)


def start_buy(item_id):
    """Запускает покупку в фоне, чтобы Mini App не держал HTTP-запрос открытым."""
    task = asyncio.create_task(buy(item_id), name=f"lzt-buy-{item_id}")
    _background_tasks.add(task)
    def _finished(done):
        _background_tasks.discard(done)
        try:
            done.result()
        except Exception:
            log.exception("background purchase failed for %s", item_id)
    task.add_done_callback(_finished)
    return task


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
            count = len(await asyncio.to_thread(images, item_id))
            return await _send(f"DRY-RUN: купил бы {item_id} за {price:.0f} ₽, выставил бы за {sell} ₽. "
                               f"Картинок получено: {count}")

        # Сначала резервируем лимит: при обрыве связи деньги могли списаться.
        s = today()
        seller = str((item.get("seller") or {}).get("user_id"))
        s["spent"] += price
        s["buys"] += 1
        s["sellers"][seller] = s["sellers"].get(seller, 0) + 1
        save("lzt_day", s)
        save("lzt_bought", load("lzt_bought", []) + [str(item_id)])
        checked = False
        try:
            # Только последовательная проверка, затем отдельное подтверждение покупки.
            # Fast Buy намеренно не используется. При любой неопределённости — стоп.
            item = await asyncio.to_thread(preflight_item, item_id, price)
            checked = True
            res = await asyncio.to_thread(api, "POST", f"/{item_id}/confirm-buy",
                                          retry=False, json=buy_body(item))
        except Exception as e:
            if not checked or getattr(e, "refused", False):
                # деньги не списаны: возвращаем лимит, но этот лот больше не берём (он в lzt_bought)
                s = today()
                s["spent"] = max(0, s["spent"] - price)
                s["buys"] = max(0, s["buys"] - 1)
                s["sellers"][seller] = max(0, s["sellers"].get(seller, 0) - 1)
                save("lzt_day", s)
                if "недостаточно средств" in str(e):
                    # это не проблема лота: вернём его в очередь и выключим авто, чтобы не спамить
                    save("lzt_bought", [x for x in load("lzt_bought", []) if x != str(item_id)])
                    save("lzt_auto", False)
                    await _send(f"На LZT не хватает денег для покупки {item_id} ({price:.0f} ₽). "
                                "Авто-режим выключен. Проверьте баланс и включите снова: /auto on")
                    return False
                await _send(f"LZT отклонил покупку {item_id}, лимит не потрачен: {e}")
                return False
            return await _send(f"Покупка {item_id} не подтверждена: {e}\n"
                         "Проверьте заказы на LZT вручную, повторно не покупаю.")

        bought = res.get("item") or {}
        if not bought.get("loginData"):  # данных нет в ответе: берём из карточки аккаунта
            try:
                bought = (await asyncio.to_thread(api, "GET", f"/{item_id}")).get("item") or bought
            except Exception:
                log.exception("item after buy")
        # формат: логинEpic:пароль:почта:парольПочты
        secret = (f"{secret_text(bought.get('loginData'))}:"
                  f"{secret_text(bought.get('emailLoginData'))}")
        record = {
            "id": item_id, "buy": price, "sell": sell, "date": str(date.today()),
            "skins": bought.get("epicgames_fortnite_skin_count")
            or item.get("epicgames_fortnite_skin_count", "?"),
            "items": ", ".join(f["pickaxes"] + f["dances"]),
            "secret": secret, "listed": False, "sold": False,
            # поиск LZT уже отфильтрован по f["email"]; без смены пишем только если почту выдали
            "mail": "change" if f["email"] == "yes" else "full" if bought.get("emailLoginData") else "",
        }
        save("lzt_deals", load("lzt_deals", [])[-99:] + [record])
        await _send(f"Куплен {item_id} за {price:.0f} ₽\n{secret}")
        await _send(f"Покупка {item_id} сохранена. Проверяю доступ к почте перед публикацией…")
        try:
            problem = await asyncio.wait_for(asyncio.to_thread(mail_problem, secret), timeout=24)
        except asyncio.TimeoutError:
            problem = "проверка Letters 2 превысила лимит 24 секунды"
        if problem:
            button = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="Всё равно выставить", callback_data=f"lztr:{item_id}")]])
            return await _send(f"Почта аккаунта {item_id} не открылась, лот не выставляю: {problem}\n"
                               "Проверьте почту на LZT и, если она невалидна, откройте жалобу.",
                               reply_markup=button)
        await publish(item_id)


def update_deal(item_id, **changes):
    deals = load("lzt_deals", [])
    for d in deals:
        if str(d["id"]) == str(item_id):
            d.update(changes)
    save("lzt_deals", deals)


DESCRIPTION_RU = """🎮 Аккаунты Fortnite — скины, кирки, эмоции.

🛡️ Гарантия по сделке
⚡ Быстрая выдача
📩 Почта привязана

📦 Купить: выбрал → оплатил → получил данные → проверил.

⚠️ Важно:
🎥 Видео с оплаты до входа — для споров
🔍 Проверяй сразу
🔐 Данные не передавай
📌 Передача аккаунта может нарушать правила Epic Games

🔑 Формат: логин:пароль:почта:пароль почты. Код с почты — !код"""

DESCRIPTION_EN = """🎮 Fortnite accounts — skins, pickaxes, emotes.

🛡️ Warranty per deal
⚡ Fast delivery
📩 Email linked

📦 Buy: pick → pay → get details → check.

⚠️ Important:
🎥 Video from payment to login — for disputes
🔍 Check right away
🔐 Don't share details
📌 Account transfer may break Epic Games rules

🔑 Format: login:password:email:email password. Email code — !code"""


EMOJI = ["☂️", "🔥", "💎", "⭐", "👑", "⚡", "🎯", "🚀", "🍀", "🎮"]


def emoji(tag):
    """Свой значок у каждого лота: по очереди по номеру метки."""
    return EMOJI[int(re.sub(r"\D", "", tag) or 0) % len(EMOJI)]


MAIL = {"change": ("СМЕНА ПОЧТЫ", "EMAIL CHANGE"), "full": ("ФУЛЛ ПОЧТА", "FULL EMAIL")}
PHRASES = [("ТОП АККАУНТ", "TOP ACCOUNT"), ("ОТЛИЧНЫЙ ВЫБОР", "GREAT CHOICE"),
           ("ХОРОШИЙ СТАРТ", "GREAT START")]


def title(d, names, tag, lang=0):
    """Значок, фраза для небольших аккаунтов, редкое, почта, значок и метка."""
    red = {row.split("|")[0] for row in checker.TOP}
    groups = (checker.ESPORT_LABEL, "ESPORTS SKINS")
    labels = [n for n in names if n in groups]
    top = [n for n in names if n in red]
    gold = [n for n in names if n not in red and n not in labels]
    names = gold[:3] + labels + top[:1] + gold[3:] + top[1:]
    skins = str(d.get("skins", ""))
    chosen = []
    if not names or (skins.isdigit() and int(skins) < 20):
        chosen.append(PHRASES[int(re.sub(r"\D", "", tag) or 0) % len(PHRASES)][lang])
    mail = [MAIL[d["mail"]][lang]] if d.get("mail") in MAIL else []
    for name in names:
        if len(", ".join(chosen + [name.upper()] + mail)) <= 70:
            chosen.append(name.upper())
    return f"{emoji(tag)}{', '.join(chosen + mail)}{emoji(tag)} {tag}"


def lot_data(d, f):
    skins = d.get("skins", "?")
    tag = d.get("tag") or f"[L{d['id']}]"
    return {
        "раздел": str(f["node"]),
        "название": title(d, d.get("gold", []), tag),
        "название_en": title(d, [n for n in ("ESPORTS SKINS" if n == checker.ESPORT_LABEL else n
                                             for n in d.get("gold", [])) if n.isascii()], tag, 1),
        "описание": DESCRIPTION_RU, "описание_en": DESCRIPTION_EN,
        "цена": str(d["sell"]), "количество": "1",
        # FunPay считает каждую строку отдельным товаром, поэтому всё в одну
        "товары": " | ".join(d["secret"].splitlines()),
        # обязательные поля раздела 248 (Fortnite); /lotfield их переопределяет
        **({"server_id": "1220", "fields[type]": "Продажа", "fields[skin]": str(skins)}
           if str(f["node"]) == "248" else {}),
        **f["extra"],
    }


async def publish(item_id):
    """Создаёт лот по сохранённой сделке. Можно повторять, пока не выйдет."""
    async with _publish_lock:
        f = filters()
        d = next((x for x in load("lzt_deals", []) if str(x["id"]) == str(item_id)), None)
        if not d or not d.get("secret"):
            return await _send(f"Нет сохранённых данных по сделке {item_id}")
        if d.get("listed"):
            return await _send(f"Лот по {item_id} уже выставлен")
        retry = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Выставить ещё раз", callback_data=f"lztr:{item_id}")]])
        if not f["node"]:
            return await _send("Не задан раздел FunPay", reply_markup=retry)
        try:
            await _send(f"Готовлю публикацию лота {item_id}…")
            # Изображения необязательны: таймаут не должен блокировать продажу.
            try:
                pictures = await asyncio.wait_for(asyncio.to_thread(images, item_id), timeout=42)
            except asyncio.TimeoutError:
                log.warning("image preparation timed out for %s; publishing without images", item_id)
                pictures = []
            except Exception:
                log.warning("image preparation failed for %s; publishing without images", item_id,
                            exc_info=True)
                pictures = []
            if not d.get("tag"):  # короткая метка: по ней находим продажу
                number = load("lzt_tag", 0) + 1
                save("lzt_tag", number)
                d["tag"] = f"#{number}"
                update_deal(item_id, tag=d["tag"])
            d["gold"] = checker.LAST.get(str(item_id), [])
            lot = lot_data(d, f)
            try:
                ids = await asyncio.wait_for(asyncio.to_thread(upload_images, pictures), timeout=38) if pictures else []
            except (Exception, asyncio.TimeoutError):
                log.warning("image upload failed/timed out for %s; publishing without images", item_id,
                            exc_info=True)
                ids = []
            if ids:
                lot["fields[images]"] = ",".join(ids)
            # Создание лота — критический шаг; HTTP внутри create_lot ограничен 20 сек.
            await asyncio.wait_for(asyncio.to_thread(_create_lot, lot), timeout=68)
        except Exception as e:
            log.exception("create_lot")
            return await _send(f"Не смог выставить лот: {e}"[:4000], reply_markup=retry)
        update_deal(item_id, listed=True)
        await _send(f"Лот отправлен: {d['sell']} ₽, картинок {len(ids)} из {len(pictures)}. Проверьте его.")


def check_sales():
    """Сверяет оплаченные заказы с меткой сделки и сохраняет покупателя/почтовый ID."""
    deals, news, acc = load("lzt_deals", []), [], features.account()
    dirty = False
    by_tag = {d.get("tag") or f"[L{d['id']}]": d for d in deals}
    for row in acc.page("/orders/trade").select("a.tc-item"):
        desc = getattr(row.select_one(".order-desc"), "text", "")
        d = next((v for tag, v in by_tag.items()
                  if re.search(re.escape(tag) + r"(?!\d)", desc)), None)
        if not d:
            continue
        mailbox_id = letters2.mailbox_id_from_description(desc)
        if mailbox_id and d.get("mailbox_id") != mailbox_id:
            d["mailbox_id"] = mailbox_id
            dirty = True
        buyer_node = row.select_one(".media-user-name")
        if not buyer_node:
            continue
        buyer = buyer_node.text.strip()
        try:
            chat_id = str(acc.get_chat_by_name(buyer).id)
        except (KeyError, AttributeError):
            log.warning("Не удалось сопоставить чат FunPay с заказом %s", d.get("id"))
            continue
        if d.get("chat") != chat_id or d.get("buyer") != buyer:
            d.update(chat=chat_id, buyer=buyer)
            dirty = True
        classes = row.get("class", [])
        status = "refunded" if "warning" in classes else "paid" if "info" in classes else "closed"
        if d.get("status") == status:
            continue
        d.update(status=status, listed=True, sold=status == "closed",
                 paid_at=d.get("paid_at") or time.time())
        dirty = True
        gain = d["sell"] - d["buy"]
        news.append({"paid": f"Продан аккаунт {d['id']}, покупатель {buyer}. Ждём подтверждения.",
                     "closed": f"Сделка {d['id']} закрыта, прибыль {gain:.0f} ₽",
                     "refunded": f"Возврат по аккаунту {d['id']}"}[status])
    if dirty:
        save("lzt_deals", deals)
    return news


def letter_code(letters):
    """Свежий 6-значный код из писем Epic. Без даты письму не верим: код мог устареть."""
    for letter in sorted(letters, key=lambda x: float(x.get("date") or 0), reverse=True):
        if time.time() - float(letter.get("date") or 0) > 900:
            continue
        if "epicgames" not in json.dumps(letter, ensure_ascii=False).lower():
            continue
        for key in ("subject", "textPlain", "textHtml"):
            text = re.sub(r"(?s)<(style|head)[^>]*>.*?</\1>|<[^>]+>", " ", str(letter.get(key) or ""))
            found = re.search(r"(?<![\w#])\d{6}(?!\w)", text)
            if found:
                return found[0]
    return None


def lzt_get(base, path, params=None):
    for _ in range(10):
        r = requests.get(base + path, params=params, timeout=100, headers={
            "Authorization": f"Bearer {os.environ['LZT_TOKEN'].strip()}", "Accept": "application/json"})
        try:
            data = r.json()
        except ValueError:
            data = {}
        if "retry_request" not in str(data.get("errors")):
            break
        time.sleep(3)  # LZT просит повторить тот же запрос
    if not r.ok or data.get("errors"):
        detail = data.get("errors") or (r.text[:250] if not data else "неизвестная ошибка")
        raise RuntimeError(f"{r.status_code}: {detail}")
    return data


_code_report = {}  # что ответил LZT в последний раз (без паролей и текста писем)


def letters_info(letters):
    """Описание писем для отладки: только названия полей и возраст."""
    rows = []
    for x in letters[:3]:
        age = (time.time() - float(x.get("date") or 0)) / 60
        epic = "epicgames" in json.dumps(x, ensure_ascii=False).lower()
        rows.append(f"поля {sorted(x)}, возраст {age:.0f} мин, Epic: {'да' if epic else 'нет'}")
    return f"писем {len(letters)}; " + "; ".join(rows)


def email_code(item_id):
    """Получает только свежий Epic-код с почты, привязанной к описанию купленного лота."""
    deal = next((d for d in load("lzt_deals", []) if str(d.get("id")) == str(item_id)), None)
    if not deal:
        raise letters2.Letters2Error("Заказ не найден")
    mailbox_id = deal.get("mailbox_id")
    if not mailbox_id:
        raise letters2.Letters2Error("В описании оплаченного лота не найден ID почты (#N)")
    since = float(deal.get("paid_at") or time.time()) - 60
    return letters2.find_code(mailbox_id, since=since)


_code_busy = set()  # чаты, где код уже ищется


async def wait_code(item_id):
    """Ищет код до 15 минут: письмо приходит не сразу, а LZT иногда тормозит."""
    started, error, reported = time.time(), None, False
    _code_report.clear()
    while True:
        try:
            code = await asyncio.to_thread(email_code, item_id)
            error = None
            if code:
                return code, None
        except Exception as e:
            log.warning("код %s: %s", item_id, e)
            error = e
        if not reported:  # один раз сообщаем владельцу, почему код не нашёлся сразу
            reported = True
            try:  # отчёт не должен прерывать поиск кода
                await _send(f"Код по {item_id} пока не найден. Ошибка: {error}. Ответ LZT: {_code_report}"[:4000])
            except Exception:
                log.exception("code report")
        if time.time() - started > 900:
            return None, error
        await asyncio.sleep(10)


async def buyer_code(chat_id, text, reply):
    """Команда !код от покупателя. True, если сообщение обработано."""
    if text.strip().lower() not in ("!код", "!code", "код", "code"):
        return False
    if chat_id in _code_busy:
        return True
    _code_busy.add(chat_id)
    try:
        try:
            for line in await asyncio.to_thread(check_sales):  # чтобы не выдать код после возврата
                await _send(line)
        except Exception as e:
            log.exception("check_sales")
            raise RuntimeError(f"не удалось проверить статус заказа на FunPay ({type(e).__name__}: {e})")
        mine = [d for d in load("lzt_deals", [])
                if d.get("chat") == str(chat_id) and d.get("status") == "paid"]
        if not mine:
            await _send(f"Просят код в чате {chat_id}, но оплаченной сделки там не нашёл")
            await reply(chat_id, "Не вижу оплаченного заказа в этом чате. Продавец проверит и ответит здесь.")
            return True
        d = mine[-1]
        if d.get("codes", 0) >= 5:
            await _send(f"Покупатель по {d['id']} исчерпал 5 кодов")
            await reply(chat_id, "Лимит кодов исчерпан, продавец ответит здесь.")
            return True
        await reply(chat_id, "Ищу код в письмах, это может занять до 15 минут, пришлю сам.")
        code, error = await wait_code(d["id"])
        if code:
            current = next((x for x in load("lzt_deals", []) if str(x.get("id")) == str(d["id"])), {})
            used = current.get("sent_codes", [])
            if code in used:
                await reply(chat_id, "Этот код уже выдавался. Запросите новый код в Epic Games и повторите !код.")
                return True
            update_deal(d["id"], sent_codes=used + [code], codes=current.get("codes", 0) + 1)
            await reply(chat_id, f"Ваш код: {code}")
        elif error:
            raise error
        else:
            await reply(chat_id, "Свежего кода нет. Запросите его в Epic Games ещё раз и через минуту напишите !код")
    except Exception as e:
        log.exception("code")
        await _send(f"Не смог выдать код в чате {chat_id}: {e}"[:4000])
        try:  # чтобы покупатель не ждал молча
            await reply(chat_id, "Не получилось получить код автоматически. Продавец проверит заказ и ответит здесь.")
        except Exception:
            log.exception("code reply")
    finally:
        _code_busy.discard(chat_id)
    return True


async def sales_loop():
    reminded = None
    while True:
        try:
            for line in await asyncio.to_thread(check_sales):
                await _send(line)
            # вывод не автоматизируем: только напоминание со ссылкой
            balance = json.loads(store.settings().get("dash_cache", "{}")).get("balance")
            limit = load("lzt_withdraw", 1000)
            if balance and limit and float(balance) >= limit and reminded != date.today():
                reminded = date.today()
                await _send(f"Баланс {balance} ₽, можно вывести: https://funpay.com/account/balance")
        except Exception:
            log.exception("sales")
        await asyncio.sleep(120)


async def withdraw(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg.isdigit():
        save("lzt_withdraw", int(arg))
    await m.answer(f"Напомню о выводе от {load('lzt_withdraw', 1000)} ₽ (/withdraw сумма, 0 выключает)")


def profit():
    sold = [d for d in load("lzt_deals", []) if d.get("sold")]
    return sum(d["sell"] - d["buy"] for d in sold), len(sold)


def card(item):
    text = (f"{item.get('title', '')[:100]}\n{price_of(item):.0f} ₽ · "
            f"скинов: {item.get('epicgames_fortnite_skin_count', '?')}\n"
            f"https://lzt.market/{item['item_id']}/")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Купить", callback_data=f"lzt:{item['item_id']}")]])
    return text, kb


# ---------- команды ----------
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
        elif cmd in ("days", "max", "skins", "markup", "dry") and arg:
            f[cmd] = max(0, int(arg))
        elif cmd == "node" and arg:
            f["node"] = arg
        elif cmd == "limits" and arg:
            f["spend"], f["buys"], f["seller"] = map(int, arg.split())
        elif cmd != "params":
            return await m.answer(
                "Примеры: /f Leviathan Axe · /dance Floss · /email yes · /days 30 · "
                "/max 500 · /limits 1000 2 1 · /dry 1 · «-» очищает список")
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
    _send = lambda t, **kw: c.bot.send_message(OWNER, t[:4000], **kw)
    await c.answer("Проверяю…")
    try:
        await buy(int(c.data[4:]))
    except Exception as e:
        await c.message.answer(f"Ошибка: {e}"[:4000])


async def deals(m: Message):
    rows = [f"{d['date']} #{d['id']}: {d['buy']:.0f} → {d['sell']} ₽"
            + (" · продан" if d.get("sold") else " · в продаже" if d.get("listed") else " · не выставлен")
            for d in load("lzt_deals", [])[-30:]]
    total, count = profit()
    await m.answer("\n".join(rows + [f"Прибыль: {total:.0f} ₽ с {count} продаж"]) if rows else "Покупок пока нет")


def menu_keyboard():
    on, dry = load("lzt_auto", False), filters()["dry"]
    button = lambda t, d: InlineKeyboardButton(text=t, callback_data="lztm:" + d)
    return InlineKeyboardMarkup(inline_keyboard=[
        [button("Найти аккаунты", "find"), button("Сделки", "deals")],
        [button(f"Авто: {'вкл' if on else 'выкл'}", "auto"),
         button(f"Тест: {'вкл' if dry else 'выкл'}", "dry")]])


async def menu(m: Message):
    await m.answer("Автобай", reply_markup=menu_keyboard())


HELP = """/menu: кнопки автобая
/find: поиск, /deals: сделки и прибыль, /auto on|off
/withdraw сумма: напоминание о выводе
/collage ссылка: картинки аккаунта без покупки
/fields 248 и /lotfield: поля раздела
Ручной лот: раздел:, название:, цена:, описание:, товары:
/save, /templates, /del: шаблоны. /stats, /ai, /funpay"""


async def help_text(m: Message):
    await m.answer(HELP, reply_markup=menu_keyboard())


async def on_menu(c: CallbackQuery):
    global _send
    _send = lambda t, **kw: c.bot.send_message(OWNER, t[:4000], **kw)
    action = c.data.split(":")[1]
    await c.answer()
    if action == "find":
        return await find(c.message)
    if action == "deals":
        return await deals(c.message)
    if action == "auto":
        save("lzt_auto", not load("lzt_auto", False))
    else:
        f = filters()
        f["dry"] = 0 if f["dry"] else 1
        save("lzt_filters", f)
    await c.message.edit_reply_markup(reply_markup=menu_keyboard())


async def on_retry(c: CallbackQuery):
    global _send
    _send = lambda t, **kw: c.bot.send_message(OWNER, t[:4000], **kw)
    await c.answer("Выставляю…")
    await publish(c.data.split(":")[1])


async def auto(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg in ("on", "off"):
        save("lzt_auto", arg == "on")
    s = today()
    await m.answer(f"Авто: {'вкл' if load('lzt_auto', False) else 'выкл'} (/auto on|off)\n"
                   f"Сегодня: {s['spent']:.0f} ₽, покупок {s['buys']}, "
                   f"dry={filters()['dry']}")


async def collage(m: Message, command: CommandObject):
    """/collage ссылка на аккаунт: прислать картинки без покупки."""
    found = re.search(r"lzt\.market/(\d+)", command.args or "")
    if not found:
        return await m.answer("Пример: /collage https://lzt.market/123456/")
    await m.answer("Делаю картинки, первый раз это долго…")
    try:
        pictures = await asyncio.to_thread(collages, int(found[1]))
    except Exception as e:
        return await m.answer(f"Не получилось: {e}"[:4000])
    for n, picture in enumerate(pictures[:3]):
        await m.answer_document(BufferedInputFile(picture, f"inventory{n + 1}.jpg"))


async def lot_field(m: Message, command: CommandObject):
    """/lotfield fields[type] значение — обязательное поле раздела (см. /fields НОМЕР)."""
    key, _, value = (command.args or "").partition(" ")
    f = filters()
    if key.startswith("fields[") or key == "server_id":
        if value.strip() in ("", "-"):
            f["extra"].pop(key, None)
        else:
            f["extra"][key] = value.strip()
        save("lzt_filters", f)
    await m.answer(f"Поля лота: {f['extra'] or 'нет'}\nЗадать: /lotfield fields[имя] значение или /lotfield server_id номер")


def setup(dp, create_lot):
    global _create_lot
    _create_lot = create_lot
    mine = F.from_user.id == OWNER
    import tg_account
    tg_account.setup(dp, mine)
    dp.message.register(set_filter, Command(
        "f", "dance", "email", "days", "max", "skins", "markup",
        "node", "dry", "limits", "reset", "params"), mine)
    dp.message.register(find, Command("find"), mine)
    dp.message.register(deals, Command("deals"), mine)
    dp.message.register(auto, Command("auto"), mine)
    dp.message.register(wallet_cmd, Command("wallet"), mine)
    dp.message.register(help_text, Command("start", "help"), mine)
    dp.message.register(menu, Command("menu"), mine)
    dp.callback_query.register(on_menu, F.data.startswith("lztm:"), mine)
    dp.callback_query.register(on_retry, F.data.startswith("lztr:"), mine)
    dp.message.register(withdraw, Command("withdraw"), mine)
    dp.message.register(collage, Command("collage"), mine)
    dp.message.register(lot_field, Command("lotfield"), mine)
    dp.callback_query.register(on_buy, F.data.startswith("lzt:"), mine)


async def auto_loop(send_plain, create_lot):
    global _send, _create_lot
    async def send(t, **kw):
        # send_plain из главного файла принимает только текст, клавиатуру добавляем сами
        message = await send_plain(t)
        if kw.get("reply_markup"):
            await message.edit_reply_markup(reply_markup=kw["reply_markup"])

    _send, _create_lot = send, create_lot
    sales = asyncio.create_task(sales_loop())  # ссылка держит задачу живой
    while True:
        try:
            if load("lzt_auto", False):
                f = filters()
                refusals = 0
                for item in await asyncio.to_thread(search, f):
                    seen = f["dry"] and item["item_id"] in _shown
                    if not seen and check_limits(item, f) is None:
                        _shown.add(item["item_id"])
                        if await buy(item["item_id"]) is False:
                            refusals += 1
                            if refusals < 3 and load("lzt_auto", False):
                                await asyncio.sleep(3)
                                continue  # отказ: пробуем следующий аккаунт
                        break  # не больше одной покупки за цикл
        except Exception as e:
            log.exception("auto")
            try:
                await send(f"Авто-режим: {e}"[:4000])
            except Exception:
                log.exception("send")
        # Частое сканирование без обхода лимитов API: интервал настраивается.
        await asyncio.sleep(max(15, int(os.getenv("LZT_SCAN_INTERVAL", "45"))))
