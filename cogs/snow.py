"""Снежки в Колизее (Павел, 2026-12-28): новогодняя игра, до cogs/holiday.py END (14 января).

Одна доска в ветке «Арена Колизея»: «Бросить снежок» (раз в 5 минут) и «Ответить» — тому, кто в тебя попал.
Ответ времени не ждёт, но на каждое попадание он один, и на сам ответ ответить нельзя: иначе двое
перекидывались бы без конца. Попал +1, прямо в лоб +3. Доска правится на месте.
Попали — человека тегаем в той же ветке, через 10 минут тег удаляется (Павел, 2026-12-30). За промахи не тегаем.
Сверху картинка: сцена по исходу последнего броска (assets/newyear/snow, «start» — пока не бросали).
14 января бот пишет в канал Колизея, кто самый меткий, и убирает доску. Броски остаются в data/snow.db.
"""
import asyncio
import json
import logging
import random
import sqlite3
import time
from collections import Counter, deque
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands, tasks

import config
from cogs import colosseum as C
from cogs.holiday import active
from cogs.util import SqlMixin, connect_db, get_thread

log = logging.getLogger("snow")

DB_PATH: Path = config.DATA_DIR / "snow.db"
COOLDOWN = 5 * 60
TAG_TTL = 10 * 60   # сколько висит тег того, в кого попали
ART = Path(__file__).resolve().parent.parent / "assets" / "newyear" / "snow"
ART_VERSION = 2     # перерисовали картинки — подними номер, доска один раз обновится
EDIT_PAUSE = 2      # секунд между правками доски, когда бросают сразу несколько человек
HIT_SCENES = ("hit", "hit2", "hit3", "hit4")
# Картинка показывает то, что написано (Павел, 2026-12-30): слова из фразы → файл. Нет в списке — картинка исхода.
# Меняешь фразу или добавляешь новую с конкретным предметом — поправь и здесь (сверяет tests/smoke.py Прокуратора).
SCENES = {
    "hit": {"изображает снеговика": "hit2", "сидит в снегу": "hit4", "садится в сугроб": "hit4"},
    "miss": {"во льва": "miss_lion", "за трибуны": "miss_stands", "в снеговика": "miss", "ветер против": "miss_wind",
             "рассыпается": "miss_crumble", "сосульку": "miss_icicle", "на ёлке": "miss_tree"},
    "dodge": {"пригибается": "dodge_duck", "закрывается щитом": "dodge", "ест его": "dodge_eat", "за ящиками": "dodge_box",
              "зевает": "dodge_step", "мечом": "dodge_sword"},
    "self": {"строго вверх": "self", "ныряет в сугроб": "self_slip", "от щита": "self_shield"},
}
POINTS = {"hit": 1, "head": 3}
CHANCES = {"hit": 60, "head": 10, "miss": 14, "dodge": 12, "self": 4}   # в процентах; было 52% попаданий, Павел мазал 4 раза подряд
UNLUCKY = 2         # после стольких неудач подряд следующий бросок точно попадает
MARKS = {"hit": "💥", "head": "🎯", "miss": "💨", "dodge": "🛡️", "self": "🤕"}
RESULT_WORD = {"hit": "попадание", "head": "в лоб", "miss": "мимо", "dodge": "уворот", "self": "в себя"}
BAR = 5             # снежинок в полоске у самого меткого

