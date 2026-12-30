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
import threading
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
import tickets
import letters2
import code_delivery
import orders
import withdraw as withdraw_module
from purchase_validation import mail_problem

log = logging.getLogger("autobuy")
BASES = ("https://api.lzt.market",)  # официальный API host из документации
OWNER = int(os.environ["OWNER_ID"])  # ваш Telegram ID: только он может тратить деньги
DEFAULTS = {"pickaxes": [], "dances": [], "email": "yes", "days": 30, "max": 500,
            "skins": 1, "markup": 40, "node": "248", "spend": 1000, "buys": 2,
            "seller": 1, "dry": 1, "extra": {}, "link": "", "best": "value"}

_buy_lock = asyncio.Lock()
_publish_lock = asyncio.Lock()
_create_lot = None
_load_form = None   # проверка формы лота до загрузки картинок
_lot_exists = None  # есть ли уже такой лот на FunPay
_load_offer = None  # форма существующего лота
_save_offer = None
_send = None  # задаётся при запуске в funpay_lot_bot.main
_shown = set()  # что авто-режим уже показал в dry-run
_skipped = {}  # лот -> до какого времени авто-режим его не трогает
SKIP_SECONDS = 1800
_background_tasks = set()  # удерживаем фоновые покупки до завершения
_deals_lock = threading.RLock()  # сделки меняют несколько потоков: читать и писать только вместе

# Источники, при которых аккаунт продаёт его владелец. По документации LZT brute, phishing
# и stealer — это взломанные аккаунты, retrieve_via_support — отобранные через поддержку.
ALLOWED_ORIGINS = ("personal", "autoreg", "self_registration")
BLOCKED_ORIGINS = ("brute", "phishing", "stealer", "retrieve_via_support")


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


def edit_deals(change):
    """Атомарно меняет список сделок: change(deals) правит его или возвращает новый."""
    with _deals_lock:
        deals = load("lzt_deals", [])
        result = change(deals)
        deals = deals if result is None else result
        save("lzt_deals", deals)
        return deals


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
            # проверка и покупка идут долго: обрыв по таймауту оставил бы их в неизвестности
            response = requests.request(method, base + path, headers=headers,
                                        timeout=(5, 25 if method == "GET" else 120), **kw)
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
            error = LZTError("LZT: неверный или просроченный API Token (HTTP 401)")
            error.refused = True
            raise error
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
    """Только аккаунты от владельца. У перепродажи проверяется исходное происхождение."""
    origin = str(item.get("item_origin") or "")
    if origin == "resale":
        origin = str(item.get("resale_item_origin") or "")
    return origin in ALLOWED_ORIGINS


def links(f):
    """Ссылок может быть несколько: через пробел или с новой строки."""
    return str(f.get("link") or "").split()


def link_params(link):
    """Фильтры из ссылки сайта: названия параметров совпадают с API."""
    url = urlsplit(link.strip())
    category = url.path.strip("/").lower()
    if category not in ("", "fortnite", "epicgames"):
        raise LZTError(f"Бот покупает только Fortnite, а ссылка ведёт в другой раздел: {link[:100]}")
    skip = ("currency", "page")
    params = [p for p in parse_qsl(url.query) if p[0] not in skip]
    if not params and not category:
        raise LZTError("В ссылке нет ни раздела Fortnite, ни фильтров. Скопируйте адрес с lzt.market целиком.")
    return params + [("currency", "rub")]


def build_params(f, link=None):
    """Параметры одного поиска.

    Со ссылкой главные фильтры берутся из неё: поля бота добавляют только потолок
    цены (это защита денег) и выбранные предметы. Без ссылки работают поля.
    """
    if link is None:
        link = (links(f) or [""])[0]
    if link:
        params = link_params(link)
        if not any(k == "order_by" for k, _ in params):
            params.append(("order_by", "price_to_up"))
        caps = [float(v) for k, v in params if k == "pmax" and v.replace(".", "", 1).isdigit()]
        caps += [f["max"]] if f["max"] else []
        mine = {"pmax": int(min(caps)) if caps else "", "email_login_data": "true"}
    else:
        params = [("currency", "rub"), ("order_by", "price_to_up")]
        mine = {"pmax": f["max"], "smin": f["skins"], "daybreak": f["days"],
                "change_email": f["email"] if f["email"] != "any" else "",
                # Не берём объявления без передаваемых данных почты. Это фильтр наличия
                # email_login_data в карточке LZT, а не гарантия фактического входа в ящик.
                "email_login_data": "true"}
    mine = {k: v for k, v in mine.items() if v}
    params = [p for p in params if p[0] not in mine] + list(mine.items())
    for key, kind, param in (("pickaxes", "pickaxe", "pickaxe[]"), ("dances", "emote", "dance[]")):
        for name in f[key]:
            pair = (param, cosmetic_id(name, kind))
            if pair not in params:
                params.append(pair)
    params = [p for p in params if not (p[0].startswith("origin") and p[1] in BLOCKED_ORIGINS)]
    params += [("not_origin[]", x) for x in BLOCKED_ORIGINS if ("not_origin[]", x) not in params]
    return params


