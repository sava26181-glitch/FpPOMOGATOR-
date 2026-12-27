"""Мини-приложение: страница и API. Доступ только владельцу (проверка подписи Telegram)."""
import asyncio, hashlib, hmac, json, os, time
from urllib.parse import parse_qsl
from aiohttp import web
import features
import stats
import store

def is_owner(init_data):
    data = dict(parse_qsl(init_data))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", os.environ["BOT_TOKEN"].encode(), hashlib.sha256).digest()
    good = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, got) or time.time() - int(data.get("auth_date", 0)) > 86400:
        return False
    return str(json.loads(data.get("user", "{}")).get("id")) == os.environ["OWNER_ID"]

async def start(load_form, create_lot):
    def state():
        return {"settings": store.settings(), "templates": store.templates()}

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
            return features.home()
        elif name == "raise":
            return {"lines": features.raise_lots()}
        elif name == "reply":
            features.reply(body["id"], body["text"][:1000])
            return {"ok": True}
        elif name == "block":
            store.set_setting("blacklist", store.settings()["blacklist"] + f" {body['id']},")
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
            result = await asyncio.to_thread(act, request.match_info["name"], await request.json())
            return web.json_response(result)
        except Exception as e:
            return web.json_response({"error": str(e)[:300]}, status=400)

    async def index(request):
        return web.FileResponse("app.html")

    app = web.Application()
    app.add_routes([web.get("/", index), web.post("/api/{name}", api)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
