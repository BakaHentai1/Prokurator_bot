"""Отрисовка карт: официальные карты гексов и значки Foxhole + раскладка без наложений.

Карты гексов (assets/hexmaps), карта мира (assets/world_hd.jpg, собрана из них) и значки (assets/mapicons)
взяты из официального репозитория War API: github.com/clapfoot/warapi — © Siege Camp, лицензия CC BY-NC 4.0
(некоммерческое использование с указанием авторства; см. assets/mapicons/NOTICE.md).

world_hd.jpg собран по LABELS из warmap.py (гекс 256 px). Если в LABELS добавится гекс — пересобрать картинку.
"""
import functools
import math
import pathlib

ASSETS = pathlib.Path(__file__).resolve().parent.parent / "assets"
WORLD = ASSETS / "world_hd.jpg"
HEXMAPS = ASSETS / "hexmaps"
ICONS = ASSETS / "mapicons"
CREDIT = "карты и значки: Siege Camp (CC BY-NC)"

WR = 128                       # радиус гекса на карте мира, px
WH = WR * math.sqrt(3)
PAD = 8
HEX_W, HEX_H = 1024, 888       # официальная карта гекса

COLONIAL, WARDEN, NEUTRAL = (81, 108, 75), (36, 86, 130), (235, 235, 235)   # цвета из README War API
OURS = "COLONIALS"
GOLD = (240, 196, 60)
DARK = (20, 22, 26)

# тип значка War API → файл (общий, колонисты, стражи)
ICON_FILES = {
    8: ("MapIconForwardBase1", "MapIconForwardBase1Colonial", "MapIconForwardBase1Warden"),
    11: ("MapIconMedical",), 12: ("MapIconVehicle",), 17: ("MapIconManufacturing",), 18: ("MapIconShipyard",),
    19: ("MapIconTechCenter", "MapIconTechCenterColonial", "MapIconTechCenterWarden"),
    20: ("MapIconSalvage",), 21: ("MapIconComponents",), 22: ("MapIconFuel",), 23: ("MapIconSulfur",),
    27: ("MapIconKeep",),
    28: ("MapIconObservationTower", "MapIconObservationTowerColonial", "MapIconObservationTowerWarden"),
    29: ("MapIconFort", "MapIconFortColonial", "MapIconFortWarden"),
    30: ("MapIconTroopShip", "MapIconTroopShipColonial", "MapIconTroopShipWarden"),
    32: ("MapIconSulfurMine",), 33: ("MapIconStorageFacility",), 34: ("MapIconFactory",), 35: ("MapIconSafehouse",),
    37: ("MapIconRocketSite",), 38: ("MapIconSalvageMine",), 39: ("MapIconConstructionYard",),
    40: ("MapIconComponentMine",), 41: ("MapIconOilWell",), 45: ("MapIconRelicBase",), 46: ("MapIconRelicBase",),
    47: ("MapIconRelicBase",), 51: ("MapIconMassProductionFactory",), 52: ("MapIconSeaport",),
    53: ("MapIconCoastalGun",), 54: ("MapIconSoulFactory",), 56: ("MapIconTownBaseTier1",),
    57: ("MapIconTownBaseTier2",), 58: ("MapIconTownBaseTier3",), 59: ("MapIconStormCannon",),
    60: ("MapIconIntelCenter",), 61: ("MapIconCoal",), 62: ("MapIconOilWell",), 70: ("MapIconRocketTarget",),
    71: ("MapIconRocketGroundZero",), 72: ("MapIconRocketSiteWithRocket",), 75: ("MapIconFacilityMineOilRig",),
    83: ("MapIconWeatherStation",), 84: ("MapIconMortarHouse",), 88: ("MapIconAircraftDepot",),
    89: ("MapIconAircraftFactory",), 90: ("MapIconAircraftRadar",), 91: ("MapIconAircraftRunwayT1",),
    92: ("MapIconAircraftRunwayT2",),
}
RESOURCES = {20, 21, 22, 23, 61, 62}      # поля ресурсов — на карте мира не рисуем


def team_color(team):
    return {"COLONIALS": COLONIAL, "WARDENS": WARDEN}.get(team)


@functools.lru_cache(maxsize=512)
def icon(name, size, tint=None):
    """Значок нужного размера; белые значки красятся в цвет команды, как в игре."""
    from PIL import Image, ImageChops
    try:
        img = Image.open(ICONS / f"{name}.png").convert("RGBA")
    except OSError:
        return None
    if tint:
        rgb = Image.new("RGBA", img.size, tint + (255,))
        img = Image.merge("RGBA", ImageChops.multiply(img, rgb).split()[:3] + (img.split()[3],))
    return img.resize((size, size), Image.LANCZOS)


def item_icon(icon_type, team, size):
    files = ICON_FILES.get(icon_type)
    if not files:
        return None
    if team in ("COLONIALS", "WARDENS") and len(files) == 3:
        return icon(files[1] if team == "COLONIALS" else files[2], size)
    return icon(files[0], size, team_color(team))


# ---------- раскладка без наложений ----------

def overlap(a, b):
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


