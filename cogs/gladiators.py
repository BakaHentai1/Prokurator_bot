"""Боевая механика Колизея: классы гладиаторов, ярость, криты и уклонения, лев арены.

Ходы: ⚔️ Удар бьёт 🏹 Пилум, 🏹 Пилум пробивает 🛡️ Щит, 🛡️ Щит блокирует ⚔️ Удар и контратакует.
💥 Добить — открывается, когда ярость полная: двойной удар, от него не увернуться, щит держит половину.

Классы:
  🛡️ Мурмиллон — 105 HP, контратака щитом +30%, пилум по его щиту −30%.
  🕸️ Ретиарий — 95 HP, выиграв размен, может (35%) опутать врага сетью: тот пропускает следующий ход.
  ⚔️ Секутор   — 100 HP, удар гладиусом +30%.
  🏹 Фракиец   — 100 HP, пилум +25%, от его пилума не увернуться, крит пилумом чаще.
Ярость: удачный блок щитом +50, каждое полученное ранение +10. 100 — можно «Добить».
Криты 10% (×1.5), уклонение 8%.
Лев — 140 HP, бьёт сильнее, когда ранен; иногда выдаёт свой следующий ход повадкой (верно в 80%).
Модуль чистый — без Discord, чтобы бой можно было проверить тестами.
"""
import random
from dataclasses import dataclass, field
from typing import Optional

MOVES = {"strike": ("⚔️", "Удар"), "shield": ("🛡️", "Щит"), "pilum": ("🏹", "Пилум"),
         "finisher": ("💥", "Добить")}
BASIC = ("strike", "shield", "pilum")
BEATS = {("strike", "pilum"), ("pilum", "shield"), ("shield", "strike")}
DMG = {"strike": (18, 28), "pilum": (16, 26), "shield": (10, 18)}

CLASSES = {
    "murmillo": {"emoji": "🛡️", "name": "Мурмиллон", "hp": 105, "desc": "щит бьёт в ответ на 30% сильнее, пилум по нему слабее"},
    "retiarius": {"emoji": "🕸️", "name": "Ретиарий", "hp": 95, "desc": "удачный удар может набросить сеть: враг пропустит ход"},
    "secutor": {"emoji": "⚔️", "name": "Секутор", "hp": 100, "desc": "удар мечом на 30% сильнее"},
    "thrax": {"emoji": "🏹", "name": "Фракиец", "hp": 100, "desc": "пилум на 25% сильнее, от него не увернуться"},
}
LION = {"emoji": "🦁", "name": "Лев", "hp": 140}

RAGE_MAX = 100
RAGE_BLOCK = 50
RAGE_HIT = 10
CRIT = 0.10
DODGE = 0.08
SLIP = 0.04
NET = 0.35

LION_TELLS = {
    "strike": "🦁 Лев припал к песку. Похоже, сейчас прыгнет.",
    "shield": "🦁 Лев пятится и кружит. Похоже, ждёт твоей атаки.",
    "pilum": "🦁 Лев заносит лапу. Похоже, сейчас ударит.",
}
# у зверя те же три хода, но свои названия: копья и щита у него нет
LION_MOVES = {"strike": ("🐾", "Прыжок"), "shield": ("👁️", "Засада"), "pilum": ("🐾", "Лапа")}
LION_ACT = {"strike": "прыгает на бойца", "shield": "уходит от удара и рвёт когтями", "pilum": "бьёт лапой в обход щита"}
RULES = "Удар быстрее пилума, пилум пробивает щит, щит отбивает удар."
LION_RULES = "Щит отбивает прыжок, удар быстрее лапы, пилум достаёт льва в засаде."


@dataclass
class Fighter:
    id: int
    name: str
    cls: str = "secutor"
    hp: int = 100
    max_hp: int = 100
    rage: int = 0
    tangled: bool = False
    stats: dict = field(default_factory=lambda: {"crits": 0, "dodges": 0, "nets": 0, "finishers": 0, "best": 0})

    @property
    def lion(self) -> bool:
        return self.cls == "lion"

    @property
    def title(self) -> str:
        info = LION if self.lion else CLASSES[self.cls]
        return f"{info['emoji']} {self.name}"

    def can_finish(self) -> bool:
        return not self.lion and self.rage >= RAGE_MAX


def make(fid: int, name: str, cls: str) -> Fighter:
    info = LION if cls == "lion" else CLASSES.get(cls) or CLASSES["secutor"]
    cls = cls if cls == "lion" or cls in CLASSES else "secutor"
    return Fighter(fid, name, cls, info["hp"], info["hp"])


