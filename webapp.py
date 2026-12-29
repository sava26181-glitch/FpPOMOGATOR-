"""Мини-приложение: страница и API. Доступ только владельцу (проверка подписи Telegram)."""
import asyncio, hashlib, hmac, json, logging, os, time
from pathlib import Path
from urllib.parse import parse_qsl
from aiohttp import web
import autobuy
import tg_account
import features
import stats
import store
import withdraw
import track
from redact import redact

HERE = Path(__file__).parent

def snapshot():
    """Собирает статистику и кладёт в базу, чтобы панель открывалась сразу."""
    features._cache[0] = 0
    h = features.home()
    old = json.loads(store.settings().get("dash_cache", "{}"))
    cache = {"balance": h["balance"] or old.get("balance"), "bars": h["bars"], "at": int(time.time())}
    try:
        cache["stats"] = stats.report()
    except Exception:
        logging.exception("stats")
        cache["stats"] = old.get("stats", "")
    store.set_setting("dash_cache", json.dumps(cache, ensure_ascii=False))

async def refresh_loop():
    while True:
        try:
            await asyncio.to_thread(snapshot)
        except Exception:
            logging.exception("snapshot")
        await asyncio.sleep(300)

def dashboard():
    import funpay_helper
    status = funpay_helper.STATUS["аккаунт"]
    return {"balance": None, "bars": [0] * 7, "stats": "", "at": 0,
            **json.loads(store.settings().get("dash_cache", "{}")),
            "name": status.split(" (")[0], "online": status != "не подключён",
            "events": features.EVENTS,
            "chats": [{"id": str(k), **v, "off": f" {k}," in store.settings()["blacklist"]}
                      for k, v in reversed(list(features.CHATS.items()))][:15]}

def lzt():
    return {"f": autobuy.filters(), "auto": autobuy.load("lzt_auto", False),
            "day": autobuy.today(), "profit": autobuy.profit(),
            "deals": [{k: v for k, v in d.items() if k != "secret"}
                      for d in autobuy.load("lzt_deals", [])[::-1]]}

def lzt_save(body):
    f = autobuy.filters()
    for key, value in body.get("f", {}).items():
        kind = type(autobuy.DEFAULTS.get(key))
        if kind is int:
            f[key] = max(0, int(value or 0))
        elif kind is list:
            f[key] = [x.strip() for x in str(value).split(",") if x.strip()]
        elif kind is str:
            f[key] = str(value).strip()
    if "extra" in body:
        f["extra"] = {k: str(v) for k, v in body["extra"].items() if (k.startswith("fields[") or k == "server_id") and v}
    for link in autobuy.links(f):
        autobuy.link_params(link)  # неверную ссылку не сохраняем
    autobuy.save("lzt_filters", f)
    if "auto" in body:
        autobuy.save("lzt_auto", bool(body["auto"]))
    return lzt()

def is_owner(init_data):
    try:
        return _is_owner(init_data)
    except (ValueError, TypeError, AttributeError):  # испорченная подпись — это отказ, а не ошибка сервера
        return False

def _is_owner(init_data):
    data = dict(parse_qsl(init_data))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", os.environ["BOT_TOKEN"].encode(), hashlib.sha256).digest()
    good = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, got) or time.time() - int(data.get("auth_date", 0)) > 86400:
        return False
    return str(json.loads(data.get("user", "{}")).get("id")) == os.environ["OWNER_ID"].strip()

