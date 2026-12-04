"""Калькулятор производства (отдельно от заказов): кнопка «🧮 Калькулятор» в панели Префектуры.
Вписываешь список — бот отвечает, сколько сырья нужно на заводе и в MPF. Заказ не создаётся.

Цены — за ящик на заводе (вики Foxhole, декабрь 2026). После патча правятся командой /цена.
"""
import json
import logging
import functools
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
    "30mm": ("30мм", {"b": 80, "e": 40}, 20, [r"(?<![\d.,])30\s*мм", r"(?<![\d.,])30\s*mm", r"(?<![\d.,])30-?к[аиуо]", r"тридцатк"]),
    "40mm": ("40мм", {"b": 160, "e": 240}, 20, [r"(?<![\d.,])40\s*мм", r"(?<![\d.,])40\s*mm", r"сороковк"]),
    "68mm": ("68мм", {"b": 120, "e": 240}, 20, [r"(?<![\d.,])68\s*мм", r"(?<![\d.,])68\s*mm", r"(?<![\d.,])68(?!\d)"]),
    "120mm": ("120мм", {"b": 120, "h": 10}, 5, [r"(?<![\d.,])120\s*мм", r"(?<![\d.,])120\s*mm", r"(?<![\d.,])120-?к[аиуо]"]),
    "150mm": ("150мм", {"b": 120, "h": 60}, 5, [r"(?<![\d.,])150\s*мм", r"(?<![\d.,])150\s*mm", r"(?<![\d.,])150-?к[аиуо]"]),
    "250mm": ("250мм Purity", {"b": 120, "h": 100}, 5, [r"(?<![\d.,])250\s*мм", r"purity"]),
    "mortar": ("Мины миномёта", {"b": 60, "e": 70}, 15, [r"мин[аыу]?\s*мином[её]т\w*", r"mortar shell", r"мином[её]тн\w*\s*(?:мин|снаряд)"]),
    "shrap": ("Шрапнель (миномёт)", {"b": 60, "e": 20}, 15, [r"шрапнел", r"shrapnel"]),
    "flare": ("Осветительные (миномёт)", {"b": 60, "e": 15}, 15, [r"осветит", r"flare"]),
    "rpg": ("РПГ", {"b": 60, "e": 90}, 15, [r"(?<![a-zа-я/])рпг(?!\s*ap)", r"(?<![a-z/])rpg(?!\s*ap)"]),
    "aprpg": ("AP/RPG", {"b": 60, "e": 150}, 15, [r"ap\s*/?\s*rpg", r"ар\s*/?\s*рпг"]),
    "mammon": ("Маммон (Mammon 91-b)", {"b": 100, "e": 20}, 20, [r"маммон", r"mammon", r"хаеш", r"ха-?е(?![а-я])"]),
    "tremola": ("Тремола (Tremola GPb-1)", {"b": 75, "e": 100}, 20, [r"тремол", r"tremola"]),
    "smoke": ("Дымовые гранаты", {"b": 80}, 15, [r"дымов\w*\s*гранат\w*", r"дымов", r"(?<![а-я])дым(?![а-я]*\s*мин)", r"smoke"]),
    "shirts": ("Рубашки (Soldier Supplies)", {"b": 80}, 10, [r"рубаш", r"рубах", r"shirt", r"soldier suppl"]),
    "bandage": ("Бинты", {"b": 80}, 50, [r"бинт", r"bandage"]),
    "plasma": ("Плазма", {"b": 80}, 50, [r"плазм", r"plasma"]),
    "fak": ("Аптечки (First Aid)", {"b": 60}, 10, [r"аптеч", r"мед\s*-?\s*кит", r"first aid", r"(?<![a-z])fak"]),
    "trauma": ("Травма-киты", {"b": 80}, 10, [r"травм", r"trauma"]),
    "msupp": ("Maintenance Supplies", {"b": 250}, 100, [r"msup", r"msap", r"maint", r"мсап", r"м\.?\s*сап", r"мейнт", r"фляш"]),
    "gasmask": ("Противогазы", {"b": 160}, 20, [r"противогаз", r"газ\s*мас", r"gas\s*mask"]),
    "filter": ("Фильтры", {"b": 100}, 20, [r"фильтр", r"filter"]),
    "sandbag": ("Мешки с песком", {"b": 15}, 5, [r"мешк", r"sandbag"]),
    "wire": ("Колючая проволока", {"b": 15}, 5, [r"колюч", r"barbed"]),
    "beam": ("Балки", {"b": 25}, 5, [r"бал(?:к|ок)", r"metal beam"]),
    "shovel": ("Лопаты", {"b": 200}, 10, [r"лопат", r"shovel"]),
    "sledge": ("Кувалды", {"b": 200}, 10, [r"кувалд", r"sledge"]),
    "wrench": ("Ключи", {"b": 75}, 5, [r"(?<![а-я])ключ", r"wrench"]),
    "binos": ("Бинокли", {"b": 75}, 5, [r"бинокл", r"binocular", r"(?<![а-я])глаз"]),
    "radio": ("Рации", {"b": 75}, 5, [r"(?<![а-я])раци", r"(?<![a-z])radio(?! back)"]),
    "tripod": ("Треноги", {"b": 100}, 5, [r"тренож", r"треног", r"tripod"]),
    "bucket": ("Вёдра", {"b": 80}, 50, [r"ведр", r"вёдр", r"bucket"]),
    # --- стрелковое (Колония) ---
    "argenti": ("Argenti r.II (винтовка)", {"b": 100}, 20, [r"аргент", r"argenti", r"винтов(?:к|ок)"]),
    "volta": ("Volta r.I Repeater", {"b": 100}, 15, [r"(?<![а-я])вольт", r"volta"]),
    "fuscina": ("Fuscina pi.I", {"b": 140}, 20, [r"фус[цк]ин", r"fuscina"]),
    "catena": ("Catena rt.IV (автовинтовка)", {"b": 120}, 15,
               [r"катен", r"catena", r"авто\s*-?\s*винтовк", r"автоматическ\w*\s*винтовк"]),
    "omen": ("KRR2-790 Omen (снайперка)", {"b": 155}, 15, [r"(?<![a-zа-я])омен", r"(?<![a-z])omen", r"снайп"]),
    "dragonfly": ("KRF1-750 Dragonfly", {"b": 130}, 15, [r"драгонфла", r"dragonfly", r"стрекоз"]),
    "lionclaw": ('"Lionclaw" mc.VIII (ПП)', {"b": 120}, 20,
                 [r"ла[йи]онкл", r"лионкл", r"lionclaw", r"(?<![а-я])пп(?![а-я])", r"(?<![a-z])smg", r"автомат(?!\w*\s*винт)"]),
    "pitchgun": ('"The Pitch Gun" mc.V', {"b": 80}, 20, [r"pitch\s*gun", r"питч"]),
    "dusk": ('"Dusk" ce.III', {"r": 15}, 20, [r"(?<![а-я])даск", r"(?<![a-z])dusk"]),
    "catara": ("Catara mo.II (ручной пулемёт)", {"r": 15}, 20,
               [r"катар[аыу]", r"catara", r"ручн\w*\s*пулем[её]т", r"(?<![a-z])lmg"]),
    "gast": ("KRN886-127 Gast (пулемёт)", {"r": 25}, 5,
             [r"(?<![а-я])гаст", r"(?<![a-z])gast", r"пулем[её]т", r"(?<![a-z])hmg"]),
    "cometa": ("Cometa T2-9 (пистолет)", {"b": 60}, 30, [r"комет", r"cometa", r"пистолет"]),
    "bomastone": ("Bomastone (осколочная граната)", {"b": 100, "e": 40}, 25,
                  [r"бомастон", r"bomastone", r"осколочн"]),
    "greenash": ("Green Ash (газовая граната)", {"b": 140}, 5, [r"green\s*ash", r"грин\s*[эе]ш", r"газов\w*\s*гранат"]),
    # --- тяжёлое (Колония) ---
    "ignifist": ("Ignifist 30 (ПТ-граната)", {"b": 85, "e": 70}, 10, [r"игнифист", r"ignifist", r"игник"]),
    "venom": ("Venom c.II 35 (базука)", {"b": 100, "r": 15}, 5, [r"веном", r"venom", r"базук"]),
    "bane": ("Bane 45 (ПТ-гранатомёт)", {"b": 150, "r": 40}, 5, [r"(?<![a-z])bane", r"бейн"]),
    "lunaire": ("KLG901-2 Lunaire F", {"b": 100, "r": 35}, 5, [r"лун[еэа]р", r"люн[еэ]р", r"lunaire"]),
    "typhon": ('"Typhon" ra.XII', {"b": 100, "r": 5}, 5, [r"тифон", r"typhon"]),
    "daucus": ("Daucus isg.III", {"b": 100, "r": 5}, 5, [r"даукус", r"daucus"]),
    "lamentum": ("Lamentum mm.IV", {"b": 100, "r": 5}, 5, [r"ламентум", r"lamentum"]),
    "fissura": ("Mounted Fissura gd.I", {"b": 100, "r": 5}, 5, [r"фиссур", r"fissura"]),
    "flamer": ('"Molten Wind" v.II (огнемёт)', {"b": 185, "r": 25}, 10,
               [r"molten\s*wind(?!\s*(?:v\.?ii\s*)?ammo)", r"огнем[её]т(?!\w*\s*(?:топлив|заряд|патрон|баллон))", r"фламер"]),
    "flamerammo": ('Заряды огнемёта (Molten Wind Ammo)', {"b": 160, "h": 20}, 10,
                   [r"molten\s*wind\s*(?:v\.?ii\s*)?ammo", r"(?:топлив|заряд|патрон|баллон)\w*\s*(?:для\s*)?огнем[её]т\w*",
                    r"огнем[её]т\w*\s*(?:топлив|заряд|патрон|баллон)\w*"]),
    "cremari": ("Cremari (миномёт)", {"b": 100, "r": 25}, 5, [r"кремари", r"cremari", r"мином[её]т"]),
    "sticky": ("Липкие ПТ-бомбы (Sticky)", {"b": 50, "e": 100}, 10, [r"липк", r"sticky"]),
    "arcrpg": ("ARC/RPG", {"b": 60, "e": 150}, 15, [r"arc\s*/?\s*rpg", r"арк\s*/?\s*рпг"]),
    # --- тяжёлые боеприпасы ---
    "fury": ('250мм "Fury"', {"b": 250, "h": 200}, 5, [r"(?<![\d.,])250\s*m?мм?\s*fury", r"(?<![a-z])fury", r"фь?юри"]),
    "aa950": ("950-70b (зенитный снаряд)", {"b": 100, "h": 15}, 5, [r"950", r"зенитн\w*\s*снаряд"]),
    "absol": ("Absol (зенитные патроны)", {"b": 150, "e": 160}, 5, [r"абсол", r"absol", r"зенитн\w*\s*патрон"]),
    "hullbreaker": ("Hullbreaker (морская мина)", {"b": 125, "e": 35}, 5, [r"hullbreaker", r"морск\w*\s*мин"]),
    "kappa": ('Model-8 "Kappa"', {"b": 80, "h": 15}, 5, [r"капп", r"kappa"]),
    "buoy": ("Морской буй", {"b": 150}, 5, [r"(?<![а-я])бу[йяие]", r"buoy"]),
    "torpedo": ("Quillback (торпеда)", {"b": 125, "e": 75}, 5, [r"торпед", r"quillback", r"torpedo"]),
    "shatter": ("Shatter Missile", {"b": 250, "h": 250}, 5, [r"shatter", r"шаттер"]),
    # --- снаряжение ---
    "eleos": ("Eleos (кинжал)", {"b": 200}, 10, [r"элеос", r"eleos", r"кинжал"]),
    "hydra": ("Hydra's Whisper", {"b": 100, "e": 80}, 5, [r"hydra", r"гидр"]),
    "siren": ("Сирена (Air Raid Siren)", {"b": 150}, 5, [r"сирен", r"siren"]),
    "buckhorn": ("Buckhorn CCQ-18 (штык)", {"b": 40}, 20, [r"buckhorn", r"бакхорн", r"штык"]),
    "flightmask": ("Лётные маски", {"b": 150}, 5, [r"л[её]тн\w*\s*мас(?:к|ок)", r"flight\s*mask"]),
    "havoc": ("Havoc Charge", {"b": 75, "h": 40}, 5, [r"havoc", r"хавок"]),
    "detonator": ("Детонатор Havoc", {"b": 75, "h": 20}, 5, [r"детонатор", r"detonator"]),
    "listening": ("Listening Kit", {"b": 150}, 5, [r"listening", r"прослуш"]),
    "radiopack": ("Рация-рюкзак", {"b": 150}, 5, [r"radio\s*back", r"радио\s*-?\s*рюкзак", r"рюкзак\w*\s*-?\s*раци", r"раци\w*\s*-?\s*рюкзак"]),
    "windsock": ("Wind Sock", {"b": 150}, 5, [r"wind\s*sock", r"флюгер", r"ветроуказ"]),
    # --- форма (Колония) ---
    "rucksack": ("Fabri Rucksack", {"b": 100}, 15, [r"rucksack", r"(?<![а-я])рюкзак"]),
    "grenadier": ("Grenadier's Baldric", {"b": 100}, 15, [r"grenadier", r"гренадер"]),
    "topcoat": ("Heavy Topcoat (зимняя)", {"b": 100}, 15, [r"topcoat", r"шинел", r"зимн\w*\s*форм"]),
    "oilcoat": ("Legionary's Oilcoat (дождевик)", {"b": 100}, 15, [r"oilcoat", r"дождевик"]),
    "medicuni": ("Medic Fatigues", {"b": 100}, 15, [r"medic\s*fatigue", r"форм\w*\s*медик", r"медицинск\w*\s*форм"]),
    "officialis": ("Officialis' Attire", {"b": 100}, 3, [r"officialis", r"офицерск\w*\s*форм"]),
    "recon": ("Recon Camo", {"b": 100}, 15, [r"recon\s*camo", r"камуфляж", r"форм\w*\s*разведчик"]),
    "remex": ("Remex Garb", {"b": 100}, 15, [r"remex", r"ремекс"]),
    "tankman": ("Tankman's Coveralls", {"b": 100}, 15, [r"tankman", r"танкистск", r"комбинезон"]),
    "flak": ("Velian Flak Vest", {"b": 200}, 10, [r"(?<![a-z])flak", r"(?<![а-я])флак", r"бронежилет"]),
}
# Техника Колонии из Гаража: (название, {ресурс: за машину}, [как называют]). В MPF — ящик из 3 машин.
VEHICLES: dict[str, tuple] = {
    "caster": ('03MM "Caster" (мотоцикл)', {"b": 85}, [r"кастер", r"caster", r"мотоцикл"]),
    "koronides": ('120-68 "Koronides" (пушка)', {"r": 50}, [r"коронид", r"koronides"]),
    "tisiphone": ('30-250 "Tisiphone" (пушка)', {"r": 35}, [r"тисифон", r"tisiphone"]),
    "falchion": ('85K-b "Falchion"', {"r": 135}, [r"фальшион", r"фалчион", r"фальхион", r"falchion", r"(?<![а-яa-z])мпт", r"(?<![a-z])mpt", r"масстанк"]),
    "bardiche": ('86K-a "Bardiche"', {"r": 165}, [r"бардиш", r"bardiche"]),
    "nemesis": ('90T-v "Nemesis"', {"r": 150}, [r"немезид", r"nemesis"]),
    "ram": ('AA-2 Battering Ram', {"r": 20}, [r"таран", r"battering"]),
    "acheron": ('AB-8 "Acheron"', {"r": 20}, [r"ахерон", r"acheron", r"(?<![а-я])апц", r"(?<![a-z])apc", r"амфиби"]),
    "sagittarii": ('G40 "Sagittarii"', {"r": 20}, [r"сагиттари", r"sagittari"]),
    "hatchet": ('H-5 "Hatchet"', {"r": 115}, [r"хатчет", r"hatchet"]),
    "sagaris": ('HA-1 "Sagaris"', {"r": 125}, [r"сагарис", r"sagaris"]),
    "scorpion": ('HC-2 "Scorpion"', {"r": 100}, [r"скорпион", r"scorpion", r"(?<![а-я])жук", r"(?<![а-яa-z])ист(?![а-я])", r"(?<![a-z])ist(?![a-z])"]),
    "javelin": ('HH-a "Javelin"', {"r": 55}, [r"джавелин", r"javelin"]),
    "hauler": ('R-1 Hauler (грузовик)', {"b": 100}, [r"(?<![a-zа-я])r-?1(?!\d)", r"грузовик", r"хаулер", r"r-1 hauler"]),
    "atlas": ('R-5 "Atlas" Hauler', {"b": 120}, [r"атлас", r"atlas", r"(?<![a-zа-я])r-?5(?!\d)"]),
    "salus": ('R-12 "Salus" (скорая)', {"b": 150}, [r"салус", r"salus", r"скор(ая|ую|ых)", r"амбуланс"]),
    "chariot": ('R-15 "Chariot"', {"b": 100}, [r"чариот", r"колесниц", r"chariot"]),
    "stolon": ('RR-3 "Stolon" (топливо)', {"b": 100}, [r"столон", r"stolon", r"топливозаправ", r"бензовоз"]),
    "actaeon": ('T12 "Actaeon" (танкетка)', {"r": 35}, [r"актеон", r"actaeon", r"танкетк"]),
    "xiphos": ('T3 "Xiphos" (броневик)', {"r": 25}, [r"ксифос", r"xiphos", r"броневик", r"(?<![а-яa-z])ац(?:-?ешк\w*|-?шк\w*)?(?![а-я])", r"(?<![a-z])ac(?![a-z])"]),
    "argonaut": ('UV-05a "Argonaut"', {"r": 10}, [r"аргонавт", r"argonaut", r"джип", r"(?<![а-я])люв", r"(?<![a-z])luv"]),
    "crane": ('BMS Class 2 (кран)', {"b": 125}, [r"кран", r"crane"]),
    "flatbed": ('BMS Packmule Flatbed', {"r": 30}, [r"платформ", r"flatbed", r"packmule", r"п[эа]кмул", r"фл[еэ]тб[еэ]д"]),
    "rig": ('BMS Universal Assembly Rig', {"b": 100}, [r"assembly rig", r"сборочн"]),
    "junkwagon": ('Rooster Junkwagon', {"b": 100}, [r"junkwagon", r"джанквагон"]),
    "lamploader": ('Rooster Lamploader', {"b": 100}, [r"lamploader"]),
    "tumblebox": ('Rooster Tumblebox', {"b": 100}, [r"tumblebox"]),
    # корабли верфи (Shipyard) и катера
    "charon": ('Type C "Charon" (канонерка)', {"r": 140}, [r"харон", r"charon", r"канонерк", r"ганбот", r"gunboat"]),
    "strider": ('Strider (ганшип)', {"b": 500}, [r"страйдер", r"strider", r"ганшип", r"gunship"]),
    "lucian": ('Type B "Lucian" (осадный катер)', {"r": 100},
               [r"люциан", r"lucian", r"осадн\w*\s*(?:лодк|катер|корабл)", r"siege\s*boat"]),
    "sombre": ('K-81e "Sombre" (пехотный катер)', {"b": 200},
               [r"сомбр", r"sombre", r"пехотн\w*\s*(?:лодк|катер)", r"infantry\s*boat"]),
    "palaemon": ('AF-e "Palaemon" (лёгкая подлодка)', {"r": 125},
                 [r"палемон", r"palaemon", r"л[её]гк\w*\s*подлодк\w*", r"л[её]гк\w*\s*подводн\w*\s*лодк\w*",
                  r"light\s*sub"]),
    "trawler": ('Type F "Abyss Trawler" (охотник)', {"b": 300}, [r"траулер", r"trawler", r"abyss"]),
    "bellweather": ('Bellweather by VAC (минный катер)', {"b": 150},
                    [r"беллвез", r"bellweather", r"минн\w*\s*(?:лодк|катер)", r"mine\s*boat"]),
    "aquatipper": ('BMS Aquatipper (баржа)', {"b": 150}, [r"акватип", r"aquatipper", r"барж", r"barge"]),
    "ironship": ('BMS Ironship (фрейтер)', {"b": 500},
                 [r"айроншип", r"ironship", r"фрейтер", r"freighter", r"грузов\w*\s*корабл"]),
    "krokodil": ('Das Krokodil by VAC (лёгкий фрейтер)', {"b": 100},
                 [r"крокодил", r"krokodil", r"light\s*freighter", r"л[её]гк\w*\s*(?:фрейтер|грузов\w*\s*корабл)"]),
    "grouper": ('BMS Grouper (моторка)', {"b": 60}, [r"моторк", r"motorboat", r"grouper", r"групер"]),
    "interceptor": ('Interceptor PA-12 (десантный)', {"b": 10},
                    [r"интерсептор", r"interceptor", r"pa-?\s*12", r"десантн\w*\s*корабл", r"landing\s*ship"]),
}
SHIPS = {"charon", "strider", "lucian", "sombre", "palaemon", "trawler", "bellweather", "aquatipper", "ironship",
         "krokodil", "grouper", "interceptor"}
