"""Калькулятор урона артиллерией: сколько снарядов нужно на постройку или технику.

Данные — foxhole.wiki.gg: урон снарядов, тип урона (фугасный HE / сносящий Demolition), прочность целей
и снижение урона по типу брони. Связанные бункеры делят прочность — укажите число секций.
Без учёта: брешь (breach), ремонт во время обстрела, бонус брони Т2/Т3 техники (−10/−20 %), разлёт.
"""
import discord
from discord import app_commands
from discord.ext import commands

# снаряд → (название, урон, тип, штук в ящике)
SHELLS: dict[str, tuple] = {
    "mortar": ("Мина миномёта", 300, "he", 15),
    "120": ("120мм", 400, "he", 5),
    "150": ("150мм", 900, "he", 5),
    "purity": ("250мм Purity", 787, "demo", 5),
    "fury": ("250мм Fury (×2 брешь)", 787, "demo", 5),
    "300": ("300мм (Storm Cannon)", 3000, "he", 0),
}
# броня → доля урона, которая срезается
RESIST: dict[str, dict[str, float]] = {
    "t1": {"he": 0.20, "demo": 0.0}, "t2": {"he": 0.35, "demo": 0.0}, "t3": {"he": 0.75, "demo": 0.0},
    "trench": {"he": 0.97, "demo": 0.0},
    "gh1": {"he": 0.20, "demo": 0.0}, "gh2": {"he": 0.60, "demo": 0.0}, "gh3": {"he": 0.90, "demo": 0.0},
    "heavy": {"he": 0.70, "demo": 0.70}, "light": {"he": 0.70, "demo": 0.70}, "unarmored": {"he": 0.70, "demo": 0.0},
}
RESIST_NAMES = {"t1": "постройка Т1", "t2": "постройка Т2", "t3": "постройка Т3", "trench": "траншея",
                "gh1": "гарнизон Т1", "gh2": "гарнизон Т2", "gh3": "гарнизон Т3",
                "heavy": "тяжёлая броня", "light": "лёгкая броня", "unarmored": "без брони"}
# цель → (название, прочность, броня, [как называют])
TARGETS: dict[str, tuple] = {
    "bunker1": ("Бункер Т1 (секция)", 750, "t1", [r"бункер\w*\s*т?1", r"бункер\w*\s*(?:перв|дерев)"]),
    "bunker2": ("Бункер Т2 (секция)", 2000, "t2", [r"бункер\w*\s*т?2", r"бункер\w*\s*втор"]),
    "bunker3": ("Бункер Т3 (секция)", 3750, "t3", [r"бункер\w*\s*т?3", r"бетон\w*\s*бункер", r"бункер\w*\s*трет"]),
    "base1": ("Бункер-база Т1", 1500, "t1", [r"баз\w*\s*т?1"]),
    "base2": ("Бункер-база Т2", 20000, "t2", [r"баз\w*\s*т?2"]),
    "base3": ("Бункер-база Т3", 40000, "t3", [r"баз\w*\s*т?3"]),
    "trench1": ("Траншея Т1", 1500, "trench", [r"транш\w*\s*т?1", r"окоп\w*\s*т?1"]),
    "trench2": ("Траншея Т2", 1850, "trench", [r"транш\w*\s*т?2", r"окоп\w*\s*т?2"]),
    "trench3": ("Траншея Т3", 3500, "trench", [r"транш\w*\s*т?3", r"окоп\w*\s*т?3"]),
    "wall1": ("Стена / ворота Т1", 500, "t1", [r"(?:стен|ворот)\w*\s*т?1"]),
    "wall2": ("Стена / ворота Т2", 1000, "t2", [r"(?:стен|ворот)\w*\s*т?2"]),
    "wall3": ("Стена / ворота Т3", 3000, "t3", [r"(?:стен|ворот)\w*\s*т?3"]),
    "tc1": ("Таунхолл Т1", 4000, "gh1", [r"(?:таун|тх|town)\w*\s*т?1"]),
    "tc2": ("Таунхолл Т2", 4000, "gh2", [r"(?:таун|тх|town)\w*\s*т?2"]),
    "tc3": ("Таунхолл Т3", 4000, "gh3", [r"(?:таун|тх|town)\w*\s*т?3"]),
    "predator": ("Cullen Predator (супертанк В)", 6000, "heavy", [r"предатор", r"predator", r"супер\s*-?\s*танк"]),
    "flood": ("Flood Mk. I (БТ В)", 3570, "heavy", [r"флуд", r"flood", r"(?<![а-я])бт(?![а-я])"]),
    "silverhand": ("Silverhand Mk. IV (МПТ В)", 2170, "heavy", [r"сильвер", r"silverhand", r"(?<![а-я])мпт"]),
    "outlaw": ("Gallagher Outlaw (крейсер В)", 2065, "heavy", [r"аутло", r"outlaw", r"крейсер", r"gallagher"]),
    "widow": ("Noble Widow (ПТ-САУ В)", 1540, "heavy", [r"вдов", r"widow", r"(?<![а-я])птсау", r"(?<![а-я])тд(?![а-я])"]),
    "ironhide": ("Devitt Ironhide (ЛТ В)", 1560, "heavy", [r"айронхайд", r"ironhide"]),
    "devitt": ("Devitt Mk. III (ЛТ В)", 1365, "heavy", [r"девитт?", r"devitt", r"(?<![а-я])лт(?![а-я])"]),
    "obrien": ("O'Brien (бронеавто В)", 1050, "light", [r"о.?брайен", r"o.?brien", r"бронеавто", r"броневик"]),
    "niska": ("Niska (полугусеничный В)", 1050, "light", [r"ниск", r"niska", r"полугусен", r"(?<![а-я])хт(?![а-я])"]),
}