def email_change_guaranteed(f):
    """Писать «смена почты» в названии лота можно, только если поиск это требовал."""
    if not links(f):
        return f["email"] == "yes"
    try:  # вызывается после оплаты: ошибка в ссылке не должна потерять сделку
        return all(("change_email", "yes") in link_params(x) for x in links(f))
    except LZTError:
        return False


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
    def fetch(kind):
        try:
            encoded = api("GET", f"/{item_id}/image", retry=False, params={"type": kind}).get("base64")
            return base64.b64decode(encoded.split(",")[-1]) if encoded else None
        except Exception:
            log.warning("нет картинки %s для %s", kind, item_id)
    with ThreadPoolExecutor(2) as pool:  # обе сразу: вдвое быстрее
        return [x for x in pool.map(fetch, ("skins", "pickaxes")) if x]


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
    if links(f):
        report = []
        for number, link in enumerate(links(f), 1):
            if number > 1:
                time.sleep(3)  # лимит поиска LZT
            found = api("GET", "/epicgames", params=build_params(f, link)).get("items", [])
            counts = {}
            for i in found:
                origin = i.get("item_origin", "?")
                if origin == "resale":
                    origin = f"resale из {i.get('resale_item_origin') or 'неизвестно'}"
                counts[origin] = counts.get(origin, 0) + 1
            rows = [f"{k}: {v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])]
            report.append(f"Ссылка {number}: найдено {len(found)}.\n" + "\n".join(rows))
        return "\n\n".join(report)
    steps = [("цена", [("currency", "rub"), ("pmax", f["max"])]),
             ("происхождение", [("not_origin[]", x) for x in BLOCKED_ORIGINS]),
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


def rank(item, mode):
    """Чем меньше, тем выгоднее. value: цена за один скин; cheap: просто цена."""
    price = price_of(item)
    if mode == "cheap":
        return (price, 0)
    try:
        skins = int(item.get("epicgames_fortnite_skin_count") or 0)
    except (TypeError, ValueError):
        skins = 0
    return (price / skins if skins > 0 else float("inf"), price)


def search(f):
    """Обходит все ссылки и возвращает подходящие аккаунты, самые выгодные первыми."""
    max_pages = min(3, max(1, int(os.getenv("LZT_SEARCH_PAGES", "3"))))
    # сначала разбираем все ссылки: ошибка в любой из них видна сразу
    queries = [build_params(f, link) for link in links(f) or [""]]
    found, errors, requested = {}, [], False
    for params in queries:
        count = 0
        for page in range(1, max_pages + 1):
            if requested:
                time.sleep(3)  # лимит поиска LZT
            requested = True
            try:
                data = api("GET", "/epicgames", params=params + [("page", page)])
            except LZTError as e:
                log.warning("поиск по одной из ссылок не удался: %s", e)
                errors.append(e)
                break
            for item in data.get("items", []):
                if safe(item):
                    found[item["item_id"]] = item
                    count += 1
            if count >= 40 or not data.get("hasNextPage"):
                break
    if errors and not found:
        raise errors[0]
    return sorted(found.values(), key=lambda x: rank(x, f.get("best", "value")))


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


def account_secret(item):
    return f"{secret_text(item.get('loginData'))}:{secret_text(item.get('emailLoginData'))}"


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
        try:
            item = (await asyncio.to_thread(api, "GET", f"/{item_id}"))["item"]
        except Exception as e:  # лот уже продан или скрыт: деньги не тратились
            await _send(f"Пропуск {item_id}: карточка не открылась ({e})"[:4000])
            return False
        reason = check_limits(item, f)
        if reason:
            await _send(f"Пропуск {item_id}: {reason}")
            return False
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
                    save("lzt_paused", True)
                    wallet = load("lzt_balance_id", 0)
                    hint = (f" Покупка шла с баланса {wallet}. Если деньги на основном, отправьте /wallet 0."
                            if wallet else "")
                    await _send(f"На LZT не хватает денег для покупки {item_id} ({price:.0f} ₽). "
                                "Авто-режим выключен. Пополните LZT и нажмите кнопку." + hint,
                                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                                    text="LZT пополнен, продолжать покупки", callback_data="wd:lzt")]]))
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
        secret = account_secret(bought)
        record = {
            "id": item_id, "buy": price, "sell": sell, "date": str(date.today()),
            "skins": bought.get("epicgames_fortnite_skin_count")
            or item.get("epicgames_fortnite_skin_count", "?"),
            "items": ", ".join(f["pickaxes"] + f["dances"]),
            "secret": secret, "listed": False, "sold": False, "origin": item.get("item_origin", ""),
            # поиск LZT уже отфильтрован по f["email"]; без смены пишем только если почту выдали
            "mail": "change" if email_change_guaranteed(f) else "full" if bought.get("emailLoginData") else "",
        }
        add_deal(record)
        await _send(f"Куплен {item_id} за {price:.0f} ₽\n{secret}")
        await _send(f"Покупка {item_id} сохранена. Проверяю доступ к почте перед публикацией…")
        try:
            problem = await asyncio.wait_for(asyncio.to_thread(mail_problem, secret), timeout=120)
        except asyncio.TimeoutError:
            problem = "проверка Letters 2 не уложилась в 2 минуты"
        if problem:
            button = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="Всё равно выставить", callback_data=f"lztr:{item_id}")]])
            return await _send(f"Почта аккаунта {item_id} не открылась, лот не выставляю: {problem}\n"
                               "Проверьте почту на LZT и, если она невалидна, откройте жалобу.",
                               reply_markup=button)
        await publish(item_id)


