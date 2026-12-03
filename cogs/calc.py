"""Калькулятор производства (отдельно от заказов): кнопка «🧮 Калькулятор» в панели Префектуры.
Вписываешь список — бот отвечает, сколько сырья нужно на заводе и в MPF. Заказ не создаётся.

Цены — за ящик на заводе (вики Foxhole, декабрь 2026). После патча правятся командой /цена.
"""
import json
import logging
import re
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

import config

log = logging.getLogger(__name__)
PRICES_FILE = config.DATA_DIR / "prices.json"   # правки цен

RES = ("b", "e", "h", "r")  # бматы, эматы (explosive powder), хематы (heavy explosive), рматы
RES_NAMES = {"b": "бматов", "e": "эматов", "h": "хематов", "r": "рматов"}
BMATS_PER_TRUCK = 1500       # 15 стаков по 100
MPF_FULL_ORDER = 0.612       # 9 ящиков в MPF: скидка 38.8 %

# ключ: (название, {ресурс: за ящик}, в ящике, [как называют])
DEFAULT: dict[str, tuple] = {
    "762": ("7.62мм", {"b": 80}, 40, [r"7[.,]?62"]),
    "792": ("7.92мм", {"b": 120}, 30, [r"7[.,]?92"]),
    "9mm": ("9мм", {"b": 80}, 40, [r"(?<![\d.,])9\s*мм", r"(?<![\d.,])9\s*mm"]),
    "8mm": ("8мм", {"b": 40}, 40, [r"(?<![\d.,])8\s*мм", r"(?<![\d.,])8\s*mm"]),
    "127": ("12.7мм", {"b": 100}, 20, [r"12[.,]?7(?!\d)"]),
    "44": (".44", {"b": 40}, 40, [r"(?<![\d.,])\.?44(?!\d)"]),
    "buck": ("Дробь", {"b": 80}, 40, [r"дроб", r"buckshot", r"картеч"]),
    "145": ("14.5мм", {"b": 100}, 10, [r"14[.,]?5(?!\d)"]),
    "20mm": ("20мм", {"b": 120}, 5, [r"(?<![\d.,])20\s*мм", r"(?<![\d.,])20\s*mm"]),
    "30mm": ("30мм", {"b": 80, "e": 40}, 20, [r"(?<![\d.,])30\s*мм", r"(?<![\d.,])30\s*mm"]),
    "40mm": ("40мм", {"b": 160, "e": 240}, 20, [r"(?<![\d.,])40\s*мм", r"(?<![\d.,])40\s*mm"]),
    "68mm": ("68мм", {"b": 120, "e": 240}, 20, [r"(?<![\d.,])68\s*мм", r"(?<![\d.,])68\s*mm", r"(?<![\d.,])68(?!\d)"]),
    "120mm": ("120мм", {"b": 120, "h": 10}, 5, [r"(?<![\d.,])120\s*мм", r"(?<![\d.,])120\s*mm"]),
    "150mm": ("150мм", {"b": 120, "h": 60}, 5, [r"(?<![\d.,])150\s*мм", r"(?<![\d.,])150\s*mm"]),
    "250mm": ("250мм Purity", {"b": 120, "h": 100}, 5, [r"(?<![\d.,])250\s*мм", r"purity"]),
    "mortar": ("Мины миномёта", {"b": 60, "e": 70}, 15, [r"мин[аыу]? миномет", r"mortar shell", r"минометн"]),
    "shrap": ("Шрапнель (миномёт)", {"b": 60, "e": 20}, 15, [r"шрапнел", r"shrapnel"]),
    "flare": ("Осветительные (миномёт)", {"b": 60, "e": 15}, 15, [r"осветит", r"flare"]),
    "rpg": ("РПГ", {"b": 60, "e": 90}, 15, [r"(?<![a-zа-я/])рпг(?!\s*ap)", r"(?<![a-z/])rpg(?!\s*ap)"]),
    "aprpg": ("AP/RPG", {"b": 60, "e": 150}, 15, [r"ap\s*/?\s*rpg", r"ар\s*/?\s*рпг"]),
    "mammon": ("Маммон (Mammon 91-b)", {"b": 100, "e": 20}, 20, [r"маммон", r"mammon"]),
    "tremola": ("Тремола (Tremola GPb-1)", {"b": 75, "e": 100}, 20, [r"тремол", r"tremola"]),
    "smoke": ("Дымовые гранаты", {"b": 80}, 15, [r"дымов", r"smoke"]),
    "shirts": ("Рубашки (Soldier Supplies)", {"b": 80}, 10, [r"рубаш", r"рубах", r"shirt", r"soldier suppl"]),
    "bandage": ("Бинты", {"b": 80}, 50, [r"бинт", r"bandage"]),
    "plasma": ("Плазма", {"b": 80}, 50, [r"плазм", r"plasma"]),
    "fak": ("Аптечки (First Aid)", {"b": 60}, 10, [r"аптеч", r"first aid", r"(?<![a-z])fak"]),
    "trauma": ("Травма-киты", {"b": 80}, 10, [r"травм", r"trauma"]),
    "msupp": ("Maintenance Supplies", {"b": 250}, 100, [r"msup", r"maint", r"мсап", r"м\.?\s*сап", r"мейнт"]),
    "gasmask": ("Противогазы", {"b": 160}, 20, [r"противогаз", r"gas mask"]),
    "filter": ("Фильтры", {"b": 100}, 20, [r"фильтр", r"filter"]),
    "sandbag": ("Мешки с песком", {"b": 15}, 5, [r"мешк", r"sandbag"]),
    "wire": ("Колючая проволока", {"b": 15}, 5, [r"колюч", r"barbed"]),
    "beam": ("Балки", {"b": 25}, 5, [r"балк", r"metal beam"]),
    "shovel": ("Лопаты", {"b": 200}, 10, [r"лопат", r"shovel"]),
    "sledge": ("Кувалды", {"b": 200}, 10, [r"кувалд", r"sledge"]),
    "wrench": ("Ключи", {"b": 75}, 5, [r"(?<![а-я])ключ", r"wrench"]),
    "binos": ("Бинокли", {"b": 75}, 5, [r"бинокл", r"binocular"]),
    "radio": ("Рации", {"b": 75}, 5, [r"(?<![а-я])раци", r"(?<![a-z])radio(?! back)"]),
    "tripod": ("Треноги", {"b": 100}, 5, [r"тренож", r"треног", r"tripod"]),
    "bucket": ("Вёдра", {"b": 80}, 50, [r"ведр", r"вёдр", r"bucket"]),
}
# Техника Колонии из Гаража: (название, {ресурс: за машину}, [как называют]). В MPF — ящик из 3 машин.
VEHICLES: dict[str, tuple] = {
    "caster": ('03MM "Caster" (мотоцикл)', {"b": 85}, [r"кастер", r"caster", r"мотоцикл"]),
    "koronides": ('120-68 "Koronides" (пушка)', {"r": 50}, [r"коронид", r"koronides"]),
    "tisiphone": ('30-250 "Tisiphone" (пушка)', {"r": 35}, [r"тисифон", r"tisiphone"]),
    "falchion": ('85K-b "Falchion"', {"r": 135}, [r"фальшион", r"фалчион", r"фальхион", r"falchion"]),
    "bardiche": ('86K-a "Bardiche"', {"r": 165}, [r"бардиш", r"bardiche"]),
    "nemesis": ('90T-v "Nemesis"', {"r": 150}, [r"немезид", r"nemesis"]),
    "ram": ('AA-2 Battering Ram', {"r": 20}, [r"таран", r"battering"]),
    "acheron": ('AB-8 "Acheron"', {"r": 20}, [r"ахерон", r"acheron"]),
    "sagittarii": ('G40 "Sagittarii"', {"r": 20}, [r"сагиттари", r"sagittari"]),
    "hatchet": ('H-5 "Hatchet"', {"r": 115}, [r"хатчет", r"hatchet"]),
    "sagaris": ('HA-1 "Sagaris"', {"r": 125}, [r"сагарис", r"sagaris"]),
    "scorpion": ('HC-2 "Scorpion"', {"r": 100}, [r"скорпион", r"scorpion"]),
    "javelin": ('HH-a "Javelin"', {"r": 55}, [r"джавелин", r"javelin"]),
    "hauler": ('R-1 Hauler (грузовик)', {"b": 100}, [r"(?<![a-zа-я])r-?1(?!\d)", r"грузовик", r"r-1 hauler"]),
    "atlas": ('R-5 "Atlas" Hauler', {"b": 120}, [r"атлас", r"atlas", r"(?<![a-zа-я])r-?5(?!\d)"]),
    "salus": ('R-12 "Salus" (скорая)', {"b": 150}, [r"салус", r"salus", r"скор(ая|ую|ых)", r"амбуланс"]),
    "chariot": ('R-15 "Chariot"', {"b": 100}, [r"чариот", r"колесниц", r"chariot"]),
    "stolon": ('RR-3 "Stolon" (топливо)', {"b": 100}, [r"столон", r"stolon", r"топливозаправ", r"бензовоз"]),
    "actaeon": ('T12 "Actaeon" (танкетка)', {"r": 35}, [r"актеон", r"actaeon", r"танкетк"]),
    "xiphos": ('T3 "Xiphos" (броневик)', {"r": 25}, [r"ксифос", r"xiphos", r"броневик"]),
    "argonaut": ('UV-05a "Argonaut"', {"r": 10}, [r"аргонавт", r"argonaut"]),
    "crane": ('BMS Class 2 (кран)', {"b": 125}, [r"кран", r"crane"]),
    "flatbed": ('BMS Packmule Flatbed', {"r": 30}, [r"платформ", r"flatbed", r"packmule", r"пэкмул"]),
    "rig": ('BMS Universal Assembly Rig', {"b": 100}, [r"assembly rig", r"сборочн"]),
    "junkwagon": ('Rooster Junkwagon', {"b": 100}, [r"junkwagon", r"джанквагон"]),
    "lamploader": ('Rooster Lamploader', {"b": 100}, [r"lamploader"]),
    "tumblebox": ('Rooster Tumblebox', {"b": 100}, [r"tumblebox"]),
}
# Сборочные материалы (Assembly Materials): тир → (где делают, {сырьё: на 1 шт.}, МВт, минут на 1 шт.)
ASSEMBLY = {
    1: ("Материальный завод (Forge)", {"salvage": 15, "coke": 75}, 2, 1),
    2: ("Материальный завод (Forge)", {"salvage": 15, "petrol": 50}, 2, 1),
    3: ("Металлургический (Blast Furnace)", {"cmats": 3, "sulfur": 20}, 5, 2),
    4: ("Металлургический (Blast Furnace)", {"pcmats": 1, "heavy_oil": 66}, 5, 2),
    5: ("Металлургический (Engineering Station)", {"scmats": 3, "coke": 245, "am1": 10, "am2": 10}, 8, 2),
}
RAW_NAMES = {"salvage": "скрапа", "coke": "кокса", "petrol": "л бензина", "cmats": "Cmats", "sulfur": "серы",
             "pcmats": "Processed Cmats", "heavy_oil": "л тяжёлой нефти", "scmats": "стальных Cmats",
             "am1": "AM I", "am2": "AM II"}
ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5}
ASSEMBLY_RE = re.compile(r"(?:assembly(?:\s*mat\w*)?|ассембл\w*|сборочн\w*(?:\s*мат\w*)?|(?<![a-zа-я])am|(?<![a-zа-я])ам)"
                         r"\s*[-.]?\s*(v|iv|iii|ii|i|[1-5])(?![\d.,a-z])"
                         r"|мат\w*\s*([1-5])\s*(?:-?го\s*)?тир\w*|([1-5])\s*(?:-?го\s*)?тир\w*")