# Материалы и ресурсы: ключ → (название, где делают, {вход: кол-во}, МВт, секунд на партию, выход партии, [как называют])
# Жидкости — в литрах. Сырьё (скрап, компоненты, сера, уголь, нефть, вода, редкий металл) не раскладывается.
REF, MF, FORGE = "Переработка (Refinery)", "Материальный (Materials Factory)", "Материальный (Forge)"
MW_, BF, ES = "Металлургический (Metalworks)", "Металлургический (Blast Furnace)", "Металлургический (Engineering Station)"
LAS, DOCK, NAVAL = "Большая сборочная (Heavy Tank Assembly)", "Сухой док (Dry Dock)", "Малая сборочная (Naval Works)"
SAS = "Малая сборочная (Small Assembly Station)"
MATS: dict[str, tuple] = {
    # корабли сухого дока
    "titan": ("⚓ Titan (линкор)", DOCK, {"hull": 20, "plating": 20, "turbine": 4}, 10, 36000, 1,
              [r"титан", r"titan", r"линкор", r"battleship"]),
    "poseidon": ("⚓ Poseidon (авианосец)", DOCK, {"hull": 16, "plating": 20}, 10, 36000, 1,
                 [r"посейдон", r"poseidon", r"авианос\w*", r"carrier"]),
    "conqueror": ("⚓ Conqueror (эсминец)", DOCK, {"hull": 12, "plating": 12}, 10, 21600, 1,
                  [r"конк[ьу]?[еэ]рор", r"конкер", r"conqueror", r"эсмин[еец]\w*", r"дестро[ей]ер", r"destroyer"]),
    "trident": ('⚓ AC-b "Trident" (подлодка)', DOCK, {"hull": 15, "plating": 15}, 10, 21600, 1,
                [r"тр[еа]зуб", r"тр[аи]й?дент", r"trident", r"подлодк\w*", r"подводн\w*\s*лодк\w*", r"субмарин",
                 r"submarine"]),
    "bluefin": ("⚓ BMS Bluefin (склад-корабль)", DOCK, {"hull": 25, "plating": 25}, 10, 28800, 1,
                [r"блюфин", r"bluefin", r"storage\s*ship", r"склад\w*\s*корабл"]),
    "bowhead": ("⚓ BMS Bowhead (ресурсный)", DOCK, {"hull": 8, "plating": 15}, 10, 14400, 1,
                [r"боухед", r"bowhead", r"resource\s*ship", r"ресурсн\w*\s*корабл"]),
    "longhook": ("⚓ BMS Longhook (базовый)", DOCK, {"hull": 8, "plating": 15}, 10, 14400, 1,
                 [r"лонгхук", r"longhook", r"base\s*ship", r"базов\w*\s*корабл"]),
    "tummler": ("⚓ Tümmler by VAC (танкер)", DOCK, {"hull": 8, "plating": 15}, 10, 14400, 1,
                [r"т[уюü]м+лер", r"t[uü]m+ler", r"танкер"]),
    # боевые и супертанки
    "ares": ('🛡️ O-75b "Ares" (супертанк)', LAS, {"scmats": 275, "am3": 105, "am4": 95, "am5": 105, "alloys": 3}, 8,
             172800, 1, [r"арес", r"(?<![a-z])ares", r"супер\s*-?\s*танк\w*", r"super\s*-?\s*tank"]),
    "lance36": ("🛡️ Lance-36 (боевой танк)", LAS, {"scmats": 50, "am3": 30, "am4": 60, "am5": 35}, 8, 64800, 1,
                [r"lance\s*-?\s*36", r"ланс\w*\s*-?\s*36", r"(?<![а-я])ланс(?!\w*\s*-?\s*(?:25|46|50))\w*",
                 r"lance(?!\s*-?\s*(?:25|46|50))", r"(?<![а-яa-z])бт(?![а-яa-z])", r"(?<![a-z])bt(?![a-z])",
                 r"боев\w*\s*танк\w*", r"батл\s*-?\s*танк\w*", r"battle\s*tank"]),
    "hasta": ('🛡️ Lance-25 "Hasta" (БТ-истребитель)', LAS, {"scmats": 60, "am3": 65, "am4": 45, "am5": 65}, 8, 86400, 1,
              [r"хаст", r"hasta", r"lance\s*-?\s*25", r"ланс\w*\s*-?\s*25", r"(?<![а-я])бтд", r"(?<![a-z])btd"]),
    "sarissa": ('🛡️ Lance-46 "Sarissa" (БТ-арта)', LAS, {"scmats": 150, "am3": 65, "am4": 40, "am5": 85}, 8, 86400, 1,
                [r"сарисс?", r"sariss?a", r"lance\s*-?\s*46", r"ланс\w*\s*-?\s*46"]),
    "lampades": ('🛡️ Lance-50 "Lampades"', LAS, {"scmats": 75, "am3": 80, "am4": 65, "am5": 70}, 8, 64800, 1,
                 [r"лампад", r"lampad", r"lance\s*-?\s*50", r"ланс\w*\s*-?\s*50"]),
    "ballista": ('🛡️ HC-7 "Ballista" (на шасси Скорпиона)', SAS, {"rmats": 100, "pcmats": 15, "am2": 15}, 2, 180, 1,
                 [r"баллист", r"ballista"]),
    "doru": ('🛡️ AB-11 "Doru" (на шасси Ахерона)', SAS, {"rmats": 20, "pcmats": 5, "am3": 3}, 2, 300, 1,
             [r"(?<![а-я])дору", r"doru"]),
    # морские детали
    "turbine": ("Naval Turbine Components", NAVAL, {"am5": 20, "alloys": 20}, 2, 43200, 1,
                [r"турбин", r"turbine"]),
    "hull": ("Naval Hull Segments", NAVAL, {"pcmats": 60, "am1": 2, "am2": 2, "am4": 10, "alloys": 4, "thermal": 4}, 2,
             1500, 1, [r"hull", r"корпус\w*", r"сегмент\w*\s*корп"]),
    "plating": ("Naval Shell Plating", NAVAL, {"cmats": 2, "thermal": 1}, 2, 300, 1,
                [r"plating", r"обшивк", r"плейтинг"]),
    "thermal": ("Thermal Shielding", "Боеприпасный (Ammunition Factory)", {"cmats": 2, "am4": 5}, 4, 1500, 1,
                [r"thermal", r"термо\s*-?\s*щит\w*", r"терм\w*\s*защит\w*"]),
    "am5": ("Сборочные V", ES, {"scmats": 3, "coke": 245, "am1": 10, "am2": 10}, 8, 120, 1, []),
    "scmats": ("Стальные Cmats", ES, {"pcmats": 3, "coke": 200, "sulfur": 65, "heavy_oil": 35}, 9, 90, 1,
               [r"scmat", r"сц\s*мат", r"steel\s*c?mat", r"стальн\w*\s*(?:с|c|стро)\w*", r"стальн"]),
    "alloys": ("Rare Alloys", BF, {"rare_metal": 20, "pcmats": 5, "coke": 60}, 10, 180, 1,
               [r"rare\s*allo", r"редк\w*\s*сплав", r"(?<![а-я])сплав"]),
    "am4": ("Сборочные IV", BF, {"pcmats": 1, "heavy_oil": 66}, 5, 120, 1, []),
    "pipe": ("Pipe (металлург.)", MW_, {"pcmats": 3}, 5, 120, 1, [r"(?<![a-z])pipe"]),
    "am3": ("Сборочные III", BF, {"cmats": 3, "sulfur": 20}, 5, 120, 1, []),
    "rmatl": ("Rare Materials", BF, {"rare_metal": 1, "cmats": 5}, 10, 180, 1,
              [r"rare\s*mat", r"редк\w*\s*мат"]),
    "pcmats": ("Processed Cmats", MW_, {"cmats": 3, "components": 20}, 5, 60, 1,
               [r"pc\s*mat", r"пк\s*мат", r"пц\s*мат", r"пц(?![а-я])", r"processed", r"обработ\w*\s*(?:с|c|стро)\w*"]),
    "am1": ("Сборочные I", FORGE, {"salvage": 15, "coke": 75}, 2, 60, 1, []),
    "am2": ("Сборочные II", FORGE, {"salvage": 15, "petrol": 50}, 2, 60, 1, []),
    "cmats": ("Cmats (стройматериалы)", MF, {"salvage": 10}, 2, 25, 1,
              [r"(?<![a-z])c\s*mat", r"(?<![а-я])с\s*мат", r"(?<![а-я])смат", r"(?<![а-я])ц\s*мат", r"строймат", r"construction mat", r"строительн\w*\s*мат"]),
    "concrete": ("Бетон (Concrete Materials)", "Бетономешалка (Concrete Mixer)", {"components": 20}, 0, 20, 1,
                 [r"бетон", r"concrete", r"мешк\w*\s*(?:с\s*)?бетон\w*", r"конкрит", r"(?<![а-я])конк(?![а-я])"]),
    "enriched": ("Обогащённая нефть", "Нефтезавод (Petrochemical Plant)", {"sulfur": 60, "heavy_oil": 30}, 6, 200, 30,
                 [r"обогащ", r"enriched"]),
    "heavy_oil": ("Тяжёлая нефть", "Нефтезавод (Cracking Unit)", {"oil": 50}, 1.5, 55, 30,
                  [r"тяж\w*\s*нефт", r"heavy\s*oil", r"мазут"]),
    "petrol": ("Бензин", "Нефтезавод (Oil Refinery)", {"oil": 50}, 1, 50, 50, [r"бензин", r"petrol", r"петрол", r"топлив", r"канистр"]),
    "coke": ("Кокс", "Угольный (Coal Refinery)", {"coal": 200}, 3, 270, 180, [r"кокс", r"(?<![a-z])coke"]),
    "bmats": ("Бматы", REF, {"salvage": 2}, 0, 0.48, 1,
              [r"бмат", r"бимат", r"бм(?![а-я])", r"(?<![a-z])bmat", r"(?<![a-z])bm(?![a-z])", r"basic\s*mat"]),
    "emats": ("Эматы", REF, {"salvage": 5}, 0, 9.375, 1,
              [r"эмат", r"(?<![а-я])е-?мат", r"(?<![a-z])e-?mat", r"explosive\s*powder", r"порох"]),
    "hemats": ("Хематы", REF, {"sulfur": 5}, 0, 15, 1,
               [r"х-?е-?мат", r"(?<![a-z])h-?e-?mat", r"heavy\s*explosive", r"тяж\w*\s*(?:взрыв|порох)"]),
    "rmats": ("Рматы", REF, {"components": 20}, 0, 40, 1,
              [r"рмат", r"(?<![a-z])r-?mat", r"refined\s*mat", r"рафик", r"рафинад", r"(?<![а-я])труб"]),
    "diesel": ("Дизель", REF, {"salvage": 10}, 0, 12, 100, [r"дизел", r"diesel", r"солярк"]),
    "gravel": ("Гравий", REF, {"salvage": 6}, 0, 1.2, 1, [r"грави", r"gravel"]),
}
ORDER = list(MATS)   # сверху вниз: каждый материал раскладывается раньше своих входов
LIQUID = {"petrol", "heavy_oil", "enriched", "diesel", "oil", "water"}
GEN = {  # родительный падеж для «N чего»
    "turbine": "турбин", "hull": "Hull Segments", "plating": "Shell Plating", "thermal": "Thermal Shielding",
    "salvage": "скрапа", "components": "компонентов", "sulfur": "серы", "coal": "угля", "oil": "нефти",
    "water": "воды", "rare_metal": "редкого металла",
    "am1": "AM I", "am2": "AM II", "am3": "AM III", "am4": "AM IV", "am5": "AM V",
    "scmats": "стальных Cmats", "alloys": "Rare Alloys", "pipe": "Pipe", "rmatl": "Rare Materials",
    "pcmats": "Processed Cmats", "cmats": "Cmats", "concrete": "бетона", "enriched": "обогащённой нефти",
    "heavy_oil": "тяжёлой нефти", "petrol": "бензина", "coke": "кокса", "bmats": "бматов", "emats": "эматов",
    "hemats": "хематов", "rmats": "рматов", "diesel": "дизеля", "gravel": "гравия",
}
RAW = ("salvage", "components", "sulfur", "coal", "oil", "water", "rare_metal")
RES_MAT = {"b": "bmats", "e": "emats", "h": "hemats", "r": "rmats"}
ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5}
ASSEMBLY_RE = re.compile(r"(?:assembly(?:\s*mat\w*)?|ассембл\w*|сборочн\w*(?:\s*мат\w*)?|(?<![a-zа-я])am|(?<![a-zа-я])ам)"
                         r"\s*[-.]?\s*(v|iv|iii|ii|i|[1-5])(?![\d.,a-z])"
                         r"|мат\w*\s*([1-5])\s*(?:-?го\s*)?тир\w*|([1-5])\s*(?:-?го\s*)?тир\w*")