# {a} — кто бросает, {b} — в кого. Имена не склоняем и род не угадываем: только настоящее время.
PHRASES = {
    "hit": [
        "{a} попадает: {b} ищет щит в сугробе.",
        "{a} попадает: у {b} снег за шиворотом.",
        "{a} попадает точно в щит. {b} сидит в снегу.",
        "{a} попадает: {b} изображает снеговика.",
        "{a} попадает: {b} роняет ящик с припасами.",
        "{a} попадает прямо в кружку. {b} пьёт чай со льдом.",
        "{a} попадает: {b} требует подкрепления.",
        "{a} попадает: {b} вытряхивает снег из сапога.",
        "{a} попадает: {b} садится в сугроб и делает вид, что так и надо.",
        "{a} попадает: {b} выплёвывает снег и грозит кулаком.",
        "{a} попадает: {b} зовёт санитара и просит чаю.",
        "{a} попадает: у {b} на каске вырастает сугроб.",
        "{a} попадает: {b} мечтает о бункере с печкой.",
        "{a} попадает: {b} скользит по льду до самых ворот.",
    ],
    "head": [
        "{a} попадает прямо в лоб! {b} видит звёзды.",
        "{a} попадает прямо в лоб! {b} салютует и падает в сугроб.",
        "{a} попадает прямо в лоб! {b} забывает пароль от склада.",
        "{a} попадает прямо в лоб! Трибуны встают, {b} лежит.",
        "{a} попадает прямо в лоб! Каска {b} звенит на весь Колизей.",
        "{a} попадает прямо в лоб! Лев аплодирует, {b} считает снежинки.",
    ],
    "miss": [
        "{a} бросает в {b}, но попадает во льва. Лев запоминает.",
        "{a} бросает в {b}, а снежок улетает за трибуны.",
        "{a} бросает в {b} и попадает в снеговика.",
        "{a} бросает в {b}, но ветер против.",
        "{a} бросает в {b}, снежок рассыпается в воздухе.",
        "{a} бросает в {b} и сбивает сосульку с Колизея.",
        "{a} бросает в {b}, но снежок застревает на ёлке.",
    ],
    "dodge": [
        "{a} бросает, {b} пригибается.",
        "{a} бросает, {b} закрывается щитом.",
        "{a} бросает, {b} ловит снежок и ест его.",
        "{a} бросает, {b} прячется за ящиками.",
        "{a} бросает, {b} делает шаг в сторону и зевает.",
        "{a} бросает, {b} отбивает снежок мечом.",
    ],
    "self": [
        "{a} целится в {b}, но бросает строго вверх. Снежок возвращается.",
        "{a} целится в {b}, поскальзывается и ныряет в сугроб.",
        "{a} целится в {b}. Снежок отскакивает от щита и летит обратно в лоб.",
    ],
}


# ---------- база ----------