class Layout:
    """Занятые места на картинке: что не помещается — не рисуем (или двигаем подпись)."""

    def __init__(self):
        self.boxes = []

    def free(self, box, slack=0):
        x0, y0, x1, y1 = box
        return all(x1 - slack <= a or x0 + slack >= c or y1 - slack <= b or y0 + slack >= e for a, b, c, e in self.boxes)

    def take(self, box):
        self.boxes.append(box)

    def try_take(self, box, slack=0):
        if self.free(box, slack):
            self.take(box)
            return True
        return False

    def label(self, d, x, y, r, text, fnt, fill=(255, 255, 255), force=True):
        """Подпись рядом с точкой: справа, слева, сверху, снизу — где свободно."""
        if not text:
            return
        l, t, rr, b = d.textbbox((0, 0), text, font=fnt, stroke_width=2)
        tw, th = rr - l, b - t
        spots = [(x + r + 3, y - th / 2), (x - r - 3 - tw, y - th / 2), (x - tw / 2, y - r - 2 - th),
                 (x - tw / 2, y + r + 2)]
        for sx, sy in spots:
            box = (sx, sy, sx + tw, sy + th)
            if self.free(box):
                break
        else:
            if not force:
                return
            sx, sy = spots[0]
            box = (sx, sy, sx + tw, sy + th)
        self.take(box)
        d.text((sx - l, sy - t), text, font=fnt, fill=fill, stroke_width=2, stroke_fill=(0, 0, 0))


def free_spot(taken, x, y, size, bounds):
    """Место для нашего значка: если точка занята другим нашим значком — ближайшее свободное рядом.
    taken: [(x, y, размер)] уже стоящих, пополняется здесь; bounds: (ширина, высота) картинки."""
    def ok(px, py):
        r = size / 2
        return r <= px <= bounds[0] - r and r <= py <= bounds[1] - r and all(
            math.hypot(px - a, py - b) >= (size + s) / 2 + 1 for a, b, s in taken)

    spot = (x, y)
    if any(math.hypot(x - a, y - b) < (size + s) / 2 + 1 for a, b, s in taken):
        ring = ((x + r * math.cos(math.radians(a)), y + r * math.sin(math.radians(a)))
                for angles, far in (((270, 90), 2.7), (range(0, 360, 45), 8))   # сначала столбиком: подписям сбоку свободно
                for r in range(4, int(size * far), 4) for a in angles)
        spot = next((p for p in ring if ok(*p)), spot)
    taken.append((*spot, size))
    return spot


def plan_labels(points, fnt, width):
    """Наши точки и подписи — заранее, чтобы карта (названия, постройки) их обходила.
    points: [(x, y, r, текст, цвет)] → (занятые прямоугольники, [(x, y, текст, цвет)] где писать).
    width — ширина картинки: подпись за край не уходит."""
    from PIL import Image, ImageDraw
    d = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    lay = Layout()
    for x, y, r, _, _ in points:
        lay.take((x - r, y - r, x + r, y + r))
    placed = []
    for x, y, r, text, col in points:
        if not text:
            continue
        l, t, rr, b = d.textbbox((0, 0), text, font=fnt, stroke_width=2)
        tw, th = rr - l, b - t
        spots = [(x + r + 3, y - th / 2), (x - r - 3 - tw, y - th / 2), (x - tw / 2, y - r - 2 - th),
                 (x - tw / 2, y + r + 2)]
        sx, sy = next(((a, c) for a, c in spots if 0 <= a <= width - tw and lay.free((a, c, a + tw, c + th))),
                      (max(0, min(spots[0][0], width - tw)), spots[0][1]))
        lay.take((sx, sy, sx + tw, sy + th))
        placed.append((sx - l, sy - t, text, col))
    return lay.boxes, placed


def draw_labels(d, placed, fnt):
    for x, y, text, col in placed:
        d.text((x, y), text, font=fnt, fill=col, stroke_width=2, stroke_fill=(0, 0, 0))


def paste(img, ic, x, y):
    img.alpha_composite(ic, (int(x - ic.width / 2), int(y - ic.height / 2)))


def badge(img, d, x, y, size, icon_name, ring=GOLD, fill=DARK):
    """Наши объекты: тёмный кружок с золотым кольцом и значком внутри — видно сразу."""
    r = size / 2
    d.ellipse((x - r, y - r, x + r, y + r), fill=fill + (235,), outline=ring, width=max(2, int(size / 10)))
    ic = icon(icon_name, int(size * 0.66))
    if ic is not None:
        paste(img, ic, x, y)


def pin(d, x, y, size, color, letter, fnt):
    """Метка-булавка: цветной кружок с буквой."""
    r = size / 2
    d.ellipse((x - r, y - r, x + r, y + r), fill=color, outline=(255, 255, 255), width=2)
    d.text((x, y), letter, font=fnt, fill=(255, 255, 255), anchor="mm", stroke_width=1, stroke_fill=(0, 0, 0))


# ---------- карта мира ----------

@functools.lru_cache(maxsize=1)
def world_origin():
    from cogs import warmap as W
    xs = [192 * c for c, r in W.LABELS.values()]
    ys = [-WH * r - (WH / 2 if c % 2 else 0) for c, r in W.LABELS.values()]
    return PAD + WR - min(xs), PAD + WH / 2 - min(ys)


