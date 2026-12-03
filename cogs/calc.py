"""Калькулятор производства: из «что нужно» в заказе — сколько сырья на заводе и в MPF.

Цены — за ящик на заводе (вики Foxhole, декабрь 2026). После патча правятся командой /цена.
Выключить калькулятор целиком: /калькулятор выкл (строка из карточек пропадает).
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
STATE_FILE = config.DATA_DIR / "calc.json"      # вкл/выкл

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
NUMBER = re.compile(r"(?<![\d.,])(\d{1,4})(?![\d.,]*\s*мм)(?![.,]\d)")


def _load(path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(path, data: dict) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def enabled() -> bool:
    return _load(STATE_FILE).get("on", True)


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
        hit = None
        for key, (_, _, _, aliases) in table.items():
            for a in aliases:
                m = re.search(a, chunk)
                if m and (hit is None or len(m.group(0)) > len(hit[1].group(0))):
                    hit = (key, m)
        if hit is None:
            unknown += 1
            continue
        rest = chunk[:hit[1].start()] + " " + chunk[hit[1].end():]
        n = NUMBER.search(rest)
        if n is None:
            unknown += 1
            continue
        found.append((hit[0], int(n.group(1))))
    return found, unknown


def totals(found: list[tuple[str, int]]) -> dict[str, int]:
    table = prices()
    sums = {r: 0 for r in RES}
    for key, crates in found:
        for r, v in table[key][1].items():
            sums[r] += v * crates
    return sums


def fmt(sums: dict[str, int], factor: float = 1.0) -> str:
    parts = [f"{round(v * factor):,} {RES_NAMES[r]}".replace(",", " ") for r, v in sums.items() if v]
    return " · ".join(parts) or "—"


def order_line(items: str) -> Optional[str]:
    """Строка для карточки заказа (или None, если ничего не распознано / калькулятор выключен)."""
    if not enabled():
        return None
    found, unknown = parse(items)
    if not found:
        return None
    sums = totals(found)
    line = f"🧮 **Сырьё (завод):** {fmt(sums)}"
    if sums["b"]:
        trips = -(-sums["b"] // BMATS_PER_TRUCK)
        line += f" · ~{trips} {'рейс' if trips == 1 else 'рейса' if trips < 5 else 'рейсов'} бматов"
    line += f"\n🏭 **В MPF (по 9 ящиков):** ~{fmt(sums, MPF_FULL_ORDER)}"
    if unknown:
        line += f"\n*не посчитано строк: {unknown}*"
    return line


def is_princeps(member) -> bool:
    return isinstance(member, discord.Member) and (
        member.guild_permissions.administrator or any(r.id == config.PRINCEPS_ROLE_ID for r in member.roles))


class Calc(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="калькулятор", description="Посчитать сырьё по списку (как в заказе) или вкл/выкл")
    @app_commands.describe(список="Например: 25 рубашек, 10 ящиков 7.62", режим="вкл / выкл — строка в заказах")
    @app_commands.choices(режим=[app_commands.Choice(name="включить", value="on"),
                                 app_commands.Choice(name="выключить", value="off")])
    async def calc(self, interaction: discord.Interaction, список: Optional[str] = None,
                   режим: Optional[app_commands.Choice[str]] = None) -> None:
        if режим is not None:
            if not is_princeps(interaction.user):
                await interaction.response.send_message("Только Принцепс.", ephemeral=True)
                return
            _save(STATE_FILE, {"on": режим.value == "on"})
            await refresh_cards(self.bot)
            await interaction.response.send_message(
                "🧮 Калькулятор в заказах " + ("включён." if режим.value == "on" else "выключен."), ephemeral=True)
            return
        if not список:
            table = prices()
            text = "\n".join(f"• {name}: {fmt(cost)} за ящик ({per} шт.)" for name, cost, per, _ in table.values())
            await interaction.response.send_message(
                embed=discord.Embed(title="🧮 Цены завода (за ящик)", description=text[:4000],
                                    color=discord.Color.orange()), ephemeral=True)
            return
        found, unknown = parse(список)
        if not found:
            await interaction.response.send_message("Не распознал ни одной позиции. Пример: `25 рубашек, 10 ящиков 7.62`",
                                                    ephemeral=True)
            return
        table = prices()
        rows = [f"• {table[k][0]} — {n} ящ. → {fmt({r: v * n for r, v in table[k][1].items()})}" for k, n in found]
        sums = totals(found)
        text = "\n".join(rows) + f"\n\n**Итого (завод):** {fmt(sums)}\n**В MPF (по 9 ящиков):** ~{fmt(sums, MPF_FULL_ORDER)}"
        if unknown:
            text += f"\n*не посчитано строк: {unknown}*"
        await interaction.response.send_message(
            embed=discord.Embed(title="🧮 Калькулятор", description=text[:4000], color=discord.Color.orange()),
            ephemeral=True)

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
        await refresh_cards(self.bot)
        await interaction.response.send_message(
            f"✅ {DEFAULT[предмет][0]}: {fmt(data[предмет])} за ящик.", ephemeral=True)

    @price.autocomplete("предмет")
    async def price_items(self, interaction: discord.Interaction, current: str):
        cur = current.casefold()
        return [app_commands.Choice(name=v[0], value=k) for k, v in DEFAULT.items()
                if cur in v[0].casefold() or cur in k][:25]


async def refresh_cards(bot: commands.Bot) -> None:
    """Пересчитать строку калькулятора в карточках открытых заказов."""
    try:
        from cogs import prefecture
        for o in prefecture.db.open_orders():
            await prefecture.refresh_order_card(bot, o)
    except Exception:
        log.exception("Обновление карточек после калькулятора")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Calc(bot))