def qty(key: str, v: float) -> str:
    v = round(v)
    return f"{v:,}".replace(",", " ") + (" л " if key in LIQUID else " ") + GEN.get(key, MATS.get(key, (key,))[0])


def qty_fmt(d: dict[str, float]) -> str:
    return " · ".join(qty(k, v) for k, v in d.items() if v) or "—"


def dur(minutes: float) -> str:
    m = -(-round(minutes * 60) // 60)
    return f"~{m} мин" if m < 120 else f"~{m / 60:.0f} ч" if m < 2880 else f"~{m / 1440:.1f} сут"


def expand(demand: dict[str, float]) -> tuple[dict[str, int], dict[str, float], dict[str, float]]:
    """Раскладывает спрос до сырья. → (партий по материалам, сырьё, минут по цехам)."""
    need = dict(demand)
    batches: dict[str, int] = {}
    minutes: dict[str, float] = {}
    for key in ORDER:
        if need.get(key, 0) <= 0:
            continue
        _, where, inputs, _, sec, out, _ = MATS[key]
        b = -(-round(need.pop(key)) // out)
        batches[key] = b
        minutes[where] = minutes.get(where, 0) + b * sec / 60
        for k, v in inputs.items():
            need[k] = need.get(k, 0) + v * b
    raw = {k: need[k] for k in RAW if need.get(k)}
    return batches, raw, minutes


MPF_STEPS = (0.9, 0.8, 0.7, 0.6, 0.5)  # скидка MPF по ящикам заказа: 10 %, 20 %… 50 %


def mpf_vehicle_cost(per_vehicle: dict[str, int], count: int) -> dict[str, int]:
    """MPF: ящик = 3 машины, заказ до 5 ящиков, скидка растёт с каждым ящиком."""
    crates = -(-count // 3)
    factor = sum(MPF_STEPS[i % 5] for i in range(crates)) * 3
    return {r: round(v * factor) for r, v in per_vehicle.items()}


THOUSANDS = re.compile(r"(?<![\d.,])(\d{1,3}(?:[.,]\d)?)\s*[кk](?![а-яa-z])")  # «1.5к бматов»
NUMBER = re.compile(r"(?<![\d.,])(\d{1,6})(?![\d.,]*\s*мм)(?![.,]\d)")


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


@functools.lru_cache(maxsize=None)
def _rx(pattern: str) -> re.Pattern:
    """Названия (~700 шаблонов) компилируются один раз — встроенный кэш re их не вмещает."""
    return re.compile(pattern)


def parse(text: str) -> tuple[list[tuple[str, int]], int]:
    """«25 коробок рубашек, 10 коробок 7.62» → [("shirts", 25), ("762", 10)], нераспознанных строк."""
    table = prices()
    found: list[tuple[str, int]] = []
    unknown = 0
    text = THOUSANDS.sub(lambda m: str(round(float(m.group(1).replace(",", ".")) * 1000)), text.casefold())
    for chunk in re.split(r"[\n;]+|,(?!\d)", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        am = ASSEMBLY_RE.search(chunk)
        if am:
            tier_s = next(g for g in am.groups() if g)
            tier = ROMAN.get(tier_s, None) or int(tier_s)
            rest = chunk[:am.start()] + " " + chunk[am.end():]
            n = NUMBER.search(rest)
            found.append((f"m:am{tier}", int(n.group(1)) if n else 1))
            continue
        hit = None
        for key, aliases in [(k, v[3]) for k, v in table.items()] + [("v:" + k, v[2]) for k, v in VEHICLES.items()] \
                + [("m:" + k, v[6]) for k, v in MATS.items()]:
            for a in aliases:
                m = _rx(a).search(chunk)
                if m and (hit is None or len(m.group(0)) > len(hit[1].group(0))):
                    hit = (key, m)
        if hit is None:
            unknown += 1
            continue
        rest = chunk[:hit[1].start()] + " " + chunk[hit[1].end():]
        n = NUMBER.search(rest)
        if n is None and hit[0][:2] not in ("v:", "m:"):
            unknown += 1
            continue
        found.append((hit[0], int(n.group(1)) if n else 1))  # технику и материалы без числа — за 1
    return found, unknown


def totals(found: list[tuple[str, int]]) -> dict[str, int]:
    table = prices()
    sums = {r: 0 for r in RES}
    for key, n in found:
        if key.startswith("m:"):
            continue
        cost = VEHICLES[key[2:]][1] if key.startswith("v:") else table[key][1]
        for r, v in cost.items():
            sums[r] += v * n
    return sums


def fmt(sums: dict[str, int], factor: float = 1.0) -> str:
    parts = [f"{round(v * factor):,} {RES_NAMES[r]}".replace(",", " ") for r, v in sums.items() if v]
    return " · ".join(parts) or "—"


def report(text: str, extra: Optional[list[tuple[str, int]]] = None) -> discord.Embed:
    """Ответ калькулятора: по позициям, итог завода и MPF, рейсы, вся цепочка до сырья.
    extra — позиции, выбранные из списка: [(ключ, количество)]."""
    found, unknown = parse(text) if text.strip() else ([], 0)
    found = list(extra or []) + found
    if not found:
        return discord.Embed(title="🧮 Калькулятор", color=discord.Color.orange(),
                             description="Не распознал ни одной позиции.\nПример: `25 рубашек, 10 ящиков 7.62, "
                                         "5 мешков бетона, 3 AM IV`")
    table = prices()
    rows, mpf = [], {r: 0 for r in RES}
    demand: dict[str, float] = {}
    for k, n in found:
        if k.startswith("m:"):
            key = k[2:]
            name, where, inputs, mw, _, out, _ = MATS[key]
            b = -(-n // out)
            unit = " л" if key in LIQUID else " шт."
            power = f" · {mw:g} МВт" if mw else ""
            icon = "" if name[0] in "⚓🛡" else "⚙️ "
            rows.append(f"{icon}{name} — {n:,}{unit} → {qty_fmt({kk: v * b for kk, v in inputs.items()})}{power} · {where}"
                        .replace(",", " "))
            demand[key] = demand.get(key, 0) + n
            continue
        if k.startswith("v:"):
            name, cost, _ = VEHICLES[k[2:]]
            rows.append(f"{'⛵' if k[2:] in SHIPS else '🚗'} {name} — {n} шт. → {fmt({r: v * n for r, v in cost.items()})}")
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
    for r, v in sums.items():
        if v:
            demand[RES_MAT[r]] = demand.get(RES_MAT[r], 0) + v
    batches, raw, minutes = expand(demand)
    asked: dict[str, int] = {}
    for k, n in found:
        if k.startswith("m:"):
            asked[k[2:]] = asked.get(k[2:], 0) + n
    inter = {k: b * MATS[k][5] - asked.get(k, 0) for k, b in batches.items() if k not in RES_MAT.values()}
    inter = {k: v for k, v in inter.items() if v > 0 and (k not in asked or v >= MATS[k][5])}
    if inter:
        text += f"\n**По пути сделать:** {qty_fmt(inter)}"
    if raw:
        text += f"\n**Сырьё на всё:** {qty_fmt(raw)}"
        text += "\n⏱️ " + " · ".join(f"{w}: {dur(m)}" for w, m in minutes.items() if m >= 0.5)
    if any(k.startswith("v:") for k, _ in found):
        text += "\n*в MPF техника — целыми ящиками по 3 машины*"
    if unknown:
        text += f"\n*не посчитано строк: {unknown}*"
    e = discord.Embed(title="🧮 Калькулятор", description=text[:4000], color=discord.Color.orange())
    e.set_footer(text="Снабжение — в ящиках, техника и материалы — в штуках, жидкости — в литрах. "
                      "Сырьё — по базовым рецептам. Только Колония.")
    return e


# Категории калькулятора: кнопка → два списка (по 25) с количеством
CATEGORIES = {
    "supply": ("Снабжение", "📦", [
        ("Боеприпасы", "ящиков", ["762", "792", "9mm", "8mm", "127", "44", "buck", "145", "20mm", "30mm", "40mm", "68mm",
                                  "120mm", "150mm", "250mm", "fury", "mortar", "shrap", "flare", "rpg", "aprpg", "arcrpg",
                                  "mammon", "tremola", "bomastone"]),
        ("Снаряжение и медицина", "ящиков", ["shirts", "bandage", "plasma", "fak", "trauma", "msupp", "gasmask", "filter",
                                             "smoke", "sandbag", "wire", "beam", "shovel", "sledge", "wrench", "binos",
                                             "radio", "tripod", "bucket", "greenash", "sticky", "ignifist", "hydra",
                                             "havoc", "detonator"])]),
    "arms": ("Оружие и форма", "🔫", [
        ("Оружие", "ящиков", ["argenti", "volta", "fuscina", "catena", "omen", "dragonfly", "lionclaw", "pitchgun", "dusk",
                              "catara", "gast", "cometa", "venom", "bane", "lunaire", "typhon", "daucus", "lamentum",
                              "fissura", "flamer", "flamerammo", "cremari", "eleos", "buckhorn", "flightmask"]),
        ("Форма, морское и прочее", "ящиков", ["rucksack", "grenadier", "topcoat", "oilcoat", "medicuni", "officialis",
                                               "recon", "remex", "tankman", "flak", "aa950", "absol", "hullbreaker",
                                               "kappa", "buoy", "torpedo", "shatter", "siren", "listening", "radiopack",
                                               "windsock"])]),
    "vehicles": ("Техника", "🚜", [
        ("Наземная (гараж)", "штук", ["v:" + k for k in ("caster", "koronides", "tisiphone", "falchion", "bardiche",
                                                         "nemesis", "ram", "acheron", "sagittarii", "hatchet", "sagaris",
                                                         "scorpion", "javelin", "hauler", "atlas", "salus", "chariot",
                                                         "stolon", "actaeon", "xiphos", "argonaut", "crane", "flatbed",
                                                         "rig", "tumblebox")]),
        ("Танки и флот", "штук", ["m:lance36", "m:hasta", "m:sarissa", "m:ares", "m:ballista", "m:doru", "m:titan",
                                  "m:poseidon", "m:conqueror", "m:trident", "m:bluefin", "m:bowhead", "m:longhook",
                                  "m:tummler", "v:charon", "v:strider", "v:lucian", "v:sombre", "v:bellweather",
                                  "v:aquatipper", "v:ironship", "v:krokodil", "v:grouper", "v:interceptor",
                                  "m:lampades"])]),
    "mats": ("Материалы", "⚙️", [
        ("Материалы", "штук", ["m:" + k for k in ("bmats", "emats", "hemats", "rmats", "cmats", "pcmats", "scmats",
                                                  "am1", "am2", "am3", "am4", "am5", "concrete", "gravel", "pipe",
                                                  "alloys", "rmatl", "hull", "plating", "turbine", "thermal")]),
        ("Топливо и кокс", "литров (кокс — штук)", ["m:coke", "m:petrol", "m:heavy_oil", "m:enriched", "m:diesel"])]),
}


def _quick_label(key: str) -> str:
    if key.startswith("v:"):
        return VEHICLES[key[2:]][0]
    if key.startswith("m:"):
        name = MATS[key[2:]][0].lstrip("⚓🛡️ ")
        return name + (" (л)" if key[2:] in LIQUID else "")
    return DEFAULT[key][0]


def _valid(key: str) -> bool:
    return (key[2:] in VEHICLES) if key.startswith("v:") else (key[2:] in MATS) if key.startswith("m:") else key in DEFAULT


def _count(text: str) -> int:
    t = THOUSANDS.sub(lambda m: str(round(float(m.group(1).replace(",", ".")) * 1000)), text.casefold())
    m = re.search(r"\d+", t)
    return max(1, min(int(m.group(0)), 999999)) if m else 1


class CategoryModal(discord.ui.Modal):
    """Окно категории: два списка, у каждого — сколько. Выбранное добавляется в общий расчёт."""

    def __init__(self, view: "CalcView", cat: str) -> None:
        name, _, groups = CATEGORIES[cat]
        super().__init__(title=f"🧮 {name}")
        self.view, self.pairs = view, []
        for label, unit, keys in groups:
            pick = discord.ui.Select(placeholder=f"{label}…", required=False, options=[
                discord.SelectOption(label=_quick_label(k)[:100], value=k) for k in keys if _valid(k)][:25])
            self.add_item(discord.ui.Label(text=label, component=pick))
            n = discord.ui.TextInput(label=f"Сколько {unit}"[:45], required=False, max_length=7, placeholder="1")
            self.add_item(n)
            self.pairs.append((pick, n))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        for pick, n in self.pairs:
            if pick.values:
                self.view.add(pick.values[0], _count(n.value or "1"))
        await interaction.response.edit_message(embed=self.view.embed(), view=self.view)


class CalcView(discord.ui.View):
    """Калькулятор по категориям: выбранное копится и считается вместе (Снабжение + Техника + Материалы…)."""

    def __init__(self) -> None:
        super().__init__(timeout=1800)
        self.cart: list[tuple[str, int]] = []
        for cat, (name, emoji, _) in CATEGORIES.items():
            button = discord.ui.Button(label=name, emoji=emoji, style=discord.ButtonStyle.primary)
            button.callback = self._opener(cat)
            self.add_item(button)
        reset = discord.ui.Button(label="Сбросить", emoji="🗑️", style=discord.ButtonStyle.secondary, row=1)
        reset.callback = self._reset
        self.add_item(reset)

    def add(self, key: str, n: int) -> None:
        for i, (k, old) in enumerate(self.cart):
            if k == key:
                self.cart[i] = (k, old + n)
                return
        self.cart.append((key, n))

    def embed(self) -> discord.Embed:
        if not self.cart:
            return discord.Embed(title="🧮 Калькулятор", color=discord.Color.orange(), description=(
                "Выберите категорию ниже — в окне отметьте, что и сколько.\n"
                "Всё выбранное складывается в один расчёт: можно добавить снабжение, потом технику и материалы."))
        return report("", list(self.cart))

    def _opener(self, cat: str):
        async def open_modal(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(CategoryModal(self, cat))
        return open_modal

    async def _reset(self, interaction: discord.Interaction) -> None:
        self.cart.clear()
        await interaction.response.edit_message(embed=self.embed(), view=self)


async def open_calculator(interaction: discord.Interaction) -> None:
    view = CalcView()
    await interaction.response.send_message(embed=view.embed(), view=view, ephemeral=True, delete_after=840)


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
            await open_calculator(interaction)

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
