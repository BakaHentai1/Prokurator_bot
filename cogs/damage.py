"""Калькулятор урона: сколько попаданий любым оружием нужно на любую цель (постройки, бункеры, технику, корабли).

Данные — открытый проект AedileBot (assets/aedile, лицензия AGPL-3.0, см. NOTICE.md): 525 целей, 107 видов
оружия, таблица снижения урона, секции бункеров. Код расчёта написан для Прокуратора заново.

/урон оружие цель — подсказки по-русски и по-английски; /бункер — бункерная сеть (ярус, секции, модули).
Кнопка «💥 Урон» в Префектуре — то же в окне: «бункер т3 12 секций 2 пулемёта 1 гаубица».
"""
import difflib
import json
import math
import re
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

ASSETS = Path(__file__).resolve().parent.parent / "assets" / "aedile"


def _load(name: str) -> dict:
    return json.loads((ASSETS / name).read_text(encoding="utf-8"))


TARGETS: dict = _load("Targets.json")
WEAPONS: dict = _load("Weapons.json")
EXTRA = ASSETS.parent / "extra"  # свои дополнения по вики (то, чего нет у Aedile): assets/extra
for _name, _table in (("Targets_extra.json", TARGETS), ("Weapons_extra.json", WEAPONS)):
    try:
        _table.update(json.loads((EXTRA / _name).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
DAMAGE: dict = _load("Damage.json")
BUNKER: dict = _load("Bunker_piece.json")

ARMOR_RU = {
    "LightVehicle": "без брони", "Tier1Tank": "лёгкая броня", "Tier2Tank": "тяжёлая броня",
    "Tier1Structure": "постройка Т1", "Tier2Structure": "постройка Т2", "Tier3Structure": "постройка Т3",
    "Tier2BStructure": "особая Т2", "Tier3BStructure": "особая Т3", "Trench": "траншея",
    "Tier1GarrisonHouse": "гарнизон Т1", "Tier2GarrisonHouse": "гарнизон Т2", "Tier3GarrisonHouse": "гарнизон Т3",
    "Tier1Ship": "корабль", "Tier2Ship": "бронекорабль", "Tier1LargeShip": "большой корабль",
    "Tier1Aircraft": "авиация", "Nomitigation": "без защиты", "Tier0Structure": "постройка Т0",
    "HeavyBuildSite": "стройплощадка",
}
VARIANCE = {"Explosive", "HighExplosive", "AntiTankExplosive", "ArmourPiercing", "Demolition"}  # недолёт до −5 %

# Русские названия → английский запрос (дальше ищется по базе Aedile)
RU_WEAPONS = [
    (r"мин[аыу]?\s*мином[её]т\w*|мином[её]т\w*", "mortar shell"), (r"шрапнел\w*", "shrapnel mortar shell"),
    (r"пурит\w*|purity", "250mm purity"), (r"фь?юри\w*|fury", "250mm fury"), (r"(?<!\d)250(?:\s*mm)?(?!\d)", "250mm purity"),
    (r"шторм\w*|(?<!\d)300(?:\s*mm)?(?!\d)", "300mm"), (r"ап\s*/?\s*рпг|ap\s*/?\s*rpg", "ap rpg"),
    (r"арк\s*/?\s*рпг|arc\s*/?\s*rpg", "arc rpg"), (r"(?<![а-я])рпг", "rpg"), (r"липк\w*|липуч\w*", "sticky bomb"),
    (r"тремол\w*", "tremola"), (r"маммон\w*|хаеш\w*", "mammon"), (r"игни\w*", "ignifist"),
    (r"гидр\w*", "hydra"), (r"аллигатор\w*|сач[еа]л\w*|сатчел\w*", "alligator charge"), (r"хавок\w*", "havoc"),
    (r"бомастон\w*", "bomastone"), (r"харп\w*|граната", "harpa"), (r"варси\w*", "varsi"),
    (r"противотанков\w*\s*мин\w*|пт\s*мин\w*|ат\s*мин\w*", "abisme at-99 mine"), (r"огнем[её]т\w*", "flame ammo"),
    (r"торпед\w*", "quillback torpedo"), (r"(?<![а-я])бт(?![а-я])", "75mm"),
]
RU_TARGETS = [
    (r"малло\w*|малой", "mulloy lpc"), (r"кинг\s*спайр\w*|разведтанк\w*", "king spire"), (r"хайве\w*", "highwayman"),
    (r"чифт\w*", "silverhand chieftain"), (r"фальконер\w*", "balfour falconer"), (r"коллинз\w*", "collins cannon"),
    (r"блэкгард\w*", "ronan blackguard"), (r"блэкстил\w*|фрегат\w*", "blacksteele"), (r"накки", "nakki"),
    (r"каллахан\w*", "callahan"), (r"мерси", "mercy"),
    (r"угл\w*\s*бункер\w*|бункер\w*\s*угл\w*", "bunker corner"), (r"рамп\w*|пандус\w*", "bunker ramp"),
    (r"бункер\w*\s*баз\w*|(?<![а-я])бб(?![а-я])", "bunker base"), (r"бункер\w*", "bunker square"),
    (r"транш\w*|окоп\w*", "trench"), (r"стен\w*", "wall"), (r"ворот\w*", "gate"),
    (r"таун\s*-?\s*холл\w*|(?<![а-я])тх(?![а-я])|таунх\w*|ратуш\w*|мэри\w*|городск\w*\s*центр\w*|(?<![а-я])город\w*",
     "town base town centre"), (r"почт\w*", "town base post office"), (r"школ\w*", "town base school"),
    (r"сейф\s*-?\s*хаус\w*|безопасн\w*\s*дом\w*", "safe house"), (r"гарнизонн?\w*\s*дом\w*|дом\w*\s*гарнизон\w*", "garrison house medium"),
    (r"шторм\s*-?\s*(?:кэнон|канон|пушк|ган)\w*", "storm cannon"), (r"радар\w*", "aerial interceptor array"),
    (r"метеостанц\w*|погодн\w*", "weather station"), (r"подземн\w*\s*крепост\w*", "underground fortress"),
    (r"гараж\w*", "garage"), (r"верф\w*", "shipyard"), (r"сух\w*\s*док\w*", "dry dock"),
    (r"электростанц\w*|силов\w*\s*станц\w*", "power station"), (r"генератор\w*", "power plant"),
    (r"завод\w*\s*материал\w*|материальн\w*", "materials factory"), (r"металлург\w*", "metalworks factory"),
    (r"бетономеш\w*", "concrete mixer"), (r"нефтезавод\w*", "oil refinery"), (r"угольн\w*\s*завод\w*", "coal refinery"),
    (r"боеприпасн\w*\s*завод\w*|патронн\w*\s*завод\w*", "ammunition factory"), (r"нефтевышк\w*|скважин\w*", "oil well"),
    (r"форпост\w*|энкамп\w*", "forward base t1"), (r"(?<![а-я])пт\s*пушк\w*\s*стационар\w*|стационарн\w*\s*пт", "68mm anti-tank cannon emplaced"),
    (r"колюч\w*", "barbed wire wall"), (r"контейнер\w*", "shipping container"), (r"ящик\w*\s*техник\w*", "vehicle crate"),
    (r"ж\s*/?\s*д|рельс\w*|железн\w*\s*дорог\w*", "railway track"), (r"(?<![а-я])мин\w*\s*пол\w*", "abisme at-99 minefield"),
    (r"пулем[её]тн\w*\s*гарнизон\w*|гарнизон\w*\s*пулем[её]т\w*", "machine gun garrison"),
    (r"гаубичн\w*\s*гарнизон\w*|арт\w*\s*гарнизон\w*|хови\w*", "artillery garrison"),
    (r"пт\s*гарнизон\w*|(?<![а-я])атг(?![а-я])", "at gun garrison"), (r"стрелков\w*\s*гарнизон\w*|(?<![а-я])рг(?![а-я])", "rifle garrison"),
    (r"вышк\w*", "watchtower"), (r"обсерват\w*|обс\s*вышк\w*", "observation tower"), (r"полев\w*\s*госпитал\w*", "field hospital"),
    (r"госпитал\w*", "hospital"), (r"фабрик\w*", "factory"), (r"(?<![а-я])мпф", "mass production factory"),
    (r"переработк\w*|рефайнери", "refinery"), (r"сторадж\w*|депо", "storage depot"), (r"сипорт\w*|порт(?![а-я])", "seaport"),
    (r"релик\w*", "medium relic base"), (r"(?<![а-я])кип(?![а-я])", "keep"), (r"мешк\w*", "sandbag wall"),
    (r"зуб\w*\s*дракон\w*|еж\w*", "dragon's teeth"), (r"бетонн\w*\s*фундамент\w*|фундамент\w*", "concrete foundation"),
    (r"(?<![а-я])фоб(?![а-я])", "forward base t1"), (r"мост\w*", "bridge"), (r"интел\w*|(?<![а-я])ик(?![а-я])", "intelligence center"),
    # техника Варденов
    (r"флуд\w*|(?<![а-я])бт(?![а-я])", "battle tank flood"), (r"предатор\w*|супер\s*-?\s*танк\w*", "cullen predator"),
    (r"сильвер\w*", "silverhand mk iv"), (r"аутло\w*", "gallagher outlaw"), (r"девитт?\w*", "devitt mark iii"),
    (r"айронхайд\w*", "ironhide"), (r"вдов\w*|видоу", "noble widow"), (r"о\s*-?\s*брай[еэ]н\w*", "o’brien v.110"),
    (r"ниск\w*", "niska mk i"), (r"стейн\w*", "flood mk ix stain"),
    # техника Колонии
    (r"ланс\w*", "battle tank lance"), (r"хаст\w*", "hasta"), (r"сарисс?\w*", "sarissa"),
    (r"арес\w*", "ares"), (r"фальшион\w*|(?<![а-я])мпт", "falchion"), (r"бардиш\w*", "bardiche"),
    (r"немезис\w*", "nemesis"), (r"спат\w*", "spatha"), (r"хатчет\w*|(?<![а-я])лт(?![а-я])", "hatchet"),
    (r"скорпион\w*|(?<![а-я])жук\w*", "scorpion"), (r"баллист\w*", "ballista"), (r"ксифос\w*|ацешк\w*", "xiphos"),
    (r"танкетк\w*", "tankette"), (r"хоплит\w*", "hoplite"), (r"хаулер\w*|грузовик\w*", "r-1 hauler"),
    (r"мотоцикл\w*", "caster bike"), (r"кран\w*", "mobile auto-crane"),
    # корабли
    (r"эсмин\w*", "conqueror destroyer"), (r"подлодк\w*", "trident"), (r"канонерк\w*|ганбот\w*", "charon"),
    (r"линкор\w*|титан\w*", "titan battleship"), (r"блюфин\w*", "bluefin"), (r"лонгхук\w*", "longhook"), (r"авианос\w*", "poseidon"), (r"фрейтер\w*", "ironship"), (r"барж\w*", "aquatipper"),
    (r"моторк\w*", "motorboat"),
]
HUSK = {"husk", "destroyed", "breached"}


def norm(text: str) -> str:
    t = text.casefold().replace("ё", "е")
    t = re.sub(r"[“”«»\"'’`]", "", t)
    t = re.sub(r"(?<=\d)\s*мм", "mm", t)
    t = re.sub(r"(?<![а-яa-z])т\s*([1-3])(?![0-9])", r"t\1", t)          # «т3» → «t3»
    t = re.sub(r"(?<![a-z])tier\s*([1-3])", r"t\1", t)
    t = re.sub(r"(?<!\d)\.(?!\d)|[(),:;!?/\\\-–—]", " ", t)              # точку внутри чисел (12.7) не трогаем
    return re.sub(r"\s+", " ", t).strip()


def _index(table: dict) -> dict[str, list[str]]:
    out = {}
    for key, v in table.items():
        names = {norm(key), norm(v.get("Name", key))}
        names |= {norm(a) for a in (v.get("Additional Names") or "").split(";") if a.strip()}
        out[key] = [n for n in names if n]
    return out


T_INDEX, W_INDEX = _index(TARGETS), _index(WEAPONS)


def _translate(q: str, table: list) -> str:
    for rx, en in table:
        q2 = re.sub(rx, en, q)
        if q2 != q:
            return norm(q2)
    return q


# Названия из калькулятора материалов (cogs/calc.py, весь его сленг) → записи базы Aedile
CALC_WEAPONS = {
    "762": "7.62mm", "792": "7.92mm", "9mm": "9mm", "8mm": "8mm", "127": "12.7mm", "44": ".44", "buck": "Buckshot",
    "145": "14.5mm", "20mm": "20mm", "30mm": "30mm", "40mm": "40mm", "68mm": "68mm", "120mm": "120mm",
    "150mm": "150mm", "250mm": "250mm “Purity“ Shell", "fury": "250mm “Fury“ Shell", "mortar": "Mortar Shell",
    "cremari": "Mortar Shell", "shrap": "Shrapnel Mortar Shell", "rpg": "RPG", "aprpg": "AP/RPG", "venom": "AP/RPG",
    "bane": "AP/RPG", "arcrpg": "ARC/RPG", "mammon": "Mammon 91-b", "tremola": "Tremola Grenade GPb-1",
    "ignifist": "Ignifist 30", "sticky": "Anti-Tank Sticky Bomb", "bomastone": "Bomastone Grenade",
    "hydra": "Hydra’s Whisper", "havoc": "Havoc Charge Detonator", "detonator": "Havoc Charge Detonator",
    "hullbreaker": "E681-B Hullbreaker Mine", "torpedo": "Quillback Torpedo", "shatter": "Shatter Missile",
    "absol": "Absol Anti-Aircraft Rounds", "aa950": "Anti-Aircraft Shell", "volta": "Volta r.I Repeater ammo",
    "fuscina": "Fuscina pi.I ammo", "pitchgun": "“The Pitch Gun” mc.V ammo", "catara": "Catara mo.II ammo",
    "lamentum": "Lamentum mm.IV ammo", "typhon": "“Typhon” ra.XII ammo", "gast": "12.7mm",
    "flamer": "Flame Backpack Ammo", "flamerammo": "Flame Backpack Ammo", "argenti": "7.62mm",
}
CALC_TARGETS_FIX = {"lance36": "Battle Tank Lance", "hasta": "Battle Tank Destoyer Hasta", "sarissa": "Lance-46 Sarissa",
                    "ballista": 'HC-7 "Ballista"', "doru": "AB-11 “Doru” (MGAPC)", "rig": None, "palaemon": None,
                    "trawler": None, "lampades": None}
_calc_targets: Optional[dict] = None


def _calc_maps() -> tuple[list, dict]:
    """(шаблоны названий калькулятора, ключ калькулятора → запись Aedile)."""
    global _calc_targets
    from cogs import calc
    if _calc_targets is None:
        _calc_targets = {}
        for k, v in list(calc.VEHICLES.items()) + [(k, v) for k, v in calc.MATS.items() if v[0][0] in "⚓🛡"]:
            target = CALC_TARGETS_FIX.get(k, "") if k in CALC_TARGETS_FIX else _resolve(v[0].lstrip("⚓🛡️ "), "t")
            if target in TARGETS:
                _calc_targets["t:" + k] = target
        for k, w in CALC_WEAPONS.items():
            if w in WEAPONS:
                _calc_targets["w:" + k] = w
    pats = [("w:" + k, v[3]) for k, v in calc.DEFAULT.items()] + [("t:" + k, v[2]) for k, v in calc.VEHICLES.items()] \
        + [("t:" + k, v[6]) for k, v in calc.MATS.items()]
    return pats, _calc_targets


def _from_calc(text: str, kind: str) -> Optional[str]:
    from cogs.calc import _rx
    pats, mapping = _calc_maps()
    q = text.casefold()
    best, size = None, 0
    for key, aliases in pats:
        if not key.startswith(kind + ":") or key not in mapping:
            continue
        for a in aliases:
            m = _rx(a).search(q)
            if m and len(m.group(0)) > size:
                best, size = mapping[key], len(m.group(0))
    return best


def resolve(text: str, kind: str) -> Optional[str]:
    """Найти оружие (kind="w") или цель ("t") по тексту — по-русски, по-английски, со сленгом."""
    q0 = norm(text)
    if q0 and _translate(q0, RU_WEAPONS if kind == "w" else RU_TARGETS) == q0:
        found = _from_calc(text, kind)  # сленг калькулятора, если своих русских слов не нашлось
        if found:
            return found
    return _resolve(text, kind)


def _resolve(text: str, kind: str) -> Optional[str]:
    index, ru = (W_INDEX, RU_WEAPONS) if kind == "w" else (T_INDEX, RU_TARGETS)
    q = _translate(norm(text), ru)
    if not q:
        return None
    qt = set(q.split())
    best, best_score = None, 0.0
    for key, names in index.items():
        for n in names:
            if n == q:
                return key
            nt = set(n.split())
            hit = len(qt & nt) + 0.5 * sum(1 for w in qt - nt if any(w in x for x in nt) and len(w) > 2)
            score = hit / len(qt) - 0.01 * len(nt)
            if nt & HUSK and not qt & HUSK:
                score -= 0.5  # остовы — только если о них спросили
            tiers = qt & {"t1", "t2", "t3"}
            if tiers and not tiers & nt and kind == "t" and TARGETS[key].get("ObjectType") != "Multitier_structures":
                score -= 0.4
            if score > best_score:
                best, best_score = key, score
    if best_score >= 0.5:
        return best
    names = {n: k for k, ns in index.items() for n in ns}
    close = difflib.get_close_matches(q, list(names), n=1, cutoff=0.6)
    return names[close[0]] if close else None


def tier_of(text: str) -> Optional[int]:
    m = re.search(r"\bt([1-3])\b", norm(text))
    return int(m.group(1)) if m else None


def hit_damage(weapon: str, armor: str, mult: float = 1.0) -> float:
    w = WEAPONS[weapon]
    cut = float(DAMAGE[w["DamageType"]].get(armor, 0) or 0)
    return float(w["Damage"]) * (1 - cut) * mult


def hits(health: float, dmg: float, variance: bool) -> str:
    if dmg <= 0:
        return "—"
    lo = math.ceil(health / math.ceil(dmg))
    hi = math.ceil(health / math.ceil(dmg * 0.95)) if variance else lo
    return f"{lo}" if hi == lo else f"{lo}–{hi}"


def fmt(n: float) -> str:
    return f"{math.ceil(n):,}".replace(",", " ")


VTIER = {0: (1.25, "прототип: +25 % урона"), 1: (1.0, ""), 2: (0.9, "Т2: −10 % урона"), 3: (0.8, "Т3: −20 % урона")}
NO_UPGRADE = re.compile(r"battle tank|lance|flood|juggernaut|stain|ares|predator|lampades|^bms|bike|motorcycle|train",
                        re.I)


def upgradable(target: str) -> bool:
    """Улучшать на Field Modification Center можно наземную технику и полевые орудия — кроме велосипедов,
    боевых танков, супертанков и техники BMS (вики, Vehicle Tiers). Корабли и авиация — нет."""
    t = TARGETS[target]
    return (t.get("ObjectType") == "Vehicles" and t.get("Mitigation Type") in ("LightVehicle", "Tier1Tank", "Tier2Tank")
            and not NO_UPGRADE.search(target) and not NO_UPGRADE.search(t.get("Name", "")))


def kill_embed(weapon: str, target: str, tier: Optional[int] = None, vtier: int = 1) -> discord.Embed:
    w, t = WEAPONS[weapon], TARGETS[target]
    mult, vnote = VTIER.get(vtier, VTIER[1]) if upgradable(target) else (1.0, "")
    if vtier != 1 and not upgradable(target):
        vnote = "ярус не меняется (эту технику не улучшают)"
    var = w["DamageType"] in VARIANCE
    health = float(t["Health"])
    lines = []
    if t.get("ObjectType") == "Multitier_structures" or not t.get("Mitigation Type") or t["Mitigation Type"] == "None":
        for n in ([tier] if tier else (1, 2, 3)):
            armor = f"Tier{n}GarrisonHouse"
            d = hit_damage(weapon, armor)
            lines.append(f"Т{n}: **{hits(health, d, var)}** попад. · {fmt(d)} за попадание")
        head = f"Прочность **{fmt(health)}** · гарнизон"
    else:
        armor = t["Mitigation Type"]
        d = hit_damage(weapon, armor, mult)
        cut = 1 - d / float(w["Damage"]) if float(w["Damage"]) else 0
        head = f"Прочность **{fmt(health)}** · {ARMOR_RU.get(armor, armor)}" + (f" · {vnote}" if vnote else "")
        if d <= 0 or cut >= 0.99:
            lines.append(f"❌ Почти не берёт: {fmt(max(d, 0))} урона за попадание (−{round(cut * 100)}%).")
        else:
            sign = f"− {round(cut * 100)}%" if cut >= 0 else f"+ {round(-cut * 100)}%"
            lines.append(f"💥 {fmt(d)} за попадание ({fmt(float(w['Damage']))} {sign})")
            lines.append(f"☠️ Уничтожить: **{hits(health, d, var)}**")
            if t.get("ObjectType") == "Vehicles" and t.get("Disable Level") not in (None, "", "0"):
                disable = health * (1.005 - float(t["Disable Level"]))
                lines.append(f"🔧 Вывести из строя: **{hits(disable, d, var)}**")
    name = t.get("Name", target)
    e = discord.Embed(title=f"🎯 {name}", color=discord.Color.dark_red(),
                      description=f"Оружие: **{w.get('Name', weapon)}**\n{head}\n\n" + "\n".join(lines))
    src = "вики (тестовый сервер)" if t.get("Source") or w.get("Source") else "AedileBot (AGPL-3.0)"
    if var:
        e.set_footer(text=f"Разброс: снаряд может недобрать до 5 % урона. Данные — {src}.")
    else:
        e.set_footer(text=f"Данные — {src}.")
    return e


# ---------- бункеры ----------
MODULE_RU = [  # регулярка → модуль из Bunker_piece.json
    (r"пулем[её]т\w*|(?<![a-z])mg(?![a-z])", "mg"), (r"гаубиц\w*|хови\w*|арт\w*", "hg"),
    (r"пт\w*|атг|(?<![a-z])atg(?![a-z])", "atg"), (r"стрелков\w*|(?<![а-я])рг(?![а-я])|винтовоч\w*", "rg"),
    (r"укрыти\w*|шелтер\w*", "shelter"), (r"наблюд\w*|обс\w*", "obs"), (r"медицин\w*|мед\w*", "med"),
    (r"машинн\w*|двигат\w*|engine", "eng"), (r"склад\w*|боеприпас\w*|ammo", "ammo"), (r"рамп\w*|пандус\w*", "ramp"),
]
MODULE_NAMES = {"mg": "пулемётных", "hg": "гаубичных", "atg": "ПТ", "rg": "стрелковых", "shelter": "укрытий",
                "obs": "наблюдательных", "med": "медицинских", "eng": "машинных", "ammo": "складов", "ramp": "рамп"}


def bunker_stats(tier: int, size: int, mods: dict[str, int]) -> tuple[float, float, float]:
    """(прочность сети, доля, которую можно пробить, ремонт в бматах)."""
    i = tier - 1
    size = max(1, size)
    raw, si, repair, used = 0.0, 1.0, 0.0, 0
    for mod, n in mods.items():
        if n <= 0 or mod not in BUNKER:
            continue
        raw += float(BUNKER[mod]["health"][i]) * n
        si *= float(BUNKER[mod]["si"][i]) ** n
        repair += float(BUNKER[mod]["repair"][i]) * n
        used += n
    empty = max(0, size - used)
    raw += float(BUNKER["piece"]["health"][i]) * empty
    si *= float(BUNKER["piece"]["si"][i]) ** empty
    repair += float(BUNKER["piece"]["repair"][i]) * empty
    if size == 1:
        si = 1.0
    width = math.isqrt(size)
    height = math.ceil(size / width)
    outer = 2 * (width + height)
    inner = max(0, (4 * size - outer) // 2)
    if inner + outer:
        si += min(si, 0.15 * inner / (inner + outer))  # связанные стены укрепляют сеть
    return raw * si, max(0.0, 1 - si), repair


def bunker_embed(weapon: str, tier: int, size: int, mods: dict[str, int], wet: Optional[int] = None) -> discord.Embed:
    w = WEAPONS[weapon]
    health, breach, repair = bunker_stats(tier, size, mods)
    mult = max(min(24 / wet, 10), 1) if wet is not None and wet > 0 else (10 if wet == 0 else 1)
    d = hit_damage(weapon, f"Tier{tier}Structure", mult)
    var = w["DamageType"] in VARIANCE
    extra = ", ".join(f"{n} {MODULE_NAMES[m]}" for m, n in mods.items() if n)
    lines = [f"Прочность сети **{fmt(health)}** · уязвимо для бреши {round(breach * 100)}% · ремонт {fmt(repair)} бматов"]
    if wet is not None and tier == 3:
        lines.append(f"💧 Бетон сохнет ({wet} ч): урон ×{mult:.1f}")
    if d <= 0:
        lines.append("❌ Этим оружием бункер не пробить.")
    else:
        lines.append(f"💥 {fmt(d)} за попадание\n☠️ Уничтожить сеть: **{hits(health, d, var)}**")
    e = discord.Embed(title=f"🏰 Бункер Т{tier} · {size} секц." + (f" ({extra})" if extra else ""),
                      color=discord.Color.dark_red(),
                      description=f"Оружие: **{w.get('Name', weapon)}**\n" + "\n".join(lines))
    e.set_footer(text="Связи секций прикинуты по прямоугольнику. Данные — AedileBot (AGPL-3.0).")
    return e


def parse_bunker(text: str) -> Optional[tuple[int, int, dict[str, int], Optional[int]]]:
    """«бункер т3 12 секций 2 пулемёта 1 гаубица мокрый 6» → (ярус, секций, модули, часов сушки)."""
    q = norm(text)
    if not re.search(r"бункер|bunker", q) or not re.search(r"\d+\s*(?:секц|кус|част|piece|клет)", q):
        return None
    tier = tier_of(q) or 3
    size = int(re.search(r"(\d+)\s*(?:секц|кус|част|piece|клет)", q).group(1))
    mods: dict[str, int] = {}
    for m in re.finditer(r"(\d+)\s*([а-яa-z]+(?:\s+[а-яa-z]+)?)", q):
        n, word = int(m.group(1)), m.group(2)
        for rx, mod in MODULE_RU:
            if re.match(rx, word):
                mods[mod] = mods.get(mod, 0) + n
                break
    wet_m = re.search(r"(?:мокр|сохн|влажн|wet)\w*\s*(\d+)|(\d+)\s*ч\w*\s*(?:мокр|сохн|wet)", q)
    wet = int(next(g for g in wet_m.groups() if g)) if wet_m else None
    return tier, max(1, min(size, 200)), mods, wet


def answer(weapon_text: str, target_text: str, vtier: int = 1) -> discord.Embed:
    weapon = weapon_text if weapon_text in WEAPONS else resolve(weapon_text, "w")
    if weapon is None:
        return discord.Embed(color=discord.Color.orange(), description=(
            f"Не нашёл оружие «{weapon_text}».\nПримеры: 120мм, 150мм, пурити, фьюри, 68мм, рпг, сачел, миномёт, 40мм."))
    bunker = parse_bunker(target_text)
    if bunker:
        return bunker_embed(weapon, *bunker)
    target = target_text if target_text in TARGETS else resolve(target_text, "t")
    if target is None:
        tips = [c.name for c in _choices(target_text[:4], "t")[:5]]
        return discord.Embed(color=discord.Color.orange(), description=(
            f"Не нашёл цель «{target_text}».\nПримеры: траншея т3, бункер т2, таунхолл т3, стена т3, флуд, сильвер, эсминец."
            + (f"\nПохожие: {', '.join(tips)}" if tips else "")))
    return kill_embed(weapon, target, tier_of(target_text), vtier)


# Списки для выбора (подпись, запись Aedile). PvE — постройки, PvP — техника, корабли и пехота врага.
PVE_WEAPONS = [
    ("120мм", "120mm"), ("150мм", "150mm"), ("300мм (Storm Cannon)", "300mm"), ("250мм Purity", "250mm “Purity“ Shell"),
    ("250мм Fury", "250mm “Fury“ Shell"), ("Мина миномёта", "Mortar Shell"), ("Сачел (Alligator)", "Alligator Charge"),
    ("Hydra's Whisper", "Hydra’s Whisper"), ("Havoc Charge", "Havoc Charge Detonator"), ("Shatter Missile", "Shatter Missile"),
    ("75мм (БТ)", "75mm"), ("94.5мм", "94.5mm"), ("68мм", "68mm"), ("40мм", "40mm"), ("30мм", "30mm"),
    ("РПГ", "RPG"), ("Тремола", "Tremola Grenade GPb-1"), ("Маммон", "Mammon 91-b"), ("12.7мм", "12.7mm"),
    ("Снаряд гаубичного гарнизона", "Howitzer Garrison Shell"), ("3C-HE ракета", "3C-High Explosive Rocket"),
    ("Огнемёт (танк)", "Flame Ammo"), ("Зажигательная мина", "Incendiary Mortar Shell"),
    ("Береговое орудие", "Coastal Gun Shell"), ("Корабельный снаряд", "Large Ship AI Shell"),
]
PVE_TARGETS = [
    ("Траншея Т1", "Trench (T1)"), ("Траншея Т2", "Trench (T2)"), ("Траншея Т3", "Trench (T3)"),
    ("Бункер Т1 (секция)", "Bunker Square (T1)"), ("Бункер Т2 (секция)", "Bunker Square (T2)"),
    ("Бункер Т3 (секция)", "Bunker Square (T3)"), ("Бункер-база Т2", "Bunker Base (T2)"),
    ("Бункер-база Т3", "Bunker Base (T3)"), ("Стена Т1", "Wall (T1)"), ("Стена Т2", "Wall (T2)"), ("Стена Т3", "Wall (T3)"),
    ("Ратуша (Т1–Т3)", "Town Base (Town Centre)"), ("Почта (Т1–Т3)", "Town Base (Post Office)"),
    ("Сейфхаус", "Safe House"), ("Пулемётный гарнизон Т3", "Machine Gun Garrison (T3)"),
    ("Гаубичный гарнизон Т3", "Artillery Garrison (T3)"), ("ПТ-гарнизон Т3", "AT Gun Garrison (T3)"),
    ("Наблюдательный бункер Т3", "Observation Bunker (T3)"), ("Шторм-пушка", "Storm Cannon 1x1"),
    ("Интел-центр", "Intelligence Center 1x1"), ("Фабрика", "Factory"), ("Склад (Storage Depot)", "Storage Depot"),
    ("Сипорт", "Seaport"), ("Релик (средний)", "Medium Relic Base"), ("Вышка", "Watchtower"),
]
PVP_WEAPONS = [
    ("7.62мм", "7.62mm"), ("7.92мм", "7.92mm"), ("9мм", "9mm"), ("8мм", "8mm"), (".44", ".44"), ("Дробь", "Buckshot"),
    ("12.7мм", "12.7mm"), ("14.5мм", "14.5mm"), ("20мм", "20mm"), ("30мм", "30mm"), ("40мм", "40mm"), ("68мм", "68mm"),
    ("75мм (БТ)", "75mm"), ("94.5мм", "94.5mm"), ("РПГ", "RPG"), ("AP/RPG", "AP/RPG"), ("ARC/RPG", "ARC/RPG"),
    ("Ignifist 30", "Ignifist 30"), ("Липкая бомба", "Anti-Tank Sticky Bomb"), ("Маммон", "Mammon 91-b"),
    ("Тремола", "Tremola Grenade GPb-1"), ("Бомастон", "Bomastone Grenade"), ("ПТ-мина", "Abisme AT-99 Mine"),
    ("120мм", "120mm"), ("150мм", "150mm"),
]
PVP_TARGETS = [
    ("Флуд (БТ)", "Battle Tank Flood"), ("Предатор (супертанк)", "Cullen Predator Mk. III"),
    ("Стейн (БТ-арта)", "Flood Mk. IX Stain"), ("Сильверхенд (МПТ)", "Silverhand - Mk. IV (SvH)"),
    ("Чифтен (МПТ-250)", "Silverhand Chieftain - Mk. VI (SvB)"), ("Аутло (крейсер)", "Gallagher Outlaw Mk. II (Cruiser)"),
    ("Хайвеймен (крейсер)", "Gallagher Highwayman Mk. III"), ("Девитт (ЛТ)", "Devitt Mark III (LT)"),
    ("Айронхайд (ЛТ)", "Devitt Ironhide Mk. IV"), ("Вдова (ПТ-САУ)", "Noble Widow MK. XIV (HTD)"),
    ("Кинг Спайр (разведтанк)", "King Spire Mk. I (MGST)"), ("О'Брайен (бронеавто)", "O’Brien v.110 (AC)"),
    ("Ниска (полугусеничный)", "Niska Mk. I Gun Motor Carriage (HT/MGHT)"), ("Маллой (БТР)", "Mulloy LPC (APC)"),
    ("Грузовик Dunne", "Dunne Transport (Truck)"), ("Джип Drummond", "Drummond 100a (Warden LUV)"),
    ("Пушка Collins 68мм", "Collins Cannon 68mm (FAT)"), ("Ганбот Ronan", "74b-1 Ronan Gunship (GB)"),
    ("Блэкгард (осадный катер)", "81f-f Ronan Blackguard"), ("Фрегат Blacksteele", "Blacksteele"),
    ("Подлодка Nakki", "Nakki Class Submarine"), ("Линкор Callahan", "Callahan Class Battleship"),
    ("Авианосец Mercy", "Mercy"), ("Фальконер 250мм", "Balfour Falconer 250mm"),
    ("Кинг Галлант (30мм разведтанк)", "King Gallant Mk. II (30mm ST)"),
]
QUICK_WEAPONS, QUICK_TARGETS = PVE_WEAPONS, PVE_TARGETS  # для старых ссылок
MODES = {"pve": ("🏰 PvE — постройки", PVE_WEAPONS, PVE_TARGETS, "траншея т3 · ратуша т3 · бункер т3 12 секций 2 пулемёта"),
         "pvp": ("⚔️ PvP — техника, корабли, авиация", PVP_WEAPONS, PVP_TARGETS, "флуд · сильвер · каллахан · фрегат")}


def _quick(items: list, placeholder: str) -> discord.ui.Select:
    return discord.ui.Select(placeholder=placeholder, required=False, options=[
        discord.SelectOption(label=label, value=str(i)) for i, (label, key) in enumerate(items)][:25])


class DamageModal(discord.ui.Modal):
    """Выберите из списка или впишите своё (вписанное важнее)."""

    def __init__(self, mode: str = "pve") -> None:
        title, weapons, targets, hint = MODES.get(mode, MODES["pve"])
        super().__init__(title=f"Калькулятор урона · {mode.upper()}")
        self.weapons = [x for x in weapons if x[1] in WEAPONS]
        self.targets = [x for x in targets if x[1] in TARGETS]
        self.w_pick = _quick(self.weapons, "Выбрать оружие…")
        self.add_item(discord.ui.Label(text="Чем стреляем — из списка", component=self.w_pick))
        self.weapon = discord.ui.TextInput(label="…или впишите оружие", max_length=60, required=False,
                                           placeholder="150мм, пурити, 68мм, рпг, сачел, 40мм…")
        self.add_item(self.weapon)
        self.t_pick = _quick(self.targets, "Выбрать цель…")
        self.add_item(discord.ui.Label(text="По чему — из списка", component=self.t_pick))
        self.target = discord.ui.TextInput(label="…или впишите цель", max_length=100, required=False,
                                           placeholder=hint[:100])
        self.add_item(self.target)
        self.vtier = None
        if mode == "pvp":
            self.vtier = discord.ui.Select(required=False, options=[
                discord.SelectOption(label="Т1 — обычная", value="1", default=True),
                discord.SelectOption(label="Т2 — улучшена (−10 % урона)", value="2"),
                discord.SelectOption(label="Т3 — улучшена (−20 % урона)", value="3"),
                discord.SelectOption(label="Прототип (+25 % урона)", value="0")])
            self.add_item(discord.ui.Label(text="Ярус техники (Field Modification Center)", component=self.vtier))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        w_text = self.weapon.value.strip() or (self.weapons[int(self.w_pick.values[0])][1] if self.w_pick.values else "")
        t_text = self.target.value.strip() or (self.targets[int(self.t_pick.values[0])][1] if self.t_pick.values else "")
        if not w_text or not t_text:
            await interaction.response.send_message("Выберите или впишите и оружие, и цель.", ephemeral=True)
            return
        vt = int(self.vtier.values[0]) if self.vtier is not None and self.vtier.values else 1
        if w_text in WEAPONS and t_text in TARGETS:
            embed = kill_embed(w_text, t_text, vtier=vt)
        else:
            embed = answer(w_text, t_text, vt)
        await interaction.response.send_message(embed=embed, ephemeral=True, delete_after=600)


class DamagePanel(discord.ui.View):
    """Закреплённая панель в ветке «💥 Калькулятор урона»: выбрать PvE или PvP (работает после перезапуска)."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="PvE — постройки", emoji="🏰", style=discord.ButtonStyle.primary, custom_id="dmg:pve")
    async def pve(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(DamageModal("pve"))

    @discord.ui.button(label="PvP — техника и корабли", emoji="⚔️", style=discord.ButtonStyle.danger,
                       custom_id="dmg:pvp")
    async def pvp(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(DamageModal("pvp"))


ModeView = DamagePanel


def mode_embed() -> discord.Embed:
    return discord.Embed(title="💥 Калькулятор урона", color=discord.Color.dark_red(), description=(
        "🏰 **PvE** — траншеи, бункеры, стены, ратуши, гарнизоны, заводы.\n"
        "⚔️ **PvP** — танки, бронетехника, корабли и авиация. Учитывается ярус техники (Т2 −10 %, Т3 −20 %).\n"
        "В окне — выбор из списка или своё название. Для бункерной сети: «бункер т3 12 секций 2 пулемёта»."))


def _choices(current: str, kind: str) -> list[app_commands.Choice]:
    table, index = (WEAPONS, W_INDEX) if kind == "w" else (TARGETS, T_INDEX)
    out, seen = [], set()
    first = resolve(current, kind) if current.strip() else None
    if first:
        out.append(first)
        seen.add(first)
    q = norm(current)
    for key, names in index.items():
        if len(out) >= 25:
            break
        if key not in seen and (not q or any(q in n for n in names)):
            out.append(key)
            seen.add(key)
    return [app_commands.Choice(name=f"{table[k].get('Name', k)}"[:100], value=k) for k in out[:25]]


class Damage(commands.Cog):
    @app_commands.command(name="урон", description="Сколько попаданий нужно: любое оружие по любой цели")
    @app_commands.describe(оружие="150мм, пурити, рпг, 68мм, сачел…", цель="Траншея т3, флуд, таунхолл т3, бункер т2…",
                           ярус_техники="Улучшение техники на Field Modification Center")
    @app_commands.choices(ярус_техники=[app_commands.Choice(name="Т1 — обычная", value=1),
                                        app_commands.Choice(name="Т2 (−10 % урона)", value=2),
                                        app_commands.Choice(name="Т3 (−20 % урона)", value=3),
                                        app_commands.Choice(name="Прототип (+25 % урона)", value=0)])
    async def damage(self, interaction: discord.Interaction, оружие: str, цель: str, ярус_техники: int = 1) -> None:
        if оружие in WEAPONS and цель in TARGETS:
            embed = kill_embed(оружие, цель, tier_of(цель), ярус_техники)
        else:
            embed = answer(оружие, цель, ярус_техники)
        await interaction.response.send_message(embed=embed, ephemeral=True, delete_after=600)

    @damage.autocomplete("оружие")
    async def weapon_complete(self, interaction: discord.Interaction, current: str):
        return _choices(current, "w")

    @damage.autocomplete("цель")
    async def target_complete(self, interaction: discord.Interaction, current: str):
        return _choices(current, "t")

    @app_commands.command(name="бункер", description="Сколько попаданий на бункерную сеть")
    @app_commands.describe(оружие="Чем стреляем", ярус="1, 2 или 3", секций="Всего секций в сети",
                           пулемётных="Пулемётных гарнизонов", гаубичных="Гаубичных гарнизонов",
                           пт="ПТ-гарнизонов", стрелковых="Стрелковых гарнизонов", укрытий="Арт-укрытий",
                           сохнет_часов="Т3 ещё сохнет: сколько часов прошло")
    @app_commands.choices(ярус=[app_commands.Choice(name=f"Т{i}", value=i) for i in (1, 2, 3)])
    async def bunker(self, interaction: discord.Interaction, оружие: str, ярус: int, секций: int,
                     пулемётных: int = 0, гаубичных: int = 0, пт: int = 0, стрелковых: int = 0, укрытий: int = 0,
                     сохнет_часов: Optional[int] = None) -> None:
        weapon = оружие if оружие in WEAPONS else resolve(оружие, "w")
        if weapon is None:
            await interaction.response.send_message(f"Не нашёл оружие «{оружие}».", ephemeral=True)
            return
        mods = {"mg": пулемётных, "hg": гаубичных, "atg": пт, "rg": стрелковых, "shelter": укрытий}
        await interaction.response.send_message(
            embed=bunker_embed(weapon, ярус, max(1, min(секций, 200)), mods, сохнет_часов),
            ephemeral=True, delete_after=600)

    @bunker.autocomplete("оружие")
    async def bunker_weapon_complete(self, interaction: discord.Interaction, current: str):
        return _choices(current, "w")


async def setup(bot: commands.Bot) -> None:
    bot.add_view(DamagePanel())
    await bot.add_cog(Damage())
