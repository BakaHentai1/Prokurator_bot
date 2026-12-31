"""🗺 «Табула» — карта фронта из официального War API Foxhole (отрисовка — cogs/mapdraw.py). Перенесена из TRIBUNUS.

Одно сообщение в ветке «Табула» чата «Легион»: города и постройки обеих сторон, линия фронта, бои за час и за сутки, метки
легионеров. Проверка раз в 15 минут, картинка перерисовывается, только когда что-то изменилось (телефон).
Кнопки: слои, приблизить гекс, метка, убрать метку, обновить.
Склады на общей карте не показываются: Секретариум открыт не всем легионерам. Их видит только тот, у кого есть
доступ в Секретариум, — в скрытом ответе «Показать слои…» и «Приблизить гекс» (только общие склады, без паролей).
Нужен Pillow: в Termux — `pkg install python-pillow`. Состояние — cogs/store.py.
"""
import asyncio
import collections
import hashlib
import io
import json
import logging
import re
import time
import unicodedata

import aiohttp
import discord
from discord import ui
from discord.ext import commands, tasks

import config
from cogs import store
from cogs.util import get_thread, has_any, officer, ping_users

log = logging.getLogger("warmap")
THREAD_NAME = "🗺️ Табула"
SHARDS = {"1": ("Able (Live-1)", "https://war-service-live.foxholeservices.com/api"),
          "2": ("Baker (Live-2)", "https://war-service-live-2.foxholeservices.com/api"),
          "3": ("Charlie (Live-3)", "https://war-service-live-3.foxholeservices.com/api")}
SHARD = "1"
CACHE = config.DATA_DIR / "warmap_static.json"
CHANGES = config.DATA_DIR / "warmap_changes.json"

LABELS = {
    "Olavi's Wake": (-6, 1), "Pari Peak": (-5, 1), "Palantine Berm": (-5, 0), "The Oarbreaker Isles": (-5, -1),
    "Kuura Strand": (-4, 2), "The Gutter": (-4, 1), "Fisherman's Row": (-4, 0), "Stema Landing": (-4, -1),
    "Nevish Line": (-3, 1), "Farranac Coast": (-3, 0), "Westgate": (-3, -1), "Origin": (-3, -2),
    "Callum's Cape": (-2, 2), "Stonecradle": (-2, 1), "King's Cage": (-2, 0), "Sableport": (-2, -1),
    "Ash Fields": (-2, -2), "Speaking Woods": (-1, 2), "The Moors": (-1, 1), "The Linn of Mercy": (-1, 0),
    "Loch Mór": (-1, -1), "The Heartlands": (-1, -2), "Red River": (-1, -3), "Basin Sionnach": (0, 3),
    "Reaching Trail": (0, 2), "Callahan's Passage": (0, 1), "Deadlands": (0, 0), "Umbral Wildwood": (0, -1),
    "Great March": (0, -2), "Kalokai": (0, -3), "Howl County": (1, 2), "Viper Pit": (1, 1), "Marban Hollow": (1, 0),
    "The Drowned Vale": (1, -1), "Shackled Chasm": (1, -2), "Acrithia": (1, -3), "Clanshead Valley": (2, 2),
    "Weathered Expanse": (2, 1), "The Clahstra": (2, 0), "Allod's Bight": (2, -1), "Terminus": (2, -2),
    "Morgen's Crossing": (3, 1), "Stlican Shelf": (3, 0), "Endless Shore": (3, -1), "Reaver's Pass": (3, -2),
    "Godcrofts": (4, 1), "Tempest Island": (4, 0), "Wresta": (4, -1), "Onyx": (4, -2), "Lykos Isle": (5, 0),
    "The Fingers": (5, -1), "Tyrant Foothills": (5, -2), "Piper's Enclave": (6, -1),
}
API_ALIASES = {"LinnMercyHex": "The Linn of Mercy", "MooringCountyHex": "The Moors", "OarbreakerHex": "The Oarbreaker Isles",
               "DeadLandsHex": "Deadlands"}
TOWNS = {56, 57, 58, 45, 46, 47, 27}   # городские базы, реликвии, крепость
BUILDINGS = {8, 12, 17, 18, 29, 33, 34, 37, 39, 51, 52, 53, 59, 60, 72, 88, 89, 90, 91, 92}  # заводы, базы, пушки…
FACTORY_ICONS = {12, 17, 18, 34, 39, 51, 89}   # заводы, MPF, нефтезавод, верфь, стройплощадка, авиазавод
BASE_ICONS = {8, 29, 35}                       # передовые базы, форты, гарнизоны
OUR_KINDS = ("factory", "mpf", "base", "facility", "salvage")   # метки «наши заводы и базы» — свой слой
LAYERS = {"base": "Заводы и фронтовые базы", "stock": "Склады (у кого есть доступ)",
          "front": "Активность фронта", "marks": "Метки и разведка", "res": "Ресурсы (поля и шахты)"}