def add_deal(record):
    def add(deals):
        # старые записи чистим, но невыставленные и непроданные аккаунты не теряем
        old = deals[:-99]
        return [d for d in old if not d.get("sold") and d.get("status") != "closed"] + deals[-99:] + [record]
    edit_deals(add)


ADD_HELP = ("Добавить свой аккаунт:\n"
            "/add 900 120 логин:пароль:почта:парольПочты\n"
            "900: цена продажи, 120: число скинов. Если нужна прибыль в отчёте: 900/500 (за сколько купили)\n\n"
            "Если купили на LZT сами:\n/add 900 https://lzt.market/123456/\n\n"
            "К лоту, который уже есть на FunPay (вместо цены ссылка на лот):\n"
            "/add https://funpay.com/lots/offer?id=111 120 логин:пароль:почта:парольПочты")


async def manual_record(args):
    """Сделка из команды /add. ValueError с понятным текстом, если добавить нельзя."""
    price, _, rest = args.strip().partition(" ")
    rest = rest.strip()
    sell, _, buy_price = price.partition("/")
    if not sell.isdigit() or int(sell) <= 0 or (buy_price and not buy_price.isdigit()) or not rest:
        raise ValueError(ADD_HELP)
    record = {"sell": int(sell), "buy": int(buy_price or 0), "date": str(date.today()),
              "items": "", "listed": False, "sold": False, "origin": "", "mail": "full", "manual": True}
    found = re.fullmatch(r"(?:https?://)?lzt\.market/(\d+)/?(?:\?\S*)?", rest)
    if found:
        item = (await asyncio.to_thread(api, "GET", f"/{found[1]}")).get("item") or {}
        if not item.get("loginData"):
            raise ValueError("LZT не отдаёт данные этого аккаунта. Он точно куплен вашим аккаунтом LZT?")
        if not safe(item):
            raise ValueError("Происхождение аккаунта не подходит, такие бот не продаёт")
        # manual не ставим: у аккаунта с LZT есть картинки
        record.update(id=int(found[1]), manual=False, secret=account_secret(item),
                      skins=item.get("epicgames_fortnite_skin_count", "?"), origin=item.get("item_origin", ""),
                      buy=int(buy_price) if buy_price else price_of(item))
    else:
        skins, _, secret = rest.partition(" ")
        secret = secret.strip()
        if not skins.isdigit() or "\n" in secret or "|" in secret:
            raise ValueError(ADD_HELP)
        record.update(skins=int(skins), secret=secret)
    if not letters2.mailbox_from_secret(record["secret"]):
        raise ValueError("Не вижу почту с паролем. Формат: логин:пароль:почта:парольПочты")
    return record