def world_center(label):
    from cogs import warmap as W
    c, r = W.LABELS[label]
    ox, oy = world_origin()
    return ox + 192 * c, oy - WH * r - (WH / 2 if c % 2 else 0)


def world_at(label, x, y):
    cx, cy = world_center(label)
    return cx - WR + x * 2 * WR, cy - WH / 2 + y * WH


def world_hexagon(label, shrink=0):
    cx, cy = world_center(label)
    r = WR - shrink
    return [(cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a))) for a in range(0, 360, 60)]


def world_base():
    from PIL import Image
    return Image.open(WORLD).convert("RGBA")


# ---------- карта гекса ----------

def hex_file(label):
    from cogs import warmap as W
    for p in HEXMAPS.glob("*.jpg"):
        if W.label_of(p.stem) == label:
            return p
    return None


@functools.lru_cache(maxsize=8)
def _hex_bg(label):
    from PIL import Image
    p = hex_file(label)
    if p is None:
        return Image.new("RGB", (HEX_W, HEX_H), (40, 42, 46))
    return Image.open(p).convert("RGB")


def hex_base(label, shard="1", width=HEX_W, items=True, grid=True, reserve=()):
    """Гекс крупно: официальная карта, сетка игры A–Q × 1–15, названия и значки из War API.
    → (картинка RGBA, раскладка, функция «доли гекса → пиксели»)."""
    from PIL import ImageDraw, ImageEnhance
    from cogs import warmap as W
    bg = _hex_bg(label)
    img = ImageEnhance.Brightness(bg).enhance(0.92).resize((width, int(width * HEX_H / HEX_W))).convert("RGBA")
    w, h = img.size
    k = w / HEX_W
    d = ImageDraw.Draw(img, "RGBA")
    lay = Layout()
    for box in reserve:   # места под наши метки и подписи — карта их обходит
        lay.take(box)

    def at(x, y):
        return x * w, y * h

    if grid:
        for i in range(1, 17):
            d.line((w * i / 17, 0, w * i / 17, h), fill=(0, 0, 0, 38))
        for j in range(1, 15):
            d.line((0, h * j / 15, w, h * j / 15), fill=(0, 0, 0, 38))
        f_grid = W.font(max(11, int(15 * k)))
        for i in range(17):
            d.text((w * (i + 0.5) / 17, 3), chr(ord("A") + i), font=f_grid, fill=(255, 255, 255, 200), anchor="ma",
                   stroke_width=2, stroke_fill=(0, 0, 0, 160))
        for j in range(15):
            d.text((4, h * (j + 0.5) / 15), str(j + 1), font=f_grid, fill=(255, 255, 255, 200), anchor="lm",
                   stroke_width=2, stroke_fill=(0, 0, 0, 160))

    towns = []
    if items:
        dyn = sorted(W.API.dynamic.get(f"{shard}:{label}", []),
                     key=lambda it: (it.get("iconType") not in W.TOWNS, it.get("iconType") in RESOURCES))
        size = max(18, int(34 * k))
        for it in dyn:
            t = it.get("iconType")
            x, y = at(it["x"], it["y"])
            s = size if t in W.TOWNS else int(size * (0.62 if t in RESOURCES else 0.8))
            box = (x - s / 2, y - s / 2, x + s / 2, y + s / 2)
            if t not in W.TOWNS and not lay.free(box, slack=s * 0.25):
                continue
            ic = item_icon(t, it.get("teamId"), s)
            if ic is None:
                continue
            lay.take(box)
            if it.get("flags", 0) & W.VICTORY:
                r = s / 2 + 4
                d.ellipse((x - r, y - r, x + r, y + r), outline=GOLD, width=max(2, int(4 * k)))
            paste(img, ic, x, y)
            if t in W.TOWNS:
                towns.append((x, y, s))
    f_major, f_minor = W.font(max(13, int(21 * k))), W.font(max(10, int(14 * k)))
    texts = sorted(W.API.static.get(label, []), key=lambda t: t.get("mapMarkerType") != "Major")
    for t in texts:
        x, y = at(t["x"], t["y"])
        major = t.get("mapMarkerType") == "Major"
        fnt = f_major if major else f_minor
        near = next(((tx, ty, s) for tx, ty, s in towns if abs(tx - x) < 30 * k and abs(ty - y) < 30 * k), None)
        if near:   # название города — под значком, а не поверх
            x, y = near[0], near[1] + near[2] / 2 + 2
        l, tp, r, b = d.textbbox((x, y), t["text"], font=fnt, anchor="ma" if near else "mm", stroke_width=2)
        box = (l, tp, r, b)
        if not lay.try_take(box):   # мелкие названия — только где свободно; крупные — если не на наших метках
            if not major or any(overlap(box, rb) for rb in reserve):
                continue
        d.text((x, y), t["text"], font=fnt, anchor="ma" if near else "mm",
               fill=(255, 255, 255) if major else (232, 232, 232), stroke_width=2, stroke_fill=(0, 0, 0))
    return img, lay, at
