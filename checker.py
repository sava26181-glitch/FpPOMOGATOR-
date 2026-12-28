"""Коллажи инвентаря Fortnite по ссылке lzt.market.
pip install requests pillow
Токен API LZT: переменная окружения LZT_TOKEN.
Запуск: python checker.py https://lzt.market/123456/
"""
import io, math, os, re, sys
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
GRADIENTS = {"gold": ((255, 225, 80), (180, 125, 10)), "top": ((255, 80, 100), (130, 10, 45))}
# Золотые = самые редкие, красные = любимые игроками. По убыванию важности.
# Формат: "подпись в названии|другие имена". Названия по-русски или по-английски.
GOLD = ["Black Knight|Чёрный рыцарь", "Renegade Raider", "Aerial Assault Trooper",
        "Skull Trooper", "Ghoul Trooper", "Travis Scott", "Galaxy", "IKONIK", "Glow",
        "Double Helix", "Honor Guard", "Sparkle Specialist", "The Reaper", "Royale Knight",
        "Wonder", "Rogue Agent", "Take the L|Признание поражения", "Floss", "Fresh",
        "Scenario", "The Worm", "Pony Up", "Прямое указание", "Raider's Revenge",
        "Новогоднее поражение", "Поём хором", "Танец урожая", "Оранжевое настроение",
        "Прилив энергии", "Хот марат"]
TOP = ["Leviathan|Leviathan Axe|Левиафан", "Reaper|Коса жнеца", "AC/DC", "Candy Axe",
       "Minty Axe|Minty Pickaxe", "Star Wand", "Reanimated", "Ride the Pony|Верхом на пони",
       "Toosie Slide", "Gangnam Style", "Savage", "Drift", "Midas", "Peely",
       "The Mandalorian", "Kratos", "Lara Croft"]
# Киберспортивные скины (список владельца): полное английское или русское название
ESPORT = [
    "Aura", "Backlash", "Joltara", "Polarity", "Surf Witch", "Focus", "Par Patroller", "Echo",
    "Siren", "Lara Croft", "Lara Croft (2000s)", "Catwoman Comic Book Outfit", "Kor",
    "Undercover Kor", "Zadie", "Shady Zadie", "Dummy", "Crystal", "Scuba Crystal", "Caper",
    "Chani", "Dynamo", "Manic", "Ruby", "Nog Ops", "Frozen Nog Ops", "Jolly Jammer",
    "Match Point", "Rio Grande", "Payback", "Polo Prodigy", "Sandshark Driver", "Chaos Agent",
    "ISO", "Lyric", "Desert Dawn Lyric", "Elite Agent", "Renegade Raider", "Ghoul Trooper",
    "Skull Trooper", "Black Knight", "The Reaper", "Midas", "Pitstop", "Safari", "Mariana",
    "Vix", "Cozy Chomps", "Snow Sniper", "Putrid Playmaker", "Free Kick Maverick",
    "Salty Striker", "Doom Dancer", "Net Protector", "Extinguished Firebrand", "Jolterror",
    "Galaxy Crossfade", "Frankenstein's Bride", "Aniyah", "Spirit Hunter Saeko", "The Widow",
    "Thana the Pale", "Selbi", "Arcane Jinx", "Gutsy Olivia Rodrigo", "Platinum Billie Eilish",
    "Post Malone", "Clix", "Sparx", "Slayer Juice WRLD", "Ice Spice", "Travis Scott", "IKONIK",
    "Chun-Li", "Cammy", "Harley Quinn", "Emma Frost", "Spider-Man (Miles Morales)",
    "Black Cat", "Tony Stark", "Spider-Man (No Way Home)", "Deadpool", "Sub-Zero (MK3)",
    "Ciri", "Kratos", "Psycho Bandit", "Master Chief", "Padmé Amidala", "Calamity", "Lexa",
    "Aida", "Kim Kardashian", "Marge Simpson", "Peter Griffin", "Peely", "Luxe",
    "Marked Marauder", "A Goat", "Headhunter Prime",
]
ESPORT_LABEL = "КИБЕРСПОРТ СКИНЫ"
LAST = {}  # номер аккаунта -> найденные золотые и красные предметы
CELL, COLS, HEAD = 128, 12, 110