class DB(SqlMixin):
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(exist_ok=True)
        self.conn = connect_db(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS throws (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                a_id     INTEGER NOT NULL,
                b_id     INTEGER NOT NULL,
                a_name   TEXT NOT NULL,
                b_name   TEXT NOT NULL,
                result   TEXT NOT NULL,      -- hit / head / miss / dodge / self
                text     TEXT NOT NULL,
                reply_to INTEGER UNIQUE,     -- на какой бросок это ответ
                ts       INTEGER NOT NULL
            );
            """
        )
        self.conn.commit()

    def ready_at(self, uid: int) -> int:
        """Когда можно бросать снова. Ответы не считаются."""
        row = self.q("SELECT MAX(ts) AS t FROM throws WHERE a_id = ? AND reply_to IS NULL", (uid,))[0]
        return (row["t"] or 0) + COOLDOWN

    def unanswered(self, uid: int) -> list[dict]:
        """Попадания в человека, на которые он ещё не ответил, свежие первыми."""
        return self.q("SELECT * FROM throws t WHERE b_id = ? AND result IN ('hit', 'head') AND reply_to IS NULL "
                      "AND NOT EXISTS (SELECT 1 FROM throws r WHERE r.reply_to = t.id) ORDER BY id DESC", (uid,))


db: Optional[DB] = None
_said: deque = deque(maxlen=12)   # недавние фразы: подряд не повторяем


def name_of(member) -> str:
    return discord.utils.escape_markdown(member.display_name)


def throw(a, b, reply_to: Optional[int] = None) -> tuple[str, str]:
    """Бросок: случайный исход → запись в базу. Возвращает (исход, фраза)."""
    odds = CHANCES
    last = db.q("SELECT result FROM throws WHERE a_id = ? ORDER BY id DESC LIMIT ?", (a.id, UNLUCKY))
    if len(last) == UNLUCKY and not any(r["result"] in POINTS for r in last):
        odds = {k: v for k, v in CHANCES.items() if k in POINTS} or CHANCES
    result = random.choices(list(odds), weights=list(odds.values()))[0]
    phrase = random.choice([p for p in PHRASES[result] if p not in _said] or PHRASES[result])
    _said.append(phrase)
    text = phrase.format(a=f"**{name_of(a)}**", b=f"**{name_of(b)}**")
    db.x("INSERT INTO throws (a_id, b_id, a_name, b_name, result, text, reply_to, ts) VALUES (?,?,?,?,?,?,?,?)",
         (a.id, b.id, name_of(a), name_of(b), result, text, reply_to, int(time.time())))
    return result, text


def standings() -> tuple[list[dict], list[tuple[int, int]], dict[int, str]]:
    """(меткие: [{id, points, heads, throws}], мишени: [(id, попаданий)], имена). При равных очках выше тот,
    у кого больше бросков в лоб, потом — кто потратил меньше снежков."""
    rows = db.q("SELECT * FROM throws ORDER BY id")
    points, heads, total, hits, names = Counter(), Counter(), Counter(), Counter(), {}
    for r in rows:
        names[r["a_id"]], names[r["b_id"]] = r["a_name"], r["b_name"]
        total[r["a_id"]] += 1
        if r["result"] in POINTS:
            points[r["a_id"]] += POINTS[r["result"]]
            heads[r["a_id"]] += r["result"] == "head"
            hits[r["b_id"]] += 1
    top = [{"id": u, "points": p, "heads": heads[u], "throws": total[u]} for u, p in points.items()]
    top.sort(key=lambda t: (-t["points"], -t["heads"], t["throws"]))
    return top, hits.most_common(), names


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    return f"{n} {few if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else many}"


def score(n: int) -> str:
    return plural(n, "очко", "очка", "очков")


# ---------- доска ----------

def told(row) -> Optional[str]:
    """Картинка к словам броска. Имена убираем: в нике может стоять что угодно."""
    text = row["text"].replace(row["a_name"], "").replace(row["b_name"], "")
    return next((pic for words, pic in SCENES.get(row["result"], {}).items() if words in text), None)


def scene() -> str:
    """Какую картинку показать: по последнему броску. Попадания без своей картинки идут по кругу и не повторяют прежнюю."""
    row = db.q("SELECT * FROM throws ORDER BY id DESC LIMIT 1")
    if not row:
        return "start"
    if row[0]["result"] != "hit":
        return told(row[0]) or row[0]["result"]
    n, shown = -1, ""
    for r in db.q("SELECT * FROM throws WHERE result = 'hit' ORDER BY id"):
        shown = told(r)
        n = HIT_SCENES.index(shown) if shown else (n + 1) % len(HIT_SCENES)
        shown = HIT_SCENES[n]
    return shown


def board_embeds(guild, picture: bool = True) -> list[discord.Embed]:
    """Картинка, под ней карточка. Значки стоят не в начале строк: там TRIBUNUS их убирает (cogs/theme.py)."""
    top, targets, names = standings()

    def who(uid: int) -> str:
        m = guild.get_member(uid) if guild is not None else None
        return C.short(name_of(m) if m is not None else names[uid])

    last = db.q("SELECT * FROM throws ORDER BY id DESC LIMIT 5")
    lines = []
    if last:   # разделы с заголовками, один бросок — одна строка (Павел, 2026-12-30: «сливается в кашу»)
        r = last[0]
        text = r["text"].replace(f"**{r['a_name']}**", f"**{C.short(r['a_name'])}**").replace(
            f"**{r['b_name']}**", f"**{C.short(r['b_name'])}**")
        lines += ["### Последний бросок", f"\u200b{MARKS[r['result']]} {text}"]
        if last[1:]:
            lines += ["### До этого", *(f"<t:{r['ts']}:t> {MARKS[r['result']]} {C.short(r['a_name'])} → {C.short(r['b_name'])}, "
                                        f"{RESULT_WORD[r['result']]}" for r in last[1:])]
    else:
        lines.append("### Снег ещё не тронут. Первый бросок за тобой!")
    if top:
        lines.append("### \u200b🏆 Самые меткие")
        for i, t in enumerate(top[:5]):
            place = "🥇🥈🥉"[i] if i < 3 else f"**{i + 1}.**"
            bar = "❄" * max(1, round(BAR * t["points"] / top[0]["points"]))
            lines.append(f"\u200b{place} `{bar.ljust(BAR, '·')}` **{t['points']}** {who(t['id'])}")
    if targets:
        uid, n = targets[0]
        lines += ["### \u200b⛄ Главная мишень", f"**{who(uid)}**, {plural(n, 'попадание', 'попадания', 'попаданий')}"]
    e = discord.Embed(title="❄️ Снежная битва", description="\n".join(lines), color=0x5DADE2)
    e.set_footer(text="Попал +1, в лоб +3. Игра до 14 января.\nБросок раз в 5 минут, ответ сразу.")
    if not picture:
        return [e]
    return [discord.Embed(color=0x5DADE2).set_image(url=f"attachment://{scene()}.jpg"), e]


async def update_board(client: discord.Client) -> None:
    """Доска в нынешней ветке Арены: есть — поправить, нет — поставить. Саму ветку создаёт cogs/colosseum.py."""
    thread = await get_thread(client, C.db.meta("arena_thread"), unarchive=True)
    if thread is None:
        return
    path = ART / f"{scene()}.jpg"
    me = getattr(thread.guild, "me", None)
    picture = path.exists() and (me is None or thread.permissions_for(me).attach_files)
    embeds, view = board_embeds(thread.guild, picture), SnowPanel()
    look = json.dumps([[e.to_dict() for e in embeds], view.to_components(), ART_VERSION], ensure_ascii=False, sort_keys=True, default=str)
    files = [discord.File(path)] if picture else []
    try:
        if db.meta("board") and db.meta("thread") == str(thread.id):
            if db.meta("look") == look:   # ничего не изменилось — картинку заново не грузим
                return
            try:
                await thread.get_partial_message(int(db.meta("board"))).edit(embeds=embeds, view=view, attachments=files)
                db.set_meta("look", look)
                return
            except discord.NotFound:
                files = [discord.File(path)] if picture else []   # прежний файл уже прочитан
        msg = await thread.send(embeds=embeds, view=view, files=files, silent=True,
                                allowed_mentions=discord.AllowedMentions.none())
        db.set_meta("look", look)
        await drop_board(client)   # осталась в прежней ветке, если Арену пересоздали
        db.set_meta("thread", str(thread.id))
        db.set_meta("board", str(msg.id))
        try:
            await msg.pin(reason="Снежки")
        except discord.HTTPException:
            pass
    except discord.HTTPException as e:
        log.warning("Доска снежков: %s", e)


async def drop_board(client: discord.Client) -> None:
    if not db.meta("board"):
        return
    thread = await get_thread(client, db.meta("thread"), unarchive=True)
    if thread is not None:
        try:
            await thread.get_partial_message(int(db.meta("board"))).delete()
        except discord.NotFound:
            pass
    db.set_meta("board", "")


_dirty = False
_working = False


async def refresh(client: discord.Client) -> None:
    """Правки доски идут по одной; броски, пришедшие за это время, попадают в следующую."""
    global _dirty, _working
    _dirty = True
    if _working:
        return
    _working = True
    try:
        while _dirty and active():
            _dirty = False
            await update_board(client)
            await asyncio.sleep(EDIT_PAUSE)
    finally:
        _working = False


# ---------- финал ----------

def final_embed(guild) -> Optional[discord.Embed]:
    top, targets, names = standings()
    if not top:
        return None

    def who(uid: int) -> str:
        m = guild.get_member(uid) if guild is not None else None
        return name_of(m) if m is not None else names[uid]

    best = top[0]
    lines = [f"Самый меткий: **{who(best['id'])}**, {score(best['points'])}."]
    lines += [f"{i}. {who(t['id'])}: {score(t['points'])}" for i, t in enumerate(top[1:3], 2)]
    uid, n = targets[0]
    lines.append(f"Главная мишень: **{who(uid)}**, {plural(n, 'попадание', 'попадания', 'попаданий')}.")
    total = db.q("SELECT COUNT(*) AS n FROM throws")[0]["n"]
    lines.append(f"Всего брошено: {plural(total, 'снежок', 'снежка', 'снежков')}. Снег растаял, до следующей зимы!")
    return discord.Embed(title="❄️ Снежная битва окончена", description="\n".join(lines), color=0x5DADE2)


async def finish(client: discord.Client) -> None:
    """Объявить победителя и убрать доску. Не вышло — повторится через несколько минут."""
    if db.meta("finished"):
        return
    if not db.meta("announced"):
        channel = C.colosseum_channel(client)
        e = final_embed(getattr(channel, "guild", None))
        if e is not None:
            if channel is None:
                return
            await channel.send(embed=e, silent=True, allowed_mentions=discord.AllowedMentions.none())
        db.set_meta("announced", "1")
    await drop_board(client)
    db.set_meta("finished", "1")


# ---------- кнопки ----------

RESULT_NOTE = {"hit": "+1 очко", "head": "+3 очка", "miss": "Мимо", "dodge": "Увернулись", "self": "Снежок прилетел в тебя"}


def refusal(member) -> Optional[str]:
    if not active():
        return "Снег растаял, игра закончилась."
    if not C.is_fighter(member):
        return "⛔ В снежки играют легионеры, союзники и гладиаторы."
    return None


def wait_text(uid: int) -> Optional[str]:
    at = db.ready_at(uid)
    return f"Лепишь новый снежок. Следующий бросок <t:{at}:R>." if at > time.time() else None


async def tell(client: discord.Client, target, result: str, text: str, answer: bool = False) -> None:
    """Тегнуть того, в кого попали. На человека — один тег: новый заменяет прежний.
    Без звука: иначе всплывающее уведомление приходит всем, кто сидит в ветке (Павел, 2026-12-30)."""
    if result not in POINTS:
        return
    from cogs.janitor import later
    thread = await get_thread(client, C.db.meta("arena_thread"), unarchive=True)
    if thread is None:
        return
    view = SnowPanel()
    view.remove_item(view.throw_btn)
    kw = {} if answer else {"view": view}   # на ответный снежок ответить нельзя
    try:
        msg = await thread.send(f"❄️ <@{target.id}>, в тебя {'бросили в ответ' if answer else 'попали'}! {text}", silent=True,
                                allowed_mentions=discord.AllowedMentions(users=[target], roles=False, everyone=False), **kw)
        later(msg, TAG_TTL)
        old = db.meta(f"tag:{target.id}")
        db.set_meta(f"tag:{target.id}", str(msg.id))
        if old:
            await thread.get_partial_message(int(old)).delete()
    except discord.NotFound:
        pass   # прежний тег уже удалён по сроку
    except discord.HTTPException as e:
        log.warning("Тег о снежке: %s", e)


class TargetView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=120)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="В кого бросить?")
    async def pick(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        me, target = interaction.user, select.values[0]
        stop = refusal(me) or wait_text(me.id)   # могли открыть два списка сразу
        if stop is None:
            again = ("В себя не бросают. Выбери другого." if target.id == me.id else
                     "Боты снега не чувствуют. Выбери человека." if target.bot else
                     "Этот человек не играет в Колизее. Выбери другого." if not C.is_fighter(target) else None)
            if again:
                await interaction.response.edit_message(content=again, view=TargetView())
                return
            result, text = throw(me, target)
            self.stop()
            await interaction.response.edit_message(content=f"{text}\n{RESULT_NOTE[result]}.", view=None)
            await tell(interaction.client, target, result, text)
            await refresh(interaction.client)
            return
        self.stop()
        await interaction.response.edit_message(content=stop, view=None)


class SnowPanel(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Бросить снежок", emoji="❄️", style=discord.ButtonStyle.primary, custom_id="snow:throw")
    async def throw_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        stop = refusal(interaction.user) or wait_text(interaction.user.id)
        if stop:
            await C.say(interaction, stop)
            return
        await C.say(interaction, "В кого бросить?", view=TargetView())

    @discord.ui.button(label="Ответить", emoji="↩️", style=discord.ButtonStyle.secondary, custom_id="snow:reply")
    async def reply_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        me = interaction.user
        stop = refusal(me)
        if stop:
            await C.say(interaction, stop)
            return
        for hit in db.unanswered(me.id):
            enemy = interaction.guild.get_member(hit["a_id"])
            if enemy is not None:   # ушедших с сервера пропускаем
                result, text = throw(me, enemy, reply_to=hit["id"])
                await C.say(interaction, f"{text}\n{RESULT_NOTE[result]}.")
                await tell(interaction.client, enemy, result, text, answer=True)
                await refresh(interaction.client)
                return
        await C.say(interaction, "Отвечать некому: новых попаданий в тебя нет. На ответный снежок ответить нельзя, "
                                 "но можно бросить обычный.")


class Snow(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.ticker.start()

    async def cog_unload(self) -> None:
        self.ticker.cancel()

    @tasks.loop(minutes=5)
    async def ticker(self) -> None:
        try:
            if active():
                await refresh(self.bot)
            elif not _working:
                await finish(self.bot)
        except Exception:
            log.exception("Снежки")

    @ticker.before_loop
    async def _wait(self) -> None:
        await self.bot.wait_until_ready()
        await asyncio.sleep(45)   # сначала Колизей проверит ветку Арены


async def setup(bot: commands.Bot) -> None:
    global db
    db = DB(DB_PATH)
    bot.add_view(SnowPanel())   # и после праздников: нажатие на старую доску получит ответ
    await bot.add_cog(Snow(bot))