def calc(target: str, hp: int | None = None, pieces: int = 1) -> discord.Embed:
    name, base_hp, armor, _ = TARGETS[target]
    total = (hp or base_hp) * max(1, pieces)
    lines = []
    for raw_name, dmg, kind, per_crate in SHELLS.values():
        hit = round(dmg * (1 - RESIST[armor][kind]))
        if hit <= 0:
            lines.append(f"**{raw_name}** — не берёт")
            continue
        hits = -(-total // hit)
        crates = f" · {-(-hits // per_crate)} ящ." if per_crate else ""
        lines.append(f"**{raw_name}** — {hit} за попадание → **{hits}** попад.{crates}")
    best = min(SHELLS.values(), key=lambda s: -(-total // max(1, round(s[1] * (1 - RESIST[armor][s[2]])))))
    e = discord.Embed(title=f"💥 {name}", color=discord.Color.dark_red(),
                      description=f"Прочность: **{total:,}**".replace(",", " ")
                                  + (f" ({pieces} × {hp or base_hp})" if pieces > 1 else "")
                                  + f" · броня: {RESIST_NAMES[armor]}\n\n" + "\n".join(lines)
                                  + f"\n\n🎯 Быстрее всего: **{best[0]}**")
    e.set_footer(text="foxhole.wiki.gg · попадания в эпицентр, без ремонта и бреши. "
                      "Связанные бункеры делят прочность — укажите секции.")
    return e


def target_options() -> list[discord.SelectOption]:
    return [discord.SelectOption(label=v[0][:100], value=k, description=f"{v[1]} HP · {RESIST_NAMES[v[2]]}")
            for k, v in TARGETS.items()][:25]


class ArtilleryModal(discord.ui.Modal, title="Урон артиллерией"):
    def __init__(self) -> None:
        super().__init__()
        self.target = discord.ui.Select(placeholder="Цель…", options=target_options())
        self.add_item(discord.ui.Label(text="По чему стреляем", component=self.target))
        self.pieces = discord.ui.TextInput(label="Сколько секций / штук (для бункеров)", required=False,
                                           max_length=3, placeholder="1")
        self.add_item(self.pieces)
        self.hp = discord.ui.TextInput(label="Своя прочность (если знаете)", required=False, max_length=6,
                                       placeholder="например 2500")
        self.add_item(self.hp)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        key = (self.target.values or ["bunker2"])[0]
        pieces = int(self.pieces.value) if self.pieces.value.strip().isdigit() else 1
        hp = int(self.hp.value) if self.hp.value.strip().isdigit() else None
        await interaction.response.send_message(embed=calc(key, hp, pieces), ephemeral=True, delete_after=600)


class Artillery(commands.Cog):
    @app_commands.command(name="урон", description="Сколько снарядов арты нужно на постройку или технику")
    @app_commands.describe(цель="Бункер, траншея, стена, таунхолл, танк…", секций="Связанных секций бункера",
                           прочность="Своя прочность, если знаете")
    async def damage(self, interaction: discord.Interaction, цель: str, секций: int = 1,
                     прочность: int | None = None) -> None:
        if цель not in TARGETS:
            await interaction.response.send_message("Выберите цель из подсказок.", ephemeral=True)
            return
        await interaction.response.send_message(embed=calc(цель, прочность, секций), ephemeral=True,
                                                delete_after=600)

    @damage.autocomplete("цель")
    async def target_complete(self, interaction: discord.Interaction, current: str):
        import re
        cur = current.casefold().strip()
        out = []
        for k, (name, hp, armor, aliases) in TARGETS.items():
            if not cur or cur in name.casefold() or any(re.search(a, cur) for a in aliases):
                out.append(app_commands.Choice(name=f"{name} · {hp} HP"[:100], value=k))
        return out[:25]


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Artillery())