TAG_RE = re.compile(r"\s*\[L\d+\]")
TITLES = ("fields[summary][ru]", "fields[summary][en]")


def lot_update(form, record, tag):
    """Изменения существующего лота: метка в названии и данные в автовыдаче."""
    descriptions = " ".join(str(v) for k, v in form.items() if k.startswith("fields[desc]"))
    if letters2.mailbox_ids(descriptions):
        raise ValueError("В описании лота есть номер почты (#1, #2…): он главнее аккаунта. "
                         "Уберите его из описания и повторите.")
    if not form.get(TITLES[0]):
        raise ValueError("У этого лота нет краткого описания, метку поставить некуда")
    old = TAG_RE.search(form[TITLES[0]])
    if old:
        bound = next((d for d in load("lzt_deals", []) if d.get("tag") == old[0].strip()), None)
        if bound and not (bound.get("sold") or bound.get("status") in ("paid", "closed")):
            raise ValueError(f"К этому лоту уже привязан непроданный аккаунт {bound['id']}")
    box = letters2.mailbox_from_secret(record["secret"])
    lines = [x for x in str(form.get("secrets") or "").splitlines() if x.strip()]
    if lines and not (len(lines) == 1 and box["email"] in lines[0]):
        raise ValueError("В автовыдаче лота уже лежат другие данные. Бот привязывает один аккаунт "
                         "к одному лоту: очистите автовыдачу и повторите.")
    data = dict(form)
    for key in TITLES:
        if data.get(key):
            data[key] = f"{TAG_RE.sub('', data[key])[:99 - len(tag)].rstrip()} {tag}"
    data.update(secrets=record["secret"], auto_delivery="on", active="on")
    if "amount" in data:
        data["amount"] = "1"
    return data


async def attach(record, offer_id):
    """Привязывает аккаунт к существующему лоту. Без рабочей почты лот не трогаем."""
    await _send("Проверяю почту, это до 2 минут…")
    try:
        problem = await asyncio.wait_for(asyncio.to_thread(mail_problem, record["secret"]), timeout=120)
    except asyncio.TimeoutError:
        problem = "проверка Letters 2 не уложилась в 2 минуты"
    if problem:
        return await _send(f"Почта не открылась, лот не менял: {problem}")
    form = await asyncio.to_thread(_load_offer, offer_id)  # свежая форма после долгой проверки
    number = load("lzt_tag", 0) + 1
    save("lzt_tag", number)
    tag = f"[L{number}]"
    data = lot_update(form, record, tag)
    try:
        await asyncio.to_thread(_save_offer, data)
    except ValueError:
        raise
    except Exception:  # ответ не дошёл: ниже проверим, сохранилось ли
        log.warning("ответ FunPay на изменение лота %s не получен", offer_id)
    saved = await asyncio.to_thread(_load_offer, offer_id)
    if tag not in saved.get(TITLES[0], ""):
        raise ValueError("FunPay не сохранил метку. Проверьте лот и повторите.")
    if "id" not in record:
        manual = load("lzt_manual", 0) + 1
        save("lzt_manual", manual)
        record["id"] = f"M{manual}"
    else:
        save("lzt_bought", load("lzt_bought", []) + [str(record["id"])])
    add_deal({**record, "tag": tag, "listed": True})
    await _send(f"Аккаунт {record['id']} привязан к лоту {offer_id}, метка {tag}. "
                "Коды будут выдаваться по новым покупкам этого лота.")