DEFAULT_LAYERS = set(LAYERS) - {"res"}   # ресурсы — только по выбору в «слоях»
RES_ICONS = {20, 21, 23, 61, 62, 32, 38, 40, 75}  # поля salvage/components/sulfur/уголь/нефть и шахты
LAST = {}                                      # последние данные карты — для «слоёв» и «приблизить»
HOT = 3600                               # «горячая точка» — смена владельца за последний час
KINDS = {  # тип метки: значок, название, цвет на карте, буква
    "factory": ("🏭", "Завод", (230, 126, 34), "З"), "mpf": ("📦", "MPF", (241, 196, 15), "M"),
    "facility": ("⛽", "Объект", (26, 188, 156), "О"), "base": ("🛡", "Наша база", (46, 204, 113), "Б"),
    "salvage": ("⛏", "Металлополе", (176, 141, 87), "П"),
    "arty": ("💣", "Арта", (231, 76, 60), "А"), "rally": ("🚩", "Точка сбора", (155, 89, 182), "С"),
    "intel": ("👁", "Разведка (враг)", (255, 70, 70), "!"),
}
INTEL_FADE, INTEL_GONE = 86400, 3 * 86400
LATIN = str.maketrans("АВСЕНКМОРТХавсенкмортх", "ABCEHKMOPTXabcehkmoptx")
VICTORY, SCORCHED = 0x01, 0x10
TEAM = {"COLONIALS": (86, 150, 70), "WARDENS": (45, 100, 180), "NONE": (130, 130, 130)}

LEGEND_H = 44
OUR_ICON = {"factory": "MapIconFactory", "mpf": "MapIconMassProductionFactory", "facility": "MapIconFuel",
            "base": "MapIconForwardBase1", "salvage": "MapIconSalvage"}