def font(size):
    for name in ("arialbd.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size)

def key(name):
    return name.strip().lower().replace("ё", "е")

def gold_first(items, english):
    """Помечает предметы из GOLD и ставит их в начало."""
    rank = {key(n): i for i, row in enumerate(GOLD + TOP) for n in row.split("|")}
    for it in items:
        found = [rank[k] for k in (key(it["name"]), key(english.get(it["id"].lower(), ""))) if k in rank]
        if found:
            it["rank"] = min(found)
            it["rarity"] = "gold" if it["rank"] < len(GOLD) else "top"
    items.sort(key=lambda i: (0, i["rank"]) if "rank" in i else
               (1, ORDER.index(i["rarity"]) if i["rarity"] in ORDER else 9))

def icon(item_id, url, size):
    CACHE.mkdir(exist_ok=True)
    path = CACHE / (re.sub(r"[^\w-]", "_", item_id) + ".png")
    try:
        if not path.exists():
            r = requests.get(url, timeout=30)
            r.raise_for_status()
            path.write_bytes(r.content)
        return Image.open(path).convert("RGBA").resize((size, size))
    except Exception:
        return None

def draw_sheet(items, title, filename):
    """Ширина и высота постоянные: чем меньше предметов, тем крупнее клетки."""
    width = CELL * COLS
    cols = min(COLS, max(3, math.isqrt(max(len(items), 1) - 1) + 1))
    cell = width // cols
    rows = max(1, -(-len(items) // cols))
    k = cell / CELL
    sheet = Image.new("RGB", (width, HEAD + max(width, cell * rows)), "black")
    d = ImageDraw.Draw(sheet)
    d.text((30, 10), str(len(items)), font=font(52), fill="white")
    d.text((30, 70), title, font=font(30), fill="#aaaaaa")
    for i, it in enumerate(items):
        x, y = i % cols * cell, HEAD + i // cols * cell
        d.rectangle([x, y, x + cell - 1, y + cell - 1],
                    fill=COLORS.get(it["rarity"], "#444444"))
        if it["rarity"] in GRADIENTS:
            top, bottom = GRADIENTS[it["rarity"]]
            for dy in range(cell):
                d.line([x, y + dy, x + cell - 1, y + dy],
                       fill=tuple(a + (b - a) * dy // cell for a, b in zip(top, bottom)))
        img = icon(it["id"], it["url"], cell) if it["url"] else None
        if img:
            sheet.paste(img, (x, y), img)
        d.rectangle([x, y + cell - int(24 * k), x + cell - 1, y + cell - 1], fill="#222222")
        size = int(14 * k)
        name = it["name"].upper()
        while size > 8 and d.textlength(name, font=font(size)) > cell - 6:
            size -= 1
        d.text((x + cell / 2, y + cell - int(12 * k)), name, font=font(size),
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
    english = {}
    try:
        r = requests.get(COSMETICS.replace("=ru", "=en"), timeout=60)
        r.raise_for_status()
        english = {c["id"].lower(): c.get("name", "") for c in r.json()["data"]}
    except (requests.RequestException, ValueError, KeyError):
        print("Нет английских названий, золотые ищу только по русским")
    files, gold, esport = [], set(), False
    for field, title, filename in CATEGORIES:
        raw = item.get(field)
        if not raw:
            print(f"Нет поля {field}. Поля в ответе:", ", ".join(item))
            continue
        items = []
        for entry in (raw.values() if isinstance(raw, dict) else raw):
            item_id = entry.get("id", "") if isinstance(entry, dict) else str(entry)
            c = db.get(item_id.lower(), {})
            images = c.get("images", {})
            fallback = entry.get("title", item_id) if isinstance(entry, dict) else item_id
            items.append({"id": item_id, "name": c.get("name") or fallback,
                          "rarity": c.get("rarity", {}).get("value", ""),
                          "url": images.get("icon") or images.get("smallIcon")})
        gold_first(items, english)
        if filename == "skins":
            wanted = {key(n) for n in ESPORT}  # только точное совпадение: "Kor" не "Korra"
            esport = any(key(i["name"]) in wanted or key(english.get(i["id"].lower(), "")) in wanted
                         for i in items)
        gold.update(i["rank"] for i in items if "rank" in i)
        path = os.path.join(out, filename + ".png")
        draw_sheet(items, title, path)
        files.append(path)
    if not files:
        raise ValueError("В ответе нет инвентаря. Поля: " + ", ".join(item))
    LAST[match[1]] = [(GOLD + TOP)[i].split("|")[0] for i in sorted(gold)]
    if esport:
        LAST[match[1]].append(ESPORT_LABEL)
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
                    "url": images.get("icon") or images.get("smallIcon")})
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