async def add_account(m: Message, command: CommandObject):
    """/add: аккаунт, купленный вручную. Бот выставит лот и будет выдавать по нему коды."""
    global _send
    _send = lambda t, **kw: m.bot.send_message(OWNER, t[:4000], **kw)
    if not (command.args or "").strip():
        return await m.answer(ADD_HELP, parse_mode=None)
    try:
        await m.delete()  # в сообщении пароли: не оставляем их в чате
    except Exception:
        log.warning("не удалось удалить сообщение /add")
    first, _, rest = command.args.strip().partition(" ")
    lot_link = re.fullmatch(r"(?:https?://)?funpay\.com/(?:en/)?lots/offer(?:Edit)?\?(?:id|offer)=(\d+)\S*", first)
    try:
        if lot_link:
            form = await asyncio.to_thread(_load_offer, lot_link[1])
            price = max(1, round(float(form.get("price") or 0)))
            record = await manual_record(f"{price} {rest}")
        else:
            record = await manual_record(command.args)
    except Exception as e:
        return await _send(str(e)[:4000])
    async with _buy_lock:  # чтобы два одинаковых /add не прошли одновременно
        deals = load("lzt_deals", [])
        if any(str(d["id"]) == str(record.get("id")) or
               (d.get("secret") == record["secret"] and not d.get("sold")) for d in deals):
            return await _send("Этот аккаунт уже есть в боте, см. /deals")
        if lot_link:
            try:
                return await attach(record, lot_link[1])
            except Exception as e:
                log.warning("привязка к лоту %s: %s", lot_link[1], type(e).__name__)
                return await _send(f"Не привязал аккаунт к лоту: {e}"[:4000])
        if "id" not in record:
            number = load("lzt_manual", 0) + 1
            save("lzt_manual", number)
            record["id"] = f"M{number}"
        else:
            save("lzt_bought", load("lzt_bought", []) + [str(record["id"])])
        add_deal(record)
    item_id = record["id"]
    await _send(f"Аккаунт {item_id} добавлен. Проверяю почту, это до 2 минут…")
    try:
        problem = await asyncio.wait_for(asyncio.to_thread(mail_problem, record["secret"]), timeout=120)
    except asyncio.TimeoutError:
        problem = "проверка Letters 2 не уложилась в 2 минуты"
    if problem:
        button = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Всё равно выставить", callback_data=f"lztr:{item_id}")]])
        return await _send(f"Почта аккаунта {item_id} не открылась, лот не выставляю: {problem}\n"
                           "Без доступа к почте бот не сможет выдавать коды.", reply_markup=button)
    await publish(item_id)


def update_deal(item_id, **changes):
    def change(deals):
        for d in deals:
            if str(d["id"]) == str(item_id):
                d.update(changes)
    edit_deals(change)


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


_publishing = set()  # лоты, которые выставляются прямо сейчас


def retry_button(item_id):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Выставить ещё раз", callback_data=f"lztr:{item_id}")]])


def start_publish(item_id):
    """Публикация в фоне: Mini App не ждёт её окончания. False, если лот уже выставляется."""
    if str(item_id) in _publishing:
        return False
    task = asyncio.create_task(publish(item_id), name=f"publish-{item_id}")
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return True


async def publish(item_id):
    """Создаёт лот по сохранённой сделке. Всегда заканчивается сообщением о результате."""
    key = str(item_id)
    if key in _publishing:
        return await _send(f"Лот {item_id} уже выставляется, дождитесь результата")
    _publishing.add(key)
    try:
        async with _publish_lock:
            await asyncio.to_thread(update_deal, item_id, publishing=True)
            await _publish(item_id)
    except Exception as e:
        log.exception("publish")
        await _send(f"Не смог выставить лот {item_id}: {e or type(e).__name__}"[:4000], reply_markup=retry_button(item_id))
    finally:
        _publishing.discard(key)
    await asyncio.to_thread(update_deal, item_id, publishing=False)


