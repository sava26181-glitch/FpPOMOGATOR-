"""Коллажи инвентаря Fortnite по ссылке lzt.market.
pip install requests pillow
Токен API LZT: переменная окружения LZT_TOKEN.
Запуск: python checker.py https://lzt.market/123456/
"""
import io, os, re, sys
from pathlib import Path
import requests
from PIL import Image, ImageDraw, ImageFont

LZT = "https://prod-api.lzt.market/{}"
COSMETICS = "https://fortnite-api.com/v2/cosmetics/br?language=ru"
CACHE = Path("cache")
CATEGORIES = [("fortniteSkins", "Скины", "skins"),
              ("fortniteDance", "Эмоции", "emotes"),
              ("fortnitePickaxe", "Кирки", "pickaxes")]
COLORS = {"legendary": "#c9822b", "epic": "#7b3db5", "rare": "#2f78bd",
          "uncommon": "#2b9a3e", "common": "#777777"}
ORDER = list(COLORS)
CELL, COLS, HEAD = 128, 12, 110

def font(size):
    for name in ("arialbd.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size)

def icon(item_id, url):
    CACHE.mkdir(exist_ok=True)
    path = CACHE / (re.sub(r"[^\w-]", "_", item_id) + ".png")
    try:
        if not path.exists():
            r = requests.get(url, timeout=30)
            r.raise_for_status()
            path.write_bytes(r.content)
        return Image.open(path).convert("RGBA").resize((CELL, CELL))
    except Exception:
        return None

def draw_sheet(items, title, filename):
    rows = max(1, -(-len(items) // COLS))
    sheet = Image.new("RGB", (CELL * COLS, HEAD + CELL * rows), "black")
    d = ImageDraw.Draw(sheet)
    d.text((30, 10), str(len(items)), font=font(52), fill="white")
    d.text((30, 70), title, font=font(30), fill="#aaaaaa")
    for i, it in enumerate(items):
        x, y = i % COLS * CELL, HEAD + i // COLS * CELL
        d.rectangle([x, y, x + CELL - 1, y + CELL - 1],
                    fill=COLORS.get(it["rarity"], "#444444"))
        img = icon(it["id"], it["url"]) if it["url"] else None
        if img:
            sheet.paste(img, (x, y), img)
        d.rectangle([x, y + CELL - 24, x + CELL - 1, y + CELL - 1], fill="#222222")
        size = 14
        name = it["name"].upper()
        while size > 8 and d.textlength(name, font=font(size)) > CELL - 6:
            size -= 1
        d.text((x + CELL / 2, y + CELL - 12), name, font=font(size),
               fill="white", anchor="mm")
    sheet.save(filename)
    print("Готово:", filename, len(items))

def run(url, out="."):
    if not os.getenv("LZT_TOKEN"):
        raise ValueError("Не задана переменная LZT_TOKEN")
    match = re.search(r"lzt\.market/(\d+)", url)
    if not match:
        raise ValueError("Неверная ссылка")
    r = requests.get(LZT.format(match[1]), timeout=30,
                     headers={"Authorization": f"Bearer {os.environ['LZT_TOKEN']}"})
    if not r.ok:
        raise ValueError(f"LZT ответил {r.status_code}")
    item = r.json().get("item", {})
    db = requests.get(COSMETICS, timeout=60)
    db.raise_for_status()
    db = {c["id"].lower(): c for c in db.json()["data"]}
    files = []
    for key, title, filename in CATEGORIES:
        raw = item.get(key)
        if not raw:
            print(f"Нет поля {key}. Поля в ответе:", ", ".join(item))
            continue
        items = []
        for entry in (raw.values() if isinstance(raw, dict) else raw):
            item_id = entry.get("id", "") if isinstance(entry, dict) else str(entry)
            c = db.get(item_id.lower(), {})
            images = c.get("images", {})
            fallback = entry.get("title", item_id) if isinstance(entry, dict) else item_id
            items.append({"id": item_id, "name": c.get("name") or fallback,
                          "rarity": c.get("rarity", {}).get("value", ""),
                          "url": images.get("smallIcon") or images.get("icon")})
        items.sort(key=lambda i: ORDER.index(i["rarity"]) if i["rarity"] in ORDER else 9)
        path = os.path.join(out, filename + ".png")
        draw_sheet(items, title, path)
        files.append(path)
    if not files:
        raise ValueError("В ответе нет инвентаря. Поля: " + ", ".join(item))
    return files

def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        run(sys.argv[1])
    except (ValueError, requests.RequestException) as e:
        sys.exit(str(e))

if __name__ == "__main__":
    main()

def run_text(text, out="."):
    """Без токена: ищет названия предметов в скопированном тексте."""
    wanted = {p.strip().lower() for p in re.split(r"[\n\r\t,;|•]+", text) if p.strip()}
    found = {"outfit": {}, "emote": {}, "pickaxe": {}}
    for lang in ("ru", "en"):
        r = requests.get(COSMETICS.replace("=ru", "=" + lang), timeout=60)
        r.raise_for_status()
        for c in r.json()["data"]:
            kind = c.get("type", {}).get("value")
            name = (c.get("name") or "").lower()
            if kind in found and name in wanted:
                images = c.get("images", {})
                found[kind].setdefault(name, {
                    "id": c["id"], "name": c["name"],
                    "rarity": c.get("rarity", {}).get("value", ""),
                    "url": images.get("smallIcon") or images.get("icon")})
    files = []
    for kind, title, filename in (("outfit", "Скины", "skins"),
                                  ("emote", "Эмоции", "emotes"),
                                  ("pickaxe", "Кирки", "pickaxes")):
        items = sorted(found[kind].values(), key=lambda i: ORDER.index(i["rarity"])
                       if i["rarity"] in ORDER else 9)
        if items:
            path = os.path.join(out, filename + ".png")
            draw_sheet(items, title, path)
            files.append(path)
    if not files:
        raise ValueError("Не нашёл ни одного названия. Каждое должно быть с новой строки или через запятую")
    return files