def class_line(cls: str) -> str:
    c = CLASSES[cls]
    return f"{c['emoji']} **{c['name']}**, {c['hp']} здоровья\n{c['desc'][0].upper()}{c['desc'][1:]}."


# ---------- урон ----------

def _roll(att: Fighter, dfn: Fighter, move: str, rng, dodgeable: bool = True) -> tuple[int, str]:
    """Урон атакующего ходом move по защитнику (с классами, критами, уклонением)."""
    if dodgeable and not dfn.tangled and not (att.cls == "thrax" and move == "pilum") and rng.random() < DODGE:
        dfn.stats["dodges"] += 1
        return 0, f"**{dfn.name}** уворачивается."
    lo, hi = DMG[move]
    d = rng.randint(lo, hi)
    mult = 1.0
    if att.cls == "secutor" and move == "strike":
        mult *= 1.3
    if att.cls == "thrax" and move == "pilum":
        mult *= 1.25
    if att.cls == "murmillo" and move == "shield":
        mult *= 1.3
    if dfn.cls == "murmillo" and move == "pilum":
        mult *= 0.7
    if att.lion:
        mult *= 1.1 * (1.2 if att.hp < att.max_hp * 0.4 else 1.0)
    note = ""
    crit = CRIT * (2 if att.cls == "thrax" and move == "pilum" else 1)
    if rng.random() < crit:
        mult *= 1.5
        note = " Критический удар!"
        att.stats["crits"] += 1
    return max(1, int(d * mult)), note


def _hurt(f: Fighter, dmg: int) -> None:
    if dmg > 0:
        f.hp -= dmg
        f.rage = min(RAGE_MAX, f.rage + RAGE_HIT)


def _act(f: Fighter, move: str) -> str:
    if f.lion:
        return f"**{f.name}** {LION_ACT[move]}."
    return f"**{f.name}** " + {"strike": "бьёт мечом.", "pilum": "бросает пилум.",
                               "shield": "отбивает атаку щитом и бьёт в ответ."}[move]


def _loss(f: Fighter, dmg: int) -> str:
    return f"**{f.name}** теряет {dmg}."


def move_name(f: Fighter, move: str) -> str:
    """Ход для карточки: «⚔️ Удар», у льва «🐾 Прыжок»."""
    if move == "tangled":
        return "🕸️ в сети"
    return " ".join((LION_MOVES if f.lion else MOVES)[move])


def resolve(a: Fighter, b: Fighter, ma: str, mb: str, rng=random) -> str:
    """Один раунд. Меняет HP, ярость, сеть у бойцов; возвращает описание раунда.
    Ход «tangled» — боец опутан сетью и пропускает ход."""
    if ma == "finisher" and not a.can_finish():
        ma = "strike"
    if mb == "finisher" and not b.can_finish():
        mb = "strike"
    was_tangled = {a.id: ma == "tangled", b.id: mb == "tangled"}
    lines: list[str] = []

    if "finisher" not in (ma, mb) and "tangled" not in (ma, mb) and rng.random() < SLIP:
        text = "Оба поскользнулись на песке. Никто не ранен."
    elif "finisher" in (ma, mb):
        for att, dfn, m_att, m_dfn in ((a, b, ma, mb), (b, a, mb, ma)):
            if m_att != "finisher":
                continue
            att.rage = 0
            att.stats["finishers"] += 1
            lo, hi = DMG["strike"]
            d = rng.randint(lo, hi) * 2
            if m_dfn == "shield":
                d //= 2
                lines.append(f"💥 **{att.name}** наносит добивающий удар, щит гасит половину. {_loss(dfn, d)}")
            else:
                lines.append(f"💥 **{att.name}** наносит добивающий удар. {_loss(dfn, d)}")
            _hurt(dfn, d)
            att.stats["best"] = max(att.stats["best"], d)
        for att, dfn, m_att, m_dfn in ((a, b, ma, mb), (b, a, mb, ma)):
            if m_dfn == "finisher" and m_att in ("strike", "pilum"):   # встречный удар тоже доходит
                d, note = _roll(att, dfn, m_att, rng)
                if d:
                    lines.append(f"{_act(att, m_att)} {_loss(dfn, d)}{note}")
                    _hurt(dfn, d)
                elif note:
                    lines.append(note.strip())
        text = "\n".join(lines)
    elif "tangled" in (ma, mb):
        if ma == "tangled" and mb == "tangled":
            text = "Оба в сетях и пропускают ход. Никто не ранен."
        else:
            att, dfn, m = (b, a, mb) if ma == "tangled" else (a, b, ma)
            d, note = _roll(att, dfn, m, rng, dodgeable=False)
            _hurt(dfn, d)
            att.stats["best"] = max(att.stats["best"], d)
            text = f"🕸️ **{dfn.name}** в сети и пропускает ход. {_act(att, m)} {_loss(dfn, d)}{note}"
    elif ma == mb:
        if ma == "shield":
            text = ("Лев ждёт атаки, боец закрылся щитом." if a.lion or b.lion else "Оба закрылись щитами.") + " Никто не ранен."
        else:
            rng_lo = {"strike": (8, 16), "pilum": (6, 12)}[ma]
            da, db_ = rng.randint(*rng_lo), rng.randint(*rng_lo)
            _hurt(a, da)
            _hurt(b, db_)
            what = "Оба бьют мечами одновременно." if ma == "strike" else "Оба бросают пилумы одновременно."
            if a.lion or b.lion:
                what = "Боец и лев бьют одновременно."
            text = f"{what} {_loss(a, da)} {_loss(b, db_)}"
    else:
        att, dfn, m = (a, b, ma) if (ma, mb) in BEATS else (b, a, mb)
        d, note = _roll(att, dfn, m, rng)
        if m == "shield":
            att.rage = min(RAGE_MAX, att.rage + RAGE_BLOCK)
        if d:
            _hurt(dfn, d)
            att.stats["best"] = max(att.stats["best"], d)
            text = f"{_act(att, m)} {_loss(dfn, d)}{note}"
            if att.cls == "retiarius" and rng.random() < NET:
                dfn.tangled = True
                att.stats["nets"] += 1
                text += f"\n🕸️ **{att.name}** набрасывает сеть: **{dfn.name}** пропустит следующий ход."
        else:
            text = f"{_act(att, m)} {note}"
    for f in (a, b):              # сеть держит один ход
        if was_tangled[f.id]:
            f.tangled = False
    return text