def assembly_raw(tier: int, n: int) -> dict[str, int]:
    """Всё сырьё на n штук тира (AM V раскладывается на AM I и II)."""
    out: dict[str, int] = {}
    for k, v in ASSEMBLY[tier][1].items():
        if k in ("am1", "am2"):
            for kk, vv in assembly_raw(1 if k == "am1" else 2, v * n).items():
                out[kk] = out.get(kk, 0) + vv
        else:
            out[k] = out.get(k, 0) + v * n
    return out


def raw_fmt(d: dict[str, int]) -> str:
    return " · ".join(f"{v:,} {RAW_NAMES[k]}".replace(",", " ") for k, v in d.items() if v) or "—"


MPF_STEPS = (0.9, 0.8, 0.7, 0.6, 0.5)  # скидка MPF по ящикам заказа: 10 %, 20 %… 50 %


def mpf_vehicle_cost(per_vehicle: dict[str, int], count: int) -> dict[str, int]:
    """MPF: ящик = 3 машины, заказ до 5 ящиков, скидка растёт с каждым ящиком."""
    crates = -(-count // 3)
    factor = sum(MPF_STEPS[i % 5] for i in range(crates)) * 3
    return {r: round(v * factor) for r, v in per_vehicle.items()}


NUMBER = re.compile(r"(?<![\d.,])(\d{1,4})(?![\d.,]*\s*мм)(?![.,]\d)")


def _load(path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(path, data: dict) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def prices() -> dict[str, tuple]:
    """Цены по умолчанию + правки из /цена."""
    result = dict(DEFAULT)
    for key, cost in _load(PRICES_FILE).items():
        if key in result:
            name, _, per, aliases = result[key]
            result[key] = (name, {r: int(v) for r, v in cost.items() if v}, per, aliases)
    return result


def parse(text: str) -> tuple[list[tuple[str, int]], int]:
    """«25 коробок рубашек, 10 коробок 7.62» → [("shirts", 25), ("762", 10)], нераспознанных строк."""
    table = prices()
    found: list[tuple[str, int]] = []
    unknown = 0
    for chunk in re.split(r"[\n;]+|,(?!\d)", text.casefold()):
        chunk = chunk.strip()
        if not chunk:
            continue
        am = ASSEMBLY_RE.search(chunk)
        if am:
            tier_s = next(g for g in am.groups() if g)
            tier = ROMAN.get(tier_s, None) or int(tier_s)
            rest = chunk[:am.start()] + " " + chunk[am.end():]
            n = NUMBER.search(rest)
            found.append((f"a:{tier}", int(n.group(1)) if n else 1))
            continue
        hit = None
        for key, aliases in [(k, v[3]) for k, v in table.items()] + [("v:" + k, v[2]) for k, v in VEHICLES.items()]:
            for a in aliases:
                m = re.search(a, chunk)
                if m and (hit is None or len(m.group(0)) > len(hit[1].group(0))):
                    hit = (key, m)
        if hit is None:
            unknown += 1
            continue
        rest = chunk[:hit[1].start()] + " " + chunk[hit[1].end():]
        n = NUMBER.search(rest)
        if n is None and not hit[0].startswith("v:"):
            unknown += 1
            continue
        found.append((hit[0], int(n.group(1)) if n else 1))  # технику без числа считаем за 1
    return found, unknown


def totals(found: list[tuple[str, int]]) -> dict[str, int]:
    table = prices()
    sums = {r: 0 for r in RES}
    for key, n in found:
        if key.startswith("a:"):
            continue
        cost = VEHICLES[key[2:]][1] if key.startswith("v:") else table[key][1]
        for r, v in cost.items():
            sums[r] += v * n
    return sums


def fmt(sums: dict[str, int], factor: float = 1.0) -> str:
    parts = [f"{round(v * factor):,} {RES_NAMES[r]}".replace(",", " ") for r, v in sums.items() if v]
    return " · ".join(parts) or "—"


def report(text: str) -> discord.Embed:
    """Ответ калькулятора: по позициям, итог завода и MPF, рейсы бматов."""
    found, unknown = parse(text)
    if not found:
        return discord.Embed(title="🧮 Калькулятор", color=discord.Color.orange(),
                             description="Не распознал ни одной позиции.\nПример: `25 рубашек, 10 ящиков 7.62, 5 ящиков 120мм`")
    table = prices()
    rows, mpf = [], {r: 0 for r in RES}
    asm_raw: dict[str, int] = {}
    asm_time: dict[str, int] = {}
    for k, n in found:
        if k.startswith("a:"):
            tier = int(k[2:])
            where, inputs, mw, minutes = ASSEMBLY[tier]
            rows.append(f"⚙️ Сборочные материалы {'I' * tier if tier < 4 else 'IV' if tier == 4 else 'V'} — {n} шт. → "
                        f"{raw_fmt({kk: v * n for kk, v in inputs.items()})} · {mw} МВт · {where}")
            for kk, v in assembly_raw(tier, n).items():
                asm_raw[kk] = asm_raw.get(kk, 0) + v
            asm_time[where] = asm_time.get(where, 0) + minutes * n
            if tier == 5:  # внутри — по 10 AM I и AM II на кузнице
                forge = ASSEMBLY[1][0]
                asm_time[forge] = asm_time.get(forge, 0) + (10 * ASSEMBLY[1][3] + 10 * ASSEMBLY[2][3]) * n
            continue
        if k.startswith("v:"):
            name, cost, _ = VEHICLES[k[2:]]
            rows.append(f"🚗 {name} — {n} шт. → {fmt({r: v * n for r, v in cost.items()})}")
            for r, v in mpf_vehicle_cost(cost, n).items():
                mpf[r] += v
        else:
            rows.append(f"• {table[k][0]} — {n} ящ. → {fmt({r: v * n for r, v in table[k][1].items()})}")
            for r, v in table[k][1].items():
                mpf[r] += round(v * n * MPF_FULL_ORDER)
    sums = totals(found)
    text = "\n".join(rows) + "\n"
    if any(sums.values()):
        text += f"\n**Итого (завод / гараж):** {fmt(sums)}"
        if sums["b"]:
            trips = -(-sums["b"] // BMATS_PER_TRUCK)
            text += f"\n🚚 ~{trips} {'рейс' if trips == 1 else 'рейса' if trips < 5 else 'рейсов'} грузовика бматов"
        text += f"\n**В MPF:** ~{fmt(mpf)}"
    if asm_raw:
        text += f"\n**Сборочные — всё сырьё:** {raw_fmt(asm_raw)}"
        text += "\n⏱️ " + " · ".join(f"{w}: ~{m} мин" for w, m in asm_time.items())
        if any(k == "a:5" for k, _ in found):
            text += "\n*AM V включает 10 AM I и 10 AM II на штуку — они уже разложены в сырьё*"
    if any(k.startswith("v:") for k, _ in found):
        text += "\n*в MPF техника — целыми ящиками по 3 машины*"
    if unknown:
        text += f"\n*не посчитано строк: {unknown}* — названия смотрите в `/цена`"
    e = discord.Embed(title="🧮 Калькулятор", description=text[:4000], color=discord.Color.orange())
    e.set_footer(text="Снабжение — в ящиках, техника и сборочные — в штуках (MPF: ящик = 3 машины). Только Колония.")
    return e


class CalcModal(discord.ui.Modal, title="🧮 Калькулятор"):
    items = discord.ui.TextInput(label="Что посчитать", style=discord.TextStyle.paragraph, max_length=1000,
                                 placeholder="25 рубашек\n10 ящиков 7.62\n2 хатчета, 3 скорпиона")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(embed=report(self.items.value), ephemeral=True, delete_after=600)


def is_princeps(member) -> bool:
    return isinstance(member, discord.Member) and (
        member.guild_permissions.administrator or any(r.id == config.PRINCEPS_ROLE_ID for r in member.roles))


class Calc(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="калькулятор", description="Посчитать сырьё по списку (заказ не создаётся)")
    @app_commands.describe(список="Например: 25 рубашек, 10 ящиков 7.62")
    async def calc(self, interaction: discord.Interaction, список: Optional[str] = None) -> None:
        if список:
            await interaction.response.send_message(embed=report(список), ephemeral=True, delete_after=600)
        else:
            await interaction.response.send_modal(CalcModal())

    @app_commands.command(name="цена", description="Поправить цену ящика на заводе (после патча)")
    @app_commands.describe(предмет="Что поправить", бматы="Бматы за ящик", эматы="Эматы за ящик",
                           хематы="Хематы за ящик", рматы="Рматы за ящик")
    async def price(self, interaction: discord.Interaction, предмет: str, бматы: int = 0, эматы: int = 0,
                    хематы: int = 0, рматы: int = 0) -> None:
        if not is_princeps(interaction.user):
            await interaction.response.send_message("Только Принцепс.", ephemeral=True)
            return
        if предмет not in DEFAULT:
            await interaction.response.send_message("Выберите предмет из подсказок.", ephemeral=True)
            return
        data = _load(PRICES_FILE)
        data[предмет] = {"b": бматы, "e": эматы, "h": хематы, "r": рматы}
        _save(PRICES_FILE, data)
        await interaction.response.send_message(
            f"✅ {DEFAULT[предмет][0]}: {fmt(data[предмет])} за ящик.", ephemeral=True)

    @price.autocomplete("предмет")
    async def price_items(self, interaction: discord.Interaction, current: str):
        cur = current.casefold()
        return [app_commands.Choice(name=v[0], value=k) for k, v in DEFAULT.items()
                if cur in v[0].casefold() or cur in k][:25]


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Calc(bot))