async def _publish(item_id):
    f = filters()
    d = next((x for x in load("lzt_deals", []) if str(x["id"]) == str(item_id)), None)
    if not d or not d.get("secret"):
        return await _send(f"Нет сохранённых данных по сделке {item_id}")
    if d.get("listed"):
        return await _send(f"Лот по {item_id} уже выставлен")
    if not f["node"]:
        raise RuntimeError("не задан раздел FunPay")
    await _send(f"Готовлю публикацию лота {item_id}…")
    if d["secret"].startswith("—"):  # после покупки LZT не отдал данные входа
        item = (await asyncio.to_thread(api, "GET", f"/{item_id}")).get("item") or {}
        if not item.get("loginData"):
            raise RuntimeError("LZT не отдаёт данные аккаунта")
        d["secret"] = account_secret(item)
        update_deal(item_id, secret=d["secret"])
    d["gold"] = checker.LAST.get(str(item_id), [])
    if d.get("tag"):  # прошлая попытка могла создать лот, хотя ответ не дошёл
        try:
            exists = await asyncio.wait_for(asyncio.to_thread(_lot_exists, f["node"], f"{emoji(d['tag'])} {d['tag']}"), 45)
        except Exception as e:
            log.warning("список лотов не прочитан: %s", type(e).__name__)
            exists = False
        if exists:
            update_deal(item_id, listed=True)
            return await _send(f"Лот {item_id} уже есть на FunPay, отметил его выставленным")
    if not str(d.get("tag") or "").startswith("[L"):  # короткая метка: по ней находим продажу
        number = load("lzt_tag", 0) + 1
        save("lzt_tag", number)
        d["tag"] = f"[L{number}]"  # не #N: так обозначается ID почты
        update_deal(item_id, tag=d["tag"])
    # Сначала форма: если FunPay её не открывает, причина видна сразу, без ожидания картинок.
    await asyncio.wait_for(asyncio.to_thread(_load_form, f["node"]), timeout=100)
    pictures, ids = [], []
    try:  # картинки необязательны и не должны задерживать продажу
        if not d.get("manual"):  # у своего аккаунта нет карточки на LZT
            pictures = await asyncio.wait_for(asyncio.to_thread(images, item_id), timeout=35)
        if pictures:
            ids = await asyncio.wait_for(asyncio.to_thread(upload_images, pictures), timeout=40)
    except Exception as e:
        log.warning("картинки для %s не готовы (%s), выставляю без них", item_id, type(e).__name__)
    lot = lot_data(d, f)
    if ids:
        lot["fields[images]"] = ",".join(ids)
    try:
        await asyncio.wait_for(asyncio.to_thread(_create_lot, lot), timeout=180)
    except asyncio.TimeoutError:
        raise RuntimeError("FunPay не ответил за 3 минуты. Проверьте свои лоты перед повтором") from None
    update_deal(item_id, listed=True)
    await _send(f"Лот {item_id} выставлен: {d['sell']} ₽, картинок {len(ids)} из {len(pictures)}.")


async def report_interrupted():
    """Публикации, которые оборвал перезапуск сервера: сообщаем, а не молчим."""
    for d in load("lzt_deals", []):
        if d.get("publishing"):
            await asyncio.to_thread(update_deal, d["id"], publishing=False)
            if not d.get("listed"):
                await _send(f"Сервер перезапустился, пока выставлялся лот {d['id']}. Повторите публикацию.",
                            reply_markup=retry_button(d["id"]))


def match_deal(title, description=""):
    """Сделка автобая по метке в названии заказа.

    У старых лотов метка выглядела как #7 и совпадала с ID почты, поэтому она
    считается меткой только рядом со своим значком или при описании от автобая.
    """
    text = title.replace("\ufe0f", "")
    ours = any(mark in description for mark in orders.AUTOBUY_MARKS)
    for d in reversed(load("lzt_deals", [])):
        tag = d.get("tag") or f"[L{d['id']}]"
        pattern = re.escape(tag) + r"(?!\d)"
        if tag.startswith("#") and not ours:
            pattern = re.escape(emoji(tag).replace("\ufe0f", "")) + r"\s*" + pattern
        if re.search(pattern, text):
            return d
    return None


def deal_mailbox(deal_id):
    """Почта купленного аккаунта: её данные покупатель получил вместе с заказом."""
    d = next((x for x in load("lzt_deals", []) if str(x["id"]) == str(deal_id)), None)
    return letters2.mailbox_from_secret(d.get("secret")) if d else None


orders.deal_matcher, orders.deal_mailbox = match_deal, deal_mailbox


def check_sales():
    """Переносит статусы заказов FunPay в сделки автобая и возвращает новости для владельца."""
    news = []
    for o in reversed(orders.sync(features.account(), 30)):  # от старых к новым
        found = match_deal(o["title"])
        deal_id = o["deal_id"] or (str(found["id"]) if found else "")
        if not deal_id:
            continue

        def change(deals):
            d = next((x for x in deals if str(x["id"]) == deal_id), None)
            if d is None:
                return
            if (d.get("order_id") not in (None, o["order_id"])
                    and o["paid_at"] <= float(d.get("paid_at") or 0)):
                return  # старый заказ того же лота не должен перебивать новый
            status = o["status"]
            if d.get("status") == status and d.get("order_id") == o["order_id"]:
                return
            changed = d.get("status") != status or d.get("order_id") not in (None, o["order_id"])
            d.update(order_id=o["order_id"], status=status, listed=True, sold=status == "closed",
                     buyer=o["buyer"], chat=o["chat_id"], mailbox_id=o["mailbox_key"],
                     paid_at=o["paid_at"])
            if changed:
                gain = d["sell"] - d["buy"]
                news.append({"paid": f"Продан аккаунт {d['id']}, покупатель {o['buyer']}. Ждём подтверждения.",
                             "closed": f"Сделка {d['id']} закрыта, прибыль {gain:.0f} ₽",
                             "refunded": f"Возврат по аккаунту {d['id']}"}[status])
        with _deals_lock:
            current = next((x for x in load("lzt_deals", []) if str(x["id"]) == deal_id), {})
            if (current.get("status"), current.get("order_id")) != (o["status"], o["order_id"]):
                edit_deals(change)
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
    """Свежий Epic-код с почты купленного аккаунта (для продавца, без выдачи покупателю)."""
    box = deal_mailbox(item_id)
    if not box:
        raise letters2.Letters2Error("Сделка не найдена или в ней нет почты с паролем")
    return letters2.extract_epic_code(letters2.get_letters(box), time.time() - 900)