# ---------- лев ----------

def lion_move(last_player_move: Optional[str], rng=random) -> str:
    """Лев чаще всего бьёт наугад, но иногда читает прошлый ход бойца и отвечает на него."""
    if last_player_move in BASIC and rng.random() < 0.35:
        return next(m for m in BASIC if (m, last_player_move) in BEATS)
    return rng.choice(BASIC)


def lion_tell(planned: str, rng=random) -> Optional[str]:
    """Повадка льва перед раундом (40% раундов). Верная в 80% случаев."""
    if rng.random() >= 0.4:
        return None
    shown = planned if rng.random() < 0.8 else rng.choice([m for m in BASIC if m != planned])
    return LION_TELLS[shown]


def winner_of(a: Fighter, b: Fighter, close: int = 10) -> tuple[Optional[int], bool]:
    """(победитель, нужен ли суд толпы). Оба на ногах и HP почти равны — решает толпа."""
    if a.hp <= 0 or b.hp <= 0:
        if a.hp == b.hp or (a.hp <= 0 and b.hp <= 0 and abs(a.hp - b.hp) <= close):
            return None, True
        return (a.id if a.hp > b.hp else b.id), False
    if abs(a.hp - b.hp) <= close:
        return None, True
    return (a.id if a.hp > b.hp else b.id), False


def bar(hp: int, top: int, lost: int = 0) -> str:
    """Полоска здоровья: зелёная, ниже половины жёлтая, ниже четверти красная."""
    hp = max(hp, 0)
    full = min(10, max(1, round(hp / top * 10))) if hp else 0
    colour = "🟩" if hp * 2 > top else "🟨" if hp * 4 > top else "🟥"
    return f"{colour * full}{'⬛' * (10 - full)} **{hp}**/{top}" + (f" (−{lost})" if lost > 0 else "")


def status(f: Fighter, mark: str = "", lost: int = 0) -> str:
    """Боец в карточке: имя и класс, здоровье, ярость."""
    lines = [f"**{f.name}**" + ("" if f.lion else f", {CLASSES[f.cls]['name']}") + (f" · {mark}" if mark else ""),
             bar(f.hp, f.max_hp, lost)]
    if not f.lion:
        full = f.rage * 5 // RAGE_MAX
        lines.append(f"{'🟧' * full}{'⬛' * (5 - full)} " + ("**ярость полная, можно добить!**" if f.can_finish() else f"ярость {f.rage}"))
    if f.tangled:
        lines.append("В сети: пропустит ход")
    return "\n".join(lines)