async def start(load_form, create_lot):
    def state():
        return {"settings": {k: v for k, v in store.settings().items() if k != "lzt_deals" and not k.startswith("tg_")}, "templates": store.templates()}

    def act(name, body):
        if name == "setting" and body["key"] in store.DEFAULTS:
            store.set_setting(body["key"], str(body["value"])[:20000])
        elif name == "template":
            store.save_template(body["name"].strip()[:40], body["body"])
        elif name == "delete":
            store.delete_template(body["name"])
        elif name == "fields":
            data, options = load_form(int(body["node"]))
            return {"fields": {k: options.get(k) for k in data if k.startswith("fields[")}}
        elif name == "home":
            return dashboard()
        elif name == "refresh":
            snapshot()
            return dashboard()
        elif name == "withdraw":
            return withdraw.state()
        elif name == "withdraw_save":
            withdraw.set_config(**{k: body[k] for k in ("threshold", "limit", "auto") if k in body})
            return withdraw.state()
        elif name == "lzt":
            return lzt()
        elif name == "lzt_sold":
            autobuy.update_deal(body["id"], sold=True)
            return lzt()
        elif name == "lzt_save":
            return lzt_save(body)
        elif name == "lzt_find":
            found = autobuy.search(autobuy.filters())
            why = "" if found else autobuy.diagnose(autobuy.filters())
            return {"why": why, "items": [{"id": i["item_id"], "title": i.get("title", "")[:90],
                               "price": autobuy.price_of(i),
                               "skins": i.get("epicgames_fortnite_skin_count", "?")}
                              for i in found[:40]]}
        elif name == "raise":
            return {"lines": features.raise_lots()}
        elif name == "reply":
            import funpay_helper
            funpay_helper.pause_ai(body["id"])
            features.reply(body["id"], body["text"][:1000])
            track.clear(body["id"])
            return {"ok": True}
        elif name == "block":
            mark = f" {body['id']},"
            muted = store.settings()["blacklist"].replace(mark, "")
            store.set_setting("blacklist", muted + (mark if body["off"] else ""))
        elif name == "stats":
            return {"text": stats.report()}
        elif name == "lot":
            create_lot(body)
            return {"ok": True}
        return state()

    async def api(request):
        if not is_owner(request.headers.get("X-Init-Data", "")):
            return web.json_response({"error": "Откройте приложение через кнопку бота"}, status=403)
        try:
            if request.match_info["name"] == "lzt_buy":
                item_id = int((await request.json())["id"])
                autobuy.start_buy(item_id)
                return web.json_response({"ok": True, "started": True,
                                          "message": "Покупка запущена. Этапы и результат придут в Telegram."},
                                         status=202)
            if request.match_info["name"] == "withdraw_offer":
                await withdraw.offer()  # сама заявка уходит только после кнопки в чате
                return web.json_response({"ok": True})
            if request.match_info["name"] == "lzt_publish":
                started = autobuy.start_publish((await request.json())["id"])
                return web.json_response({"ok": True, "started": started}, status=202)
            result = await asyncio.to_thread(act, request.match_info["name"], await request.json())
            return web.json_response(result)
        except Exception as e:
            logging.warning("api %s: %s", request.match_info["name"], type(e).__name__, exc_info=True)
            return web.json_response({"error": redact(e)[:300] or type(e).__name__}, status=400)

    async def index(request):
        return web.FileResponse(HERE / "app.html")

    async def tg_page(request):
        return web.FileResponse(HERE / "tg.html")

    async def tg_api(request):
        if not is_owner(request.headers.get("X-Init-Data", "")):
            return web.json_response({"error": "Откройте через кнопку бота"}, status=403)
        try:
            step = await tg_account.web_step(request.match_info["step"], await request.json())
            return web.json_response({"next": step})
        except Exception as e:
            return web.json_response({"error": redact(e)[:300] or type(e).__name__}, status=400)

    async def health(request):
        return web.json_response({"ok": True})

    async def shortcut(request):
        """Отчёт для «Команд» iPhone: только чтение, по отдельному ключу в заголовке."""
        key = os.getenv("SHORTCUT_KEY", "").strip()
        if len(key) < 16:
            return web.Response(status=404)
        if not hmac.compare_digest(request.headers.get("X-Key", "").encode(), key.encode()):
            return web.Response(status=403, text="Неверный ключ")
        return web.Response(text=await asyncio.to_thread(track.report))

    app = web.Application()
    app.add_routes([web.get("/shortcut", shortcut)])
    app.add_routes([web.get("/tg", tg_page), web.post("/tg/{step}", tg_api)])
    app.add_routes([web.get("/", index), web.get("/healthz", health), web.static("/static", HERE / "static"), web.post("/api/{name}", api)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
    global _refresh
    _refresh = asyncio.create_task(refresh_loop())