async def notify_owner(text):
    if _send:
        await _send(text)


async def buyer_code(chat_id, text, reply, author_id=None):
    """Команда !код от покупателя. True, если сообщение обработано."""
    return await code_delivery.handle(chat_id, author_id, text, reply, notify_owner)


async def sales_loop():
    while True:
        try:
            for line in await asyncio.to_thread(check_sales):
                await _send(line)
            await withdraw_module.tick()
        except Exception:
            log.exception("sales")
        await asyncio.sleep(120)


async def withdraw(m: Message, command: CommandObject):
    await withdraw_module.command(m, command.args or "")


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
async def orders_cmd(m: Message):
    """/orders: последние заказы, их почта и состояние выдачи кодов."""
    try:
        rows = await asyncio.to_thread(orders.recent)
        lines = []
        for o in rows:
            sent = await asyncio.to_thread(orders.codes_sent, o["order_id"])
            key = o["mailbox_key"]
            box = "почта аккаунта" if key.startswith("deal:") else f"почта #{key}" if key else "почта не определена"
            lines.append(f"#{o['order_id']} · {o['buyer']} · {o['status']} · {box} · кодов {sent}"
                         + (f"\n   ⚠️ {o['note']}" if o["note"] else ""))
    except Exception as e:
        return await m.answer(f"Не получилось: {e}"[:4000], parse_mode=None)
    await m.answer(("\n".join(lines) or "Заказов пока нет")[:4000], parse_mode=None)


async def mail_cmd(m: Message, command: CommandObject):
    """/mail — список почт; /mail 2 — проверка доступа; /mail ЗАКАЗ 2 — привязка вручную."""
    args = (command.args or "").replace("#", "").split()
    try:
        boxes = letters2.mailbox_registry()
        if not args:
            lines = [f"#{k}: {v['email'][:2]}***@{v['email'].split('@')[-1]}"
                     for k, v in sorted(boxes.items(), key=lambda x: int(x[0]))]
            return await m.answer(("\n".join(lines) or "Почты не настроены: задайте MAILBOXES_JSON")
                                  + "\n\nПроверить: /mail 2\nПривязать к заказу: /mail НОМЕРЗАКАЗА 2", parse_mode=None)
        if len(args) == 2:
            order_id, key = args[0].upper(), args[1]
            if not await asyncio.to_thread(orders.get, order_id):
                return await m.answer("Такого заказа в базе нет, см. /orders")
            letters2.mailbox(key)
            note = await asyncio.to_thread(orders.bind, order_id, str(int(key)))
            return await m.answer(note or f"Заказ #{order_id} привязан к почте #{int(key)}", parse_mode=None)
        await m.answer("Проверяю почту…")
        box = deal_mailbox(args[0]) or letters2.mailbox(args[0])  # номер сделки из /deals или ID почты
        letters = await asyncio.to_thread(letters2.get_letters, box, deadline=120)
        codes = letters2.extract_codes(letters, 0)
        await m.answer(f"Почта #{args[0]} доступна. Писем: {len(letters)}, "
                       f"свежих писем с кодом Epic: {len(codes)}")
    except Exception as e:
        await m.answer(f"Не получилось: {e}"[:4000], parse_mode=None)