def norm(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return re.sub(r"[^a-zа-яё0-9]", "", re.sub(r"hex$", "", text.strip()))


def bare(label):
    """Без «The»: «The Linn of Mercy» → «linnofmercy»."""
    return norm(re.sub(r"^the\s+", "", label, flags=re.I))


def pretty(key):
    return key if key in LABELS else re.sub(r"(?<=[a-z])(?=[A-Z])", " ", key.removesuffix("Hex"))


def label_of(api_name):
    """Имя гекса в API («KingsCageHex») → подпись на карте («King's Cage»)."""
    if api_name in API_ALIASES:
        return API_ALIASES[api_name]
    n = norm(api_name)
    for label in LABELS:
        if n in (norm(label), bare(label)):
            return label
    for label in LABELS:
        if bare(label) and (bare(label) in n or n in norm(label)):
            return label
    return None


def find_hex(text):
    """Что ввёл человек («deadlands», «Callahan», «KingsCageHex») → подпись гекса."""
    if not (text or "").strip():
        return None
    return text.strip() if text.strip() in LABELS else label_of(text.strip())


# ---------- War API ----------

class Api:
    def __init__(self):
        self.etags, self.dynamic, self.owners, self.unknown = {}, {}, {}, []
        try:
            self.static = json.loads(CACHE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.static = {}
        try:
            self.changes = json.loads(CHANGES.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.changes = []

    def hot(self, shard, seconds=HOT):
        edge = time.time() - seconds
        return [c for c in self.changes if c["shard"] == shard and c["ts"] >= edge]

    async def get(self, session, root, path, key=None):
        headers = {"If-None-Match": self.etags[key]} if key and key in self.etags else {}
        async with session.get(root + path, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as r:
            if r.status == 304:
                return None
            r.raise_for_status()
            if key and r.headers.get("ETag"):
                self.etags[key] = r.headers["ETag"]
            return await r.json(content_type=None)

    async def load(self, shard):
        root = SHARDS[shard][1]
        async with aiohttp.ClientSession() as s:
            war = await self.get(s, root, "/worldconquest/war")
            names = await self.get(s, root, "/worldconquest/maps")
            maps = {m: label_of(m) for m in names if not m.startswith("HomeRegion")}
            self.unknown = sorted(m for m, label in maps.items() if label is None)
            maps = {m: label for m, label in maps.items() if label}
            if self.static.get("_war") != f"v3:{shard}:{war.get('warNumber')}":
                self.static = {"_war": f"v3:{shard}:{war.get('warNumber')}"}   # новая война — новые названия
            sem = asyncio.Semaphore(6)

            async def one(m, label):
                async with sem:
                    if label not in self.static:
                        data = await self.get(s, root, f"/worldconquest/maps/{m}/static")
                        self.static[label] = data.get("mapTextItems", [])   # Major — регионы, Minor — места
                    data = await self.get(s, root, f"/worldconquest/maps/{m}/dynamic/public", key=f"{shard}:{m}")
                    if data is not None:
                        self.dynamic[f"{shard}:{label}"] = data.get("mapItems", [])
                        self.track(shard, label, self.dynamic[f"{shard}:{label}"])
            results = await asyncio.gather(*(one(m, label) for m, label in maps.items()), return_exceptions=True)
        try:
            CACHE.write_text(json.dumps(self.static, ensure_ascii=False), encoding="utf-8")
            CHANGES.write_text(json.dumps(self.changes), encoding="utf-8")
        except OSError:
            pass
        errors = sum(isinstance(r, Exception) for r in results)
        return war, {label: self.dynamic.get(f"{shard}:{label}", []) for label in maps.values()}, errors


API = Api()


# ---------- картинка ----------

def font(size):
    from PIL import ImageFont
    for path in ("/system/fonts/Roboto-Regular.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def render(dynamic, stocks, marks=(), hot=(), layers=None):
    """Карта мира на официальных картах гексов, значки как в игре. Сначала ставится важное (наши объекты,
    склады, метки), потом города и постройки — то, что не помещается, не рисуется, чтобы не было каши.
    dynamic: {гекс: mapItems}; stocks: [(номер, гекс, x, y)]; marks: [метка]; hot: [смена владельца]."""
    from PIL import Image, ImageDraw
    import cogs.mapdraw as M
    layers = set(layers or DEFAULT_LAYERS)
    base = M.world_base()
    w, h = base.size
    leg_h = LEGEND_H * (2 if "res" in layers else 1)
    img = Image.new("RGBA", (w, h + leg_h), (24, 26, 30, 255))
    img.paste(base, (0, 0))
    d = ImageDraw.Draw(img, "RGBA")
    lay = M.Layout()
    f_hex, f_num = font(17), font(16)
    now = time.time()

    for name in LABELS:   # границы гексов и названия
        poly = M.world_hexagon(name)
        d.line(poly + [poly[0]], fill=(0, 0, 0, 70), width=1)
    if "front" in layers:   # линия фронта: в гексе есть города обеих сторон
        for name, items in dynamic.items():
            if name in LABELS and {"COLONIALS", "WARDENS"} <= {it.get("teamId") for it in items
                                                              if it.get("iconType") in TOWNS}:
                poly = M.world_hexagon(name, shrink=2)
                d.line(poly + [poly[0]], fill=(200, 30, 30, 200), width=4)
    for name in LABELS:
        cx, cy = M.world_center(name)
        box = d.textbbox((cx, cy - M.WH / 2 + 8), name, font=f_hex, anchor="ma", stroke_width=2)
        lay.take(box)
        d.text((cx, cy - M.WH / 2 + 8), name, font=f_hex, anchor="ma", fill=(255, 255, 255, 215), stroke_width=2,
               stroke_fill=(0, 0, 0, 170))

    if "front" in layers:   # бои: за час — ярко, раньше — бледно (кольца не занимают место)
        for c in hot:
            if c["hex"] in LABELS:
                x, y = M.world_at(c["hex"], c["x"], c["y"])
                if now - c["ts"] < HOT:
                    d.ellipse((x - 15, y - 15, x + 15, y + 15), outline=(255, 50, 20), width=4)
                else:
                    d.ellipse((x - 12, y - 12, x + 12, y + 12), outline=(255, 120, 60, 150), width=2)

    labels = []   # подписи ставим после всех значков
    taken = []    # наши значки: в одном квадрате встают рядом, а не друг на друга

    def place(x, y, s):
        lay.take((x - s / 2, y - s / 2, x + s / 2, y + s / 2))

    if "base" in layers:   # 1. наши заводы и базы из меток
        for m in marks:
            if m["hex"] in LABELS and m["kind"] in OUR_KINDS:
                x, y = M.free_spot(taken, *M.world_at(m["hex"], m["x"], m["y"]), 30, (w, h))
                M.badge(img, d, x, y, 30, OUR_ICON.get(m["kind"], "MapIconFactory"))
                place(x, y, 30)
                labels.append((x, y, 15, f"#{m['id']}", (255, 230, 150)))
    if "stock" in layers:   # 2. наши склады
        for num, name, x, y in stocks:
            x, y = M.free_spot(taken, *M.world_at(name, x, y), 28, (w, h))
            M.badge(img, d, x, y, 28, "MapIconStorageFacility", ring=M.GOLD, fill=(120, 90, 10))
            place(x, y, 28)
            labels.append((x, y, 14, str(num), (255, 225, 120)))
    if "marks" in layers:   # 3. метки и разведка
        for m in marks:
            if m["hex"] not in LABELS or m["kind"] in OUR_KINDS:
                continue
            x, y = M.free_spot(taken, *M.world_at(m["hex"], m["x"], m["y"]), 24, (w, h))
            _, _, col, letter = KINDS.get(m["kind"], KINDS["rally"])
            if m["kind"] == "intel" and now - m["ts"] > INTEL_FADE:
                col = tuple(int(v * 0.5 + 60) for v in col)
            M.pin(d, x, y, 24, col, letter, font(13))
            place(x, y, 24)
            labels.append((x, y, 12, f"#{m['id']}", (255, 255, 255)))

    for x, y, r, text, col in labels:   # подписи наших — до городов, чтобы города их обходили
        lay.label(d, x, y, r, text, f_num, fill=col)

    # 4. города (обе стороны) и наши постройки из War API — только где свободно
    towns, ours = [], []
    for name, items in dynamic.items():
        if name not in LABELS:
            continue
        for it in items:
            t, team = it.get("iconType"), it.get("teamId")
            if t in TOWNS:
                towns.append((name, it))
            elif "base" in layers and team == M.OURS and t in FACTORY_ICONS | BASE_ICONS:
                ours.append((name, it))
    towns.sort(key=lambda p: not p[1].get("flags", 0) & VICTORY)
    res = []
    if "res" in layers:
        res = [(name, it) for name, items in dynamic.items() if name in LABELS for it in items
               if it.get("iconType") in RES_ICONS]
    for group, size in ((towns, 22), (ours, 18), (res, 16)):
        for name, it in group:
            x, y = M.world_at(name, it["x"], it["y"])
            if not lay.try_take((x - size / 2, y - size / 2, x + size / 2, y + size / 2), slack=3):
                continue
            ic = M.item_icon(it["iconType"], it.get("teamId"), size)
            if ic is None:
                continue
            if it.get("flags", 0) & VICTORY:
                d.ellipse((x - size / 2 - 3, y - size / 2 - 3, x + size / 2 + 3, y + size / 2 + 3), outline=M.GOLD,
                          width=3)
            M.paste(img, ic, x, y)

    # легенда — те же значки, что на карте
    lx, ly = 18, h + LEGEND_H // 2
    d.rectangle((0, h, w, h + leg_h), fill=(24, 26, 30))
    f_leg = font(18)

    def leg(draw, text):
        nonlocal lx, ly
        if lx + 34 + d.textlength(text, font=f_leg) > w - 340:   # не влезло — на вторую строку
            lx, ly = 18, ly + LEGEND_H
        draw(lx + 14, ly)
        d.text((lx + 34, ly), text, font=f_leg, fill=(210, 210, 210), anchor="lm")
        lx += 34 + int(d.textlength(text, font=f_leg)) + 30

    leg(lambda x, y: M.badge(img, d, x, y, 28, "MapIconFactory"), "наш завод / база (метка)")
    if stocks:
        leg(lambda x, y: M.badge(img, d, x, y, 26, "MapIconStorageFacility", fill=(120, 90, 10)), "наш склад")
    leg(lambda x, y: M.paste(img, M.item_icon(34, M.OURS, 20), x, y), "постройки колоний")
    leg(lambda x, y: M.paste(img, M.item_icon(57, "COLONIALS", 22), x, y), "город колоний")
    leg(lambda x, y: M.paste(img, M.item_icon(57, "WARDENS", 22), x, y), "город стражей")
    leg(lambda x, y: d.ellipse((x - 12, y - 12, x + 12, y + 12), outline=M.GOLD, width=3), "победный город")
    leg(lambda x, y: d.ellipse((x - 12, y - 12, x + 12, y + 12), outline=(255, 50, 20), width=4), "бой за час")
    if "front" in layers and any(now - c["ts"] >= HOT for c in hot):
        leg(lambda x, y: d.ellipse((x - 12, y - 12, x + 12, y + 12), outline=(255, 120, 60, 150), width=2),
            "бой за сутки")
    leg(lambda x, y: d.line((x - 12, y, x + 12, y), fill=(200, 30, 30), width=4), "линия фронта")
    if "res" in layers:
        for t, text in ((20, "salvage"), (21, "components"), (23, "sulfur"), (61, "уголь"), (62, "нефть")):
            leg(lambda x, y, t=t: M.paste(img, M.item_icon(t, "NONE", 20), x, y), text)
    d.text((w - 12, ly), M.CREDIT, font=font(14), fill=(140, 140, 140), anchor="rm")
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=88)
    buf.seek(0)
    return buf


# ---------- метки ----------

def grid_point(text):
    """«G5k3» / «g 5» → точка в гексе (сетка игры: A–Q × 1–15, клавиатура k1–k9). Иначе None."""
    m = re.fullmatch(r"([a-q])\s*(\d{1,2})\s*(?:k\s*([1-9]))?", (text or "").strip().translate(LATIN).casefold())
    if not m or not 1 <= int(m.group(2)) <= 15:
        return None
    col, row = ord(m.group(1)) - ord("a"), int(m.group(2)) - 1
    kx, ky = 0.5, 0.5
    if m.group(3):  # раскладка как на цифровой клавиатуре: 7 8 9 сверху, 1 2 3 снизу
        k = int(m.group(3)) - 1
        kx, ky = (k % 3 + 0.5) / 3, (2 - k // 3 + 0.5) / 3
    return (col + kx) / 17, (row + ky) / 15


def resolve(hex_, place):
    """Место в гексе: квадрат сетки, название региона или центр гекса. → (x, y, как нашёл)."""
    g = grid_point(place)
    if g:
        return g[0], g[1], "квадрат"
    target = norm(place)
    if target:
        items = sorted(API.static.get(hex_, []), key=lambda t: t.get("mapMarkerType") != "Major")
        for t in items:
            if norm(t["text"]) == target:
                return t["x"], t["y"], t["text"]
        for t in items:
            if target in norm(t["text"]):
                return t["x"], t["y"], t["text"]
    return 0.5, 0.5, None


def marks():
    now = time.time()
    return [m for m in store.get("map_marks", []) if not (m["kind"] == "intel" and now - m["ts"] > INTEL_GONE)]


def save_marks(items):
    store.put("map_marks", items)


def add_mark(**m):
    seq = store.get("map_mark_seq", 0) + 1
    store.put("map_mark_seq", seq)
    m.update(id=seq, ts=int(time.time()))
    save_marks(marks() + [m])
    return m


GRID_RE = re.compile(r"(?<![A-Za-zА-Яа-я])([A-Qa-qАВСЕНКМОРТХавсенкмортх])\s*(\d{1,2})(?:\s*[kк]\s*([1-9]))?(?!\d)")


def parse_place(text):
    """«Фронт, Deadlands, Abandoned Ward» / «Deadlands G5k3» → (гекс, x, y, что нашёл) или None."""
    t = norm(text)
    if not t:
        return None
    label = next((lb for lb in sorted(LABELS, key=lambda lb: -len(bare(lb)))
                  if bare(lb) and (norm(lb) in t or bare(lb) in t)), None)
    if label is None:
        return None
    for m in GRID_RE.finditer(text):   # квадрат сетки — точнее всего
        g = grid_point(m.group(0))
        if g:
            return label, g[0], g[1], m.group(0).strip()
    for part in re.split(r"[,;/·|—–]+", text):
        part = part.strip()
        if not part or find_hex(part) == label or norm(part) in ("фронт", "front", "база"):
            continue
        x, y, how = resolve(label, part)
        if how:
            return label, x, y, how
    return label, 0.5, 0.5, None


def render_point_map(label, x, y, caption, shard="1", color=(255, 60, 60), width=640):
    """Кусок карты: гекс крупно, точка с подписью. Для карточки операции."""
    from PIL import Image, ImageDraw
    import cogs.mapdraw as M
    px, py = x * M.HEX_W, y * M.HEX_H
    cap = (caption or "")[:40]
    tw = font(30).getlength(cap) if cap else 0
    img, lay, at = M.hex_base(label, shard, reserve=[(px - 42, py - 42, px + 42, py + 42),
                                                      (px - tw / 2 - 4, py + 44, px + tw / 2 + 4, py + 82)])
    d = ImageDraw.Draw(img, "RGBA")
    d.ellipse((px - 40, py - 40, px + 40, py + 40), outline=color + (220,), width=6)
    d.ellipse((px - 15, py - 15, px + 15, py + 15), fill=color, outline=(255, 255, 255), width=3)
    if cap:
        d.text((px, py + 46), cap, font=font(30), fill=(255, 255, 255), anchor="mt", stroke_width=4,
               stroke_fill=(0, 0, 0))
    d.text((14, img.height - 14), label, font=font(36), fill=(255, 255, 255), anchor="lb", stroke_width=4,
           stroke_fill=(0, 0, 0))
    img = img.convert("RGB").resize((width, int(img.height * width / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    buf.seek(0)
    return buf


async def place_map(place, caption):
    """Мини-карта места операции (BytesIO) или None, если в тексте нет гекса. Карта фронта ещё не собиралась —
    данные берутся сейчас; нет связи — карточка выходит с картой без названий городов."""
    if parse_place(place) is None:
        return None
    if not API.static:
        try:
            await asyncio.wait_for(API.load(SHARD), 20)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            log.warning("War API не ответил: %r", e)
    label, x, y, _ = parse_place(place)
    return await asyncio.to_thread(render_point_map, label, x, y, caption, SHARD, (220, 60, 60))


def nearest_place(hex_, x, y):
    major = [t for t in API.static.get(hex_, []) if t.get("mapMarkerType") == "Major"]
    best = min(major, key=lambda t: (t["x"] - x) ** 2 + (t["y"] - y) ** 2, default=None)
    return best["text"] if best else pretty(hex_)


def place_stocks():
    """Общие склады → точки на карте. Офицерские и личные сюда не попадают никогда."""
    from cogs import warehouses as W
    rows = [w for w in W.db.all() if w["status"] != "closed" and w["category"] == "general"] if W.db else []
    points = []
    for w in rows:
        name = find_hex(w["region"])
        if name is not None:
            x, y, how = resolve(name, w["coords"] or "")
            points.append((w["id"], name, x, y if how else 0.55))
    return points


def war_text(war, dynamic, shard):
    vic = {"COLONIALS": 0, "WARDENS": 0}
    for items in dynamic.values():
        for it in items:
            if it.get("flags", 0) & VICTORY and it.get("teamId") in vic:
                vic[it["teamId"]] += 1
    start = (war.get("conquestStartTime") or 0) // 1000
    day = f" · день {int((time.time() - start) // 86400) + 1}" if start else ""
    need = war.get("requiredVictoryTowns", "?")
    return (f"Война №{war.get('warNumber', '?')}{day} · шард {SHARDS[shard][0]}\n"
            f"🟢 Колонисты: **{vic['COLONIALS']}** · 🔵 Стражи: **{vic['WARDENS']}** · нужно для победы: {need}")


def mark_line(m):
    return (f"**#{m['id']}** {KINDS[m['kind']][1]} · {pretty(m['hex'])}" + (f" / {m['place']}" if m.get("place") else "")
            + (f" — {m['note'][:60]}" if m.get("note") else "") + (f" · [пост]({m['link']})" if m.get("link") else ""))


async def collect():
    war, dynamic, errors = await API.load(SHARD)
    pins = marks()
    save_marks(pins)          # старая разведка (3+ дня) убирается
    data = {"war": war, "dynamic": dynamic, "errors": errors, "pins": pins, "hot": API.hot(SHARD),
            "day": API.hot(SHARD, 86400)}
    LAST["data"] = data
    return data


def battles(data, rows=6):
    team = {"COLONIALS": "🟢", "WARDENS": "🔵", "NONE": "⚪"}
    lines = [f"{team.get(c['old'], '⚪')}→{team.get(c['new'], '⚪')} {nearest_place(c['hex'], c['x'], c['y'])} "
             f"({pretty(c['hex'])}) <t:{c['ts']}:R>"
             for c in sorted((c for c in data["hot"] if c["icon"] in TOWNS), key=lambda c: -c["ts"])[:rows]]
    others = collections.Counter(pretty(c["hex"]) for c in data["hot"] if c["icon"] not in TOWNS)
    if others:
        lines.append("постройки: " + ", ".join(f"{h} {n}" for h, n in others.most_common(5)))
    return lines


def view_embed(data):
    e = discord.Embed(title="🗺 Табула", color=0x2C3E50, description=war_text(data["war"], data["dynamic"], SHARD))
    pins = data["pins"]
    ours = [m for m in pins if m["kind"] in OUR_KINDS]
    count = collections.Counter()
    for items in data["dynamic"].values():
        for it in items:
            if it.get("teamId") == "COLONIALS":
                count["f"] += it.get("iconType") in FACTORY_ICONS
                count["b"] += it.get("iconType") in BASE_ICONS
    e.add_field(name="Заводы и фронтовые базы", inline=False,
                value=("\n".join(mark_line(m) for m in ours[-10:]) + "\n" if ours else
                       "Наших пока не отмечено — кнопка «Метка».\n")
                + f"-# Колонии на карте: заводов {count['f']}, баз {count['b']}")
    e.add_field(name="Бои за час", value=("\n".join(battles(data)) or "Тихо.")[:1024], inline=False)
    day = collections.Counter(pretty(c["hex"]) for c in data["day"])
    if day:
        e.add_field(name="Бои за сутки", inline=False,
                    value=", ".join(f"{h} {n}" for h, n in day.most_common(12))[:1024])
    rest = [m for m in pins if m["kind"] not in OUR_KINDS]
    if rest:
        e.add_field(name="Метки и разведка", value="\n".join(mark_line(m) for m in rest[-10:])[-1024:],
                    inline=False)
    e.set_footer(text=f"Обновляется при изменениях на фронте (проверка каждые 15 мин){' · без ответа гексов: ' + str(data['errors']) if data['errors'] else ''}"
                  + (f" · нет на карте: {', '.join(API.unknown)}" if API.unknown else ""))
    e.timestamp = discord.utils.utcnow()
    return e


async def build(data):
    e = view_embed(data)
    try:   # бои: за час — ярко, раньше — бледно
        img = await asyncio.to_thread(render, data["dynamic"], [], data["pins"], data["day"])
    except ImportError:
        e.add_field(name="Нет картинки", value="Установи Pillow в Termux: `pkg install python-pillow`", inline=False)
        return e, None
    e.set_image(url="attachment://warmap.jpg")
    return e, discord.File(img, "warmap.jpg")


def render_zoom(label, stocks):
    """Крупно один гекс: официальная карта, сетка игры, города и постройки + наши склады и метки в нём."""
    from PIL import ImageDraw
    import cogs.mapdraw as M
    w, h = M.HEX_W, M.HEX_H
    data = LAST.get("data", {})
    f = font(19)
    ours = []   # (x, y, размер, рисовалка, подпись, цвет)
    for num, name, x, y in stocks:
        if name == label:
            ours.append((x * w, y * h, 40, ("badge", "MapIconStorageFacility", (120, 90, 10)), f"склад {num}",
                         (255, 225, 120)))
    for m in data.get("pins", []):
        if m["hex"] != label:
            continue
        kind = KINDS.get(m["kind"], KINDS["rally"])
        how = ("badge", OUR_ICON.get(m["kind"], "MapIconFactory"), M.DARK) if m["kind"] in OUR_KINDS \
            else ("pin", kind[2], kind[3])
        ours.append((m["x"] * w, m["y"] * h, 42 if m["kind"] in OUR_KINDS else 32, how,
                     f"#{m['id']} {kind[1]}", (255, 255, 255)))   # комментарий — только в списке на доске
    taken = []   # в одном квадрате — рядом, а не друг на друге
    ours = [(*M.free_spot(taken, x, y, s, (w, h)), s, *rest) for x, y, s, *rest in ours]
    boxes, placed = M.plan_labels([(x, y, s / 2, text, col) for x, y, s, _, text, col in ours], f, w)
    img, lay, at = M.hex_base(label, SHARD, reserve=boxes)
    d = ImageDraw.Draw(img, "RGBA")
    for x, y, s, how, _, _ in ours:
        if how[0] == "badge":
            M.badge(img, d, x, y, s, how[1], fill=how[2])
        else:
            M.pin(d, x, y, s, how[1], how[2], font(17))
    M.draw_labels(d, placed, f)
    d.text((img.width - 8, img.height - 6), M.CREDIT, font=font(13), fill=(255, 255, 255, 170), anchor="rb",
           stroke_width=2, stroke_fill=(0, 0, 0, 150))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=88)
    buf.seek(0)
    return buf


# ---------- кнопки ----------

def is_legion(member):
    """Легионер и выше."""
    return officer(member) or has_any(member, {config.MEMBER_ROLE_ID, config.FABRUM_ROLE_ID,
                                               config.CENTURION_ROLE_ID, config.SENATE_ROLE_ID} - {0})


def stocks_for(member):
    from cogs.warehouses import has_access
    return place_stocks() if has_access(member) else []


def can_edit(member, m):
    return officer(member) or m.get("author") == member.id


class MarkModal(ui.Modal, title="📍 Метка на карте"):
    def __init__(self):
        super().__init__()
        self.pick = ui.Select(placeholder="Что отмечаем", options=[
            discord.SelectOption(label=name, value=key, emoji=emoji) for key, (emoji, name, _, _) in KINDS.items()])
        self.hex = ui.TextInput(label="Гекс", placeholder="Deadlands", max_length=40)
        self.place = ui.TextInput(label="Место: регион или квадрат", required=False, max_length=60,
                                  placeholder="Abandoned Ward  или  G5k3")
        self.note = ui.TextInput(label="Описание", style=discord.TextStyle.paragraph, required=False, max_length=400,
                                 placeholder="Что там: завод бмат / 3 танка идут на север / собираемся в 20:00")
        self.add_item(ui.Label(text="Тип метки", component=self.pick))
        for item in (self.hex, self.place, self.note):
            self.add_item(item)

    async def on_submit(self, interaction):
        kind = (self.pick.values or ["rally"])[0]
        hex_ = find_hex(self.hex.value)
        if hex_ is None:
            return await interaction.response.send_message(f"Не нашёл гекс «{self.hex.value}». Пиши как в игре, "
                                                           "по-английски: Deadlands, Kings Cage…", ephemeral=True)
        x, y, how = resolve(hex_, self.place.value)
        place = how if how and how != "квадрат" else self.place.value.strip()
        m = add_mark(kind=kind, hex=hex_, x=x, y=y, place=place, note=self.note.value.strip(),
                     author=interaction.user.id)
        tip = "" if how else "\n❔ Место не распознал, метка в центре гекса. Можно указать квадрат: G5k3."
        await interaction.response.send_message(
            f"✅ Метка **#{m['id']}** {KINDS[kind][0]} {pretty(hex_)} · {place or 'центр гекса'}{tip}\n"
            "Карта обновится через минуту.", ephemeral=True)
        background(refresh(interaction.client, force=True))


class RemovePick(ui.View):
    def __init__(self, items):
        super().__init__(timeout=120)
        self.pick.options = [discord.SelectOption(
            label=f"#{m['id']} {KINDS[m['kind']][1]} · {pretty(m['hex'])}"[:100],
            description=(m.get("note") or m.get("place") or "")[:100] or None, value=str(m["id"]),
            emoji=KINDS[m["kind"]][0]) for m in items[-25:]]
        self.pick.max_values = len(self.pick.options)

    @ui.select(placeholder="Какие метки убрать")
    async def pick(self, interaction, select):
        ids = {int(v) for v in select.values}
        save_marks([m for m in marks() if m["id"] not in ids or not can_edit(interaction.user, m)])
        await interaction.response.edit_message(content=f"🗑 Убрал: {', '.join('#' + v for v in select.values)}",
                                                view=None)
        background(refresh(interaction.client, force=True))


class ZoomModal(ui.Modal, title="Приблизить гекс"):
    hex = ui.TextInput(label="Гекс", placeholder="Deadlands", max_length=40)

    async def on_submit(self, interaction):
        label = find_hex(self.hex.value)
        if label is None:
            return await interaction.response.send_message(f"Не нашёл гекс «{self.hex.value}».", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            img = await asyncio.to_thread(render_zoom, label, stocks_for(interaction.user))
        except ImportError:
            return await interaction.followup.send("Нет Pillow.", ephemeral=True)
        await interaction.followup.send(f"**{label}**", file=discord.File(img, "hex.jpg"), ephemeral=True)


class MapPanel(ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.layers.options = [discord.SelectOption(label=v, value=k) for k, v in LAYERS.items()]
        self.layers.max_values = len(LAYERS)

    async def interaction_check(self, interaction):
        if is_legion(interaction.user):
            return True
        await interaction.response.send_message("⛔ Карта — для легионеров.", ephemeral=True)
        return False

    @ui.select(placeholder="Показать слои…", custom_id="map:layers", row=0)
    async def layers(self, interaction, select):
        data = LAST.get("data")
        if not data:
            return await interaction.response.send_message("Карта ещё собирается, попробуй через минуту.",
                                                           ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            img = await asyncio.to_thread(render, data["dynamic"], stocks_for(interaction.user), data["pins"],
                                          data["day"], set(select.values))
        except ImportError:
            return await interaction.followup.send("Нет Pillow.", ephemeral=True)
        await interaction.followup.send("Слои: " + ", ".join(LAYERS[v] for v in select.values),
                                        file=discord.File(img, "layers.jpg"), ephemeral=True)

    @ui.button(label="Приблизить гекс", emoji="🔍", style=discord.ButtonStyle.primary, custom_id="map:zoom", row=1)
    async def zoom(self, interaction, button):
        await interaction.response.send_modal(ZoomModal())

    @ui.button(label="Метка", emoji="📍", style=discord.ButtonStyle.secondary, custom_id="map:mark", row=1)
    async def mark(self, interaction, button):
        await interaction.response.send_modal(MarkModal())

    @ui.button(label="Убрать метку", emoji="🗑", style=discord.ButtonStyle.secondary, custom_id="map:unmark", row=1)
    async def unmark(self, interaction, button):
        mine = [m for m in marks() if can_edit(interaction.user, m)]
        if not mine:
            return await interaction.response.send_message("Убирать нечего.", ephemeral=True)
        await interaction.response.send_message("Что убрать?", view=RemovePick(mine), ephemeral=True)

    @ui.button(label="Обновить", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="map:refresh", row=2)
    async def again(self, interaction, button):
        await interaction.response.send_message("Обновляю…", ephemeral=True, delete_after=10)
        await refresh(interaction.client, force=True)


# ---------- канал и сообщение ----------

_lock = asyncio.Lock()
_jobs = set()
MAP_VERSION = "1"   # поднять, если поменялась отрисовка карты или кнопки под ней — карта перерисуется


def background(coro):
    job = asyncio.create_task(coro)
    _jobs.add(job)
    job.add_done_callback(_jobs.discard)


def signature(data, embed):
    """Отпечаток всего, что видно на карте и в тексте под ней. Не изменился — картинку заново не рисуем и не грузим."""
    now = time.time()
    dyn = sorted((h, it.get("iconType"), it.get("teamId"), round(it.get("x", 0), 3), round(it.get("y", 0), 3),
                  it.get("flags", 0)) for h, items in data["dynamic"].items() for it in items)
    hot = sorted((c["hex"], round(c["x"], 3), round(c["y"], 3), now - c["ts"] < HOT) for c in data["day"])
    pins = sorted((m["id"], m["kind"], m["hex"], m["x"], m["y"], m["kind"] == "intel" and now - m["ts"] > INTEL_FADE)
                  for m in data["pins"])
    e = embed.to_dict()
    e.pop("timestamp", None)
    blob = json.dumps([MAP_VERSION, dyn, hot, pins, e],
                      sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha1(blob.encode()).hexdigest()


async def map_thread(client):
    """Ветка «🗺️ Табула» в чате «Легион», рядом с калькулятором урона (Павел, 2026-12-31; до этого — отдельный канал).
    Создаётся один раз; удалили вручную — сама не возвращается (снять: убрать map_thread из extras.json).
    Не запираем: в запертой ветке у легионеров серые кнопки."""
    tid = store.get("map_thread")
    if tid:
        return await get_thread(client, tid, unarchive=True)
    from cogs.panels import legion_channel_id
    chat = client.get_channel(legion_channel_id(client))
    if not isinstance(chat, discord.TextChannel):
        log.warning("Чат Легиона не найден — «Табулу» ставить некуда")
        return None
    try:
        thread = await chat.create_thread(name=THREAD_NAME, type=discord.ChannelType.public_thread,
                                          auto_archive_duration=10080, reason="Карта фронта")
    except discord.HTTPException as e:
        log.error("Ветка «Табула» не создана: %s", e)
        return None
    store.put("map_thread", thread.id)
    if store.get("map_message"):   # карта в прежнем канале: когда новая встанет, на её месте будет ссылка
        store.put("map_old", [store.get("map_channel"), store.get("map_message")])
        store.put("map_message", None)
        store.put("map_sign", None)
    return thread


async def leave_link(client, thread):
    """Прежнюю карту заменить ссылкой на ветку. Сам канал «Табула» не трогаем: удаляет его только Павел."""
    old = store.get("map_old")
    if not old or not store.get("map_message"):
        return
    ch = client.get_channel(old[0] or 0)
    if ch is not None:
        view = ui.View()
        view.add_item(ui.Button(label="Открыть карту", url=thread.jump_url))
        try:
            await ch.get_partial_message(old[1]).edit(content="Карта фронта теперь в чате «Легион», в ветке «Табула».",
                                                      embed=None, attachments=[], view=view)
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            log.warning("Ссылка на месте прежней карты: %s", e)
            return
    store.put("map_old", None)


async def call_in(thread):
    """Discord держит в списке каналов только ветки, где человек состоит. Поэтому каждого легионера (и всех, кто выше)
    один раз зовём тихим упоминанием, которое сразу стирается. Кто вышел из ветки сам — не возвращаем."""
    called = set(store.get("map_called", []))
    new = [m.id for m in thread.guild.members
           if not m.bot and m.id not in called and thread.parent.permissions_for(m).view_channel
           and (is_legion(m) or any("патриц" in r.name.casefold() for r in m.roles))]
    for i in range(0, len(new), 40):   # в одно сообщение Discord больше не помещается
        part = new[i:i + 40]
        if await ping_users(thread, part, "карта фронта теперь здесь", silent=True) is None:
            return   # не отправилось — повторим через 15 минут
        called |= set(part)
        store.put("map_called", sorted(called))


async def refresh(client, force=False):
    """force — по кнопке человека: перерисовать в любом случае. По таймеру — только если что-то поменялось."""
    async with _lock:
        ch = await map_thread(client)
        if ch is None:
            return
        try:
            data = await collect()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            log.warning("War API не ответил: %r", e)
            return
        sig = signature(data, view_embed(data))
        mid = store.get("map_message")
        if not force and mid and sig == store.get("map_sign"):
            await leave_link(client, ch)   # если в прошлый раз не вышло
            return   # на фронте и в метках ничего нового — экономим трафик и батарею
        embed, file = await build(data)
        files = [file] if file else []
        if mid:
            try:
                await ch.get_partial_message(mid).edit(embed=embed, attachments=files, view=MapPanel())
                store.put("map_sign", sig)
                await leave_link(client, ch)
                return
            except discord.NotFound:   # удалили вручную — ниже новая
                for f in files:
                    f.reset()
            except discord.HTTPException as e:   # временный сбой: второе сообщение не плодим, повторим позже
                log.warning("Карта не обновилась: %s", e)
                return
        msg = await ch.send(embed=embed, files=files, view=MapPanel(), silent=True)
        store.put("map_message", msg.id)
        store.put("map_sign", sig)
        try:
            await msg.pin(reason="Карта фронта")
        except discord.HTTPException:
            pass
        await leave_link(client, ch)


class WarMap(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_view(MapPanel())
        self.ticker.start()

    async def cog_unload(self):
        self.ticker.cancel()

    @tasks.loop(minutes=15)
    async def ticker(self):
        try:
            await refresh(self.bot)
            thread = await get_thread(self.bot, store.get("map_thread"))
            if thread is not None and store.get("map_message"):
                await call_in(thread)
        except Exception:
            log.exception("Карта фронта")

    @commands.Cog.listener()
    async def on_thread_update(self, before, after):
        if after.id == store.get("map_thread") and after.archived and not after.locked:
            try:
                await after.edit(archived=False)
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_message(self, message):
        """В ветке только карта (выбор Павла: пишет один бот). Кто управляет ветками — может писать."""
        if message.author.bot or message.guild is None or message.is_system() \
                or message.channel.id != store.get("map_thread") \
                or message.channel.permissions_for(message.author).manage_threads:
            return
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    @ticker.before_loop
    async def before(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(WarMap(bot))