async def set_filter(m: Message, command: CommandObject):
    cmd, arg = command.command, (command.args or "").strip()
    f = filters()
    try:
        if cmd == "reset":
            f = dict(DEFAULTS)
        elif cmd == "link":
            if arg == "-":
                f["link"] = ""
            elif arg:
                for link in arg.split():
                    link_params(link)  # проверяем до сохранения
                f["link"] = "\n".join(arg.split())
        elif cmd == "best" and arg in ("value", "cheap"):
            f["best"] = arg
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
                "Примеры: /link ссылка1 ссылка2 · /best value или cheap · /f Leviathan Axe · /dance Floss · /email yes · /days 30 · "
                "/max 500 · /limits 1000 2 1 · /dry 1 · «-» очищает список")
    except LZTError as e:
        return await m.answer(str(e)[:4000])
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
/add: добавить аккаунт, купленный вручную
/link ссылки lzt.market: где искать, /best value|cheap: что считать выгодным
/auto on, /dry 0: покупать самому, /max и /limits: лимиты
/find: поиск, /deals: сделки и прибыль, /auto on|off
/withdraw: вывод с FunPay, порог, лимит, автомат
/collage ссылка: картинки аккаунта без покупки
/fields 248 и /lotfield: поля раздела
/gifts: автовыдача подарков за звёзды
/stars: автопродажа звёзд через Fragment
/orders: заказы и выдача кодов, /mail: почты для кодов
/mail НОМЕРСДЕЛКИ: проверить почту аккаунта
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


async def ticket_cmd(m: Message, command: CommandObject):
    await tickets.command(m, command.args or "")


def setup(dp, create_lot):
    global _create_lot
    _create_lot = create_lot
    mine = F.from_user.id == OWNER
    import tg_account
    tg_account.setup(dp, mine)
    withdraw_module.setup(dp, mine)
    dp.message.register(set_filter, Command(
        "f", "dance", "email", "days", "max", "skins", "markup",
        "node", "dry", "limits", "reset", "params", "link", "best"), mine)
    dp.message.register(add_account, Command("add"), mine)
    dp.message.register(find, Command("find"), mine)
    dp.message.register(deals, Command("deals"), mine)
    dp.message.register(auto, Command("auto"), mine)
    dp.message.register(wallet_cmd, Command("wallet"), mine)
    dp.message.register(orders_cmd, Command("orders"), mine)
    dp.message.register(mail_cmd, Command("mail"), mine)
    dp.message.register(help_text, Command("start", "help"), mine)
    dp.message.register(menu, Command("menu"), mine)
    dp.callback_query.register(on_menu, F.data.startswith("lztm:"), mine)
    dp.callback_query.register(on_retry, F.data.startswith("lztr:"), mine)
    dp.message.register(withdraw, Command("withdraw"), mine)
    dp.message.register(ticket_cmd, Command("ticket"), mine)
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
    ticketing = asyncio.create_task(tickets.loop(send))
    try:
        await report_interrupted()
    except Exception:
        log.exception("прерванные публикации")
    last_error, last_error_at, limit_day = "", 0.0, ""
    while True:
        try:
            if load("lzt_auto", False):
                f, s = filters(), today()
                if not f["dry"] and (s["buys"] >= f["buys"] or s["spent"] >= f["spend"]):
                    if limit_day != s["date"]:
                        limit_day = s["date"]
                        await send(f"Дневной лимит исчерпан: {s['spent']:.0f} ₽, покупок {s['buys']}. "
                                   "Продолжу завтра. Изменить: /limits деньги покупки на_продавца")
                else:
                    await auto_cycle(f)
        except Exception as e:
            log.exception("auto")
            text = f"Авто-режим: {e}"[:4000]
            # поиск повторяется постоянно: одну и ту же ошибку не шлём каждый раз
            if text != last_error or time.monotonic() - last_error_at > SKIP_SECONDS:
                last_error, last_error_at = text, time.monotonic()
                try:
                    await send(text)
                except Exception:
                    log.exception("send")
        # Частое сканирование без обхода лимитов API: интервал настраивается.
        await asyncio.sleep(max(15, int(os.getenv("LZT_SCAN_INTERVAL", "45"))))


async def auto_cycle(f):
    """Один проход: свежий поиск и не больше одной покупки, начиная с самой выгодной."""
    refusals = 0
    for item in await asyncio.to_thread(search, f):
        item_id = item["item_id"]
        if _skipped.get(item_id, 0) > time.monotonic():
            continue
        if f["dry"] and item_id in _shown:
            continue
        if check_limits(item, f) is not None:
            continue
        _shown.add(item_id)
        if await buy(item_id) is not False:
            return
        _skipped[item_id] = time.monotonic() + SKIP_SECONDS
        refusals += 1
        if refusals >= 3 or not load("lzt_auto", False):
            return
        await asyncio.sleep(3)
