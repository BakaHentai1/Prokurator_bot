"""Колизей: дуэли, Арена, титулы гладиаторов, турниры; «Своя игра» — в cogs/certamen.py.

Дуэль идёт в закрытой ветке, которую видят только двое бойцов. После боя ветка удаляется,
а в Колизее остаётся одно короткое сообщение с итогом.

Перед боем каждый выбирает класс гладиатора. Ходы каждый раунд (тайно): ⚔️ Удар бьёт 🏹 Пилум,
🏹 Пилум пробивает 🛡️ Щит, 🛡️ Щит блокирует ⚔️ Удар; ярость открывает 💥 Добить. До 10 раундов,
минута на ход. Почти вровень — решает суд толпы в Арене. Под итогом — кнопка «🔁 Реванш».
🦁 Лев — бой с ботом для тренировки, на рейтинг не влияет. Механика — cogs/gladiators.py.
Ставки на бои и призы турниров в денариях — cogs/treasury.py (пока выключено: модуль не загружается).
Союзников тоже можно вызывать (Колизей им открыт). Роль «Гладиатор» — только за победу над львом.
Турниры объявляют Сенаторы и Принцепс: быстрый (сетка) или долгий (cogs/league.py — по победам за несколько дней).
Рейтинги и таблица 10 последних боёв (data/arena_log.json) — скрытым ответом: меню «Колизей…» → «Рейтинги».

Титулы по победам: Тирон → Гладиатор → Ветеран арены → Примус палус → Легенда Колизея.
Турниры: объявляют Принцепс, Консулы, Сенат; победитель получает роль «Чемпион Арены».
/колизей — закреплённая панель. Данные — в отдельном файле data/colosseum.db.
"""
import asyncio
import json
import logging
import random
import re
import sqlite3
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from cogs.util import connect_db, get_thread, SqlMixin
from cogs import gladiators as G
from cogs import treasury as T
from cogs.pictures import framed, pic, turn
from cogs.consulate import can_create, has_any, is_admin, legion_roles

log = logging.getLogger("colosseum")

DB_PATH: Path = config.DATA_DIR / "colosseum.db"
MAX_ROUNDS = 10
MOVE_TIMEOUT = 60
INVITE_TIMEOUT = 300
CHAMPION_ROLE = "Чемпион Арены"
GLADIATOR_ROLE = "Гладиатор"          # даёт доступ только в Колизей; выдаётся за победу над львом
LOG_FILE: Path = config.DATA_DIR / "arena_log.json"   # последние бои для таблицы матчей

TITLES = [(50, "👑 Легенда Колизея"), (30, "🦁 Примус палус"), (15, "🗡️ Ветеран арены"),
          (5, "⚔️ Гладиатор"), (1, "🔰 Тирон")]


# ---------- база ----------

class DB(SqlMixin):
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(exist_ok=True)
        self.conn = connect_db(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS duels (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                a_id          INTEGER NOT NULL,
                b_id          INTEGER NOT NULL,
                winner_id     INTEGER,          -- NULL — ничья
                result        TEXT    NOT NULL,  -- win / draw / declined / noshow
                rounds        INTEGER NOT NULL DEFAULT 0,
                a_hp          INTEGER NOT NULL DEFAULT 0,
                b_hp          INTEGER NOT NULL DEFAULT 0,
                tournament_id INTEGER,
                ts            INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tournaments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT    NOT NULL,
                channel_id  INTEGER NOT NULL,
                message_id  INTEGER,
                starts_at   INTEGER NOT NULL,
                author_id   INTEGER NOT NULL,
                status      TEXT    NOT NULL DEFAULT 'signup',   -- signup / running / done / cancelled
                round       INTEGER NOT NULL DEFAULT 0,
                winner_id   INTEGER
            );
            CREATE TABLE IF NOT EXISTS t_players (
                tournament_id INTEGER NOT NULL,
                user_id       INTEGER NOT NULL,
                alive         INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (tournament_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS t_matches (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                tournament_id INTEGER NOT NULL,
                round         INTEGER NOT NULL,
                a_id          INTEGER NOT NULL,
                b_id          INTEGER,                         -- NULL — проход без боя
                winner_id     INTEGER,
                status        TEXT NOT NULL DEFAULT 'pending'  -- pending / running / done
            );
            CREATE TABLE IF NOT EXISTS quiz_custom (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                question TEXT NOT NULL,
                correct  TEXT NOT NULL,
                wrong    TEXT NOT NULL                          -- через «|»
            );
            CREATE TABLE IF NOT EXISTS quiz_posts (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                qkey       TEXT    NOT NULL,
                question   TEXT    NOT NULL,
                options    TEXT    NOT NULL,                    -- через «|»
                correct    INTEGER NOT NULL,                    -- индекс верного
                channel_id INTEGER NOT NULL,
                message_id INTEGER,
                posted_at  INTEGER NOT NULL,
                status     TEXT    NOT NULL DEFAULT 'open'
            );
            CREATE TABLE IF NOT EXISTS quiz_answers (
                post_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                correct INTEGER NOT NULL,
                points  INTEGER NOT NULL,
                ts      INTEGER NOT NULL,
                PRIMARY KEY (post_id, user_id)
            );
            """
        )
        self.conn.commit()


    def record(self, user_id: int) -> tuple[int, int, int]:
        wins = self.q("SELECT COUNT(*) AS n FROM duels WHERE winner_id = ?", (user_id,))[0]["n"]
        losses = self.q("SELECT COUNT(*) AS n FROM duels WHERE result = 'win' AND winner_id != ? "
                        "AND (a_id = ? OR b_id = ?)", (user_id, user_id, user_id))[0]["n"]
        draws = self.q("SELECT COUNT(*) AS n FROM duels WHERE result = 'draw' AND (a_id = ? OR b_id = ?)",
                       (user_id, user_id))[0]["n"]
        return wins, losses, draws


db: Optional[DB] = None
busy: set[int] = set()   # кто сейчас в дуэли


def title_for(wins: int) -> Optional[str]:
    for need, title in TITLES:
        if wins >= need:
            return title
    return None


def colosseum_channel(client: discord.Client) -> Optional[discord.TextChannel]:
    cid = db.meta("channel_id")
    if cid:
        return client.get_channel(int(cid))
    guild = client.get_guild(config.GUILD_ID) if hasattr(client, "get_guild") else None
    for c in getattr(guild, "text_channels", []):  # панель ещё не ставили — канал по названию
        if "колизей" in c.name.casefold():
            return c
    return None


def arena_parent(ch):
    """Ветки создаются только в канале, не в ветке."""
    return ch.parent if isinstance(ch, discord.Thread) else ch


ARENA_NAME = "🏟️ Арена Колизея"


async def arena_thread(client: discord.Client, repost: bool = False) -> Optional[discord.abc.Messageable]:
    """Ветка «🏟️ Арена Колизея»: панель (дуэль, лев, своя игра, меню с рейтингами, последние 5 боёв). Таблиц в ветке нет: Павел
    просил не засорять её (2026-12-29). Сам канал Колизея остаётся чатом для мемов и видео."""
    from cogs.janitor import edit_cached
    channel = colosseum_channel(client)
    if channel is None:
        return None
    thread = await get_thread(client, db.meta("arena_thread"), unarchive=True)
    try:
        if thread is None:
            thread = await channel.create_thread(name=ARENA_NAME, auto_archive_duration=10080,
                                                 type=discord.ChannelType.public_thread, reason="Арена Колизея")
            db.set_meta("arena_thread", str(thread.id))
            db.set_meta("arena_panel", "")
            await ping_arena(client, thread)   # сначала пинг ролей, под ним панель и таблицы
        await learn_names(client, [r["u"] for r in db.q(TOP_SQL)[:3]])   # ники для топ-3
        for key, make in (("arena_panel", lambda: {"embed": panel_embed(), "view": ColosseumPanel()}),):
            mid = db.meta(key)
            if mid and repost:
                try:
                    await thread.get_partial_message(int(mid)).delete()
                except discord.HTTPException:
                    pass
                mid = ""
            if mid:
                try:
                    if not await panel_picture(thread, make):   # картинка прежняя — правим только текст
                        await edit_cached(thread.get_partial_message(int(mid)), **make())
                    continue
                except discord.NotFound:
                    pass
            name = panel_art()
            art = pic(name, thread) if key == "arena_panel" else {}
            msg = await thread.send(**make(), **art, allowed_mentions=discord.AllowedMentions.none())
            db.set_meta(key, str(msg.id))
            if key == "arena_panel":
                db.set_meta("arena_picture", f"{msg.id}:{PANEL_ART}:{name}" if art else "")
                try:
                    await msg.pin(reason="Панель Колизея")
                except discord.HTTPException:
                    pass
        if db.meta("arena_ping_v2") is None:  # пинг остаётся — ветка видна у легионеров, союзников, гладиаторов
            await ping_arena(client, thread)
        await drop_tables(thread)
    except discord.HTTPException as e:
        log.warning("Ветка арены: %s", e)
        return thread or channel
    if db.meta("fight_cards_cleaned") != "2" and thread is not None:  # старые карточки итогов боёв и игр — убрать
        try:
            me = thread.guild.me.id
            async for m in thread.history(limit=500):
                t = m.embeds[0].title if m.author.id == me and m.embeds else ""
                if t and ((" vs " in t and (t.startswith("⚔️") or t.startswith("🦁")))
                          or (t.startswith("🏛️ Своя игра") and "итоги" in t)):
                    try:
                        await m.delete()
                    except discord.HTTPException:
                        pass
        except (discord.HTTPException, AttributeError):
            pass
        db.set_meta("fight_cards_cleaned", "2")
    if db.meta("arena_cleaned") != "1":  # старая панель прямо в канале больше не нужна
        try:
            for m in await channel.pins():
                ids = {getattr(c, "custom_id", None) for row in m.components for c in getattr(row, "children", [])}
                if m.author.id == client.user.id and ids & {"col:duel", "col:menu", "col:cert", "col:lion"}:
                    await m.delete()
        except discord.HTTPException:
            pass
        db.set_meta("arena_cleaned", "1")
    return thread


PANEL_ART = 3   # перерисовали картинки в assets/colosseum — подними номер, и бот один раз заменит её на панели


def last_fight() -> Optional[dict]:
    return next((r for r in reversed(load_log()) if r.get("kind") in (None, "duel", "tour", "lion")), None)


def panel_art() -> str:
    """Картинка панели — по исходу последнего боя, как у доски снежков (Павел, 2026-12-31). Ничья или боёв не было — арена."""
    r = last_fight()
    if r is None or not r.get("winner"):
        return "arena"
    return r.get("art") or ("victory" if r.get("kind") != "lion" else "lion_win" if r["winner"] == "a" else "lion_lose")


def last_result() -> str:
    """Итог последнего боя под картинкой панели: кто победил, что на картинке, полоски здоровья обоих (Павел, 2026-12-31)."""
    r = last_fight()
    if r is None:
        return ""
    a, b = (r[k] if r.get("kind") == "lion" and k == "b" else discord.utils.escape_markdown(short(r[k])) for k in "ab")
    if r.get("winner"):
        won, lost = (a, b) if r["winner"] == "a" else (b, a)
        lines = [won_line(won, lost, r["rounds"]) if r.get("rounds") else fight_line(r) + ".", SCENES.get(panel_art(), "")]
    else:
        lines = [f"**{a}** и **{'лев' if r.get('kind') == 'lion' else b}** бьются до конца, но победителя нет. Ничья."]
    lines = [x for x in lines if x]
    hp = re.match(r"(\d+):(\d+)", r.get("score") or "")
    for name, left, mark in zip((a, b), hp.groups() if hp else (), (r.get("a_cls"), r.get("b_cls"))):
        cls = next((c for c in (*G.CLASSES.values(), G.LION) if c["emoji"] == mark), None)
        if cls is not None:
            lines += ["", f"**{name}**" + ("" if cls is G.LION else f", {cls['name']}"), G.bar(int(left), cls["hp"])]
    return "\n".join(lines)


async def panel_picture(thread, make) -> bool:
    """Сменить картинку панели вместе с текстом, одной правкой. False — картинка уже та, что нужна (или её нельзя приложить)."""
    mid, name = db.meta("arena_panel"), panel_art()
    if db.meta("arena_picture") == f"{mid}:{PANEL_ART}:{name}":
        return False
    art = pic(name, thread)
    if not art:
        return False
    await thread.get_partial_message(int(mid)).edit(attachments=[art["file"]], **make())
    db.set_meta("arena_picture", f"{mid}:{PANEL_ART}:{name}")
    return True


async def arena_out(client: discord.Client) -> Optional[discord.abc.Messageable]:
    """Куда писать итоги боёв: ветка арены, иначе канал Колизея."""
    return await arena_thread(client) or colosseum_channel(client)


async def drop_tables(thread) -> None:
    """Прежнее сообщение с рейтингами под панелью — убрать (данные в базе, показывает пункт меню «Рейтинги»)."""
    mid = db.meta("arena_top")
    if not mid:
        return
    try:
        await thread.get_partial_message(int(mid)).delete()
    except discord.NotFound:
        pass
    db.set_meta("arena_top", "")


async def post_fame(client: discord.Client, embed: discord.Embed, view: Optional[discord.ui.View] = None,
                    picture: str = "champion") -> None:
    """Карточка в ветку Арены (сейчас — только чемпион турнира)."""
    where = await arena_out(client)
    if where is None:
        return
    try:
        kw = {"view": view} if view is not None else {}
        kw |= framed(picture, where, embed)
        await where.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), **kw)
    except discord.HTTPException as e:
        log.warning("Итог боя в арену: %s", e)


def is_legion(member: discord.abc.User) -> bool:
    return is_admin(member) or has_any(member, legion_roles())


def is_gladiator(member) -> bool:
    return any(r.name == GLADIATOR_ROLE for r in getattr(member, "roles", []))


def is_ally(member) -> bool:
    return bool(config.ALLY_ROLE_ID) and has_any(member, {config.ALLY_ROLE_ID})


def is_fighter(member) -> bool:
    """Кто выходит на арену: легионеры, союзники и все, у кого уже есть роль «Гладиатор»."""
    return is_legion(member) or is_ally(member) or is_gladiator(member)


async def gladiator_role(client: discord.Client, guild) -> Optional[discord.Role]:
    """Роль «Гладиатор» без общих прав: видит и пишет только в Колизее (права на самом канале)."""
    if guild is None or not hasattr(guild, "roles"):
        return None
    role = discord.utils.get(guild.roles, name=GLADIATOR_ROLE)
    try:
        if role is None:
            role = await guild.create_role(name=GLADIATOR_ROLE, permissions=discord.Permissions.none(),
                                           colour=discord.Colour.dark_red(), reason="Бойцы арены")
        channel = colosseum_channel(client)
        if channel is not None and db.meta("gladiator_overwrite") != str(role.id):
            await channel.set_permissions(role, view_channel=True, send_messages=True, read_message_history=True,
                                          send_messages_in_threads=True, attach_files=True, embed_links=True,
                                          add_reactions=True, reason="Гладиаторы видят Колизей")
            db.set_meta("gladiator_overwrite", str(role.id))
    except discord.HTTPException as e:
        log.warning("Роль «Гладиатор»: %s (нужны права «Управлять ролями» и «Управлять каналами»)", e)
    return role


async def ping_arena(client: discord.Client, thread) -> None:
    """Пинг ролей в ветке арены (легионеры, союзники, гладиаторы). Новый заменяет старый.
    Союзникам заодно открывается Колизей — чтобы они видели арену и могли сражаться."""
    guild = getattr(thread, "guild", None)
    ids = [config.MEMBER_ROLE_ID, config.ALLY_ROLE_ID]
    glad = discord.utils.get(getattr(guild, "roles", []), name=GLADIATOR_ROLE) if guild is not None else None
    if glad is not None:
        ids.append(glad.id)
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return
    if config.ALLY_ROLE_ID and guild is not None and db.meta("ally_overwrite") != str(config.ALLY_ROLE_ID):
        ally = guild.get_role(config.ALLY_ROLE_ID) if hasattr(guild, "get_role") else None
        channel = colosseum_channel(client)
        if ally is not None and channel is not None:
            try:
                await channel.set_permissions(ally, view_channel=True, send_messages=True, read_message_history=True,
                                              send_messages_in_threads=True, attach_files=True, embed_links=True,
                                              add_reactions=True, reason="Союзники сражаются на арене")
                db.set_meta("ally_overwrite", str(config.ALLY_ROLE_ID))
            except discord.HTTPException as e:
                log.warning("Колизей для союзников: %s (нужно право «Управлять каналами»)", e)
    from cogs.util import reping
    new = await reping(thread, "🏟️ " + " ".join(f"<@&{i}>" for i in ids) + " — арена здесь: дуэли, лев, турниры, рейтинг.",
                       db.meta("arena_ping"))
    if new:
        db.set_meta("arena_ping", str(new))
        db.set_meta("arena_ping_v2", "1")
        db.set_meta("arena_pinged", "1")


async def make_gladiators(client: discord.Client, members) -> None:
    """Роль «Гладиатор» (у кого её ещё нет) — за победу над львом."""
    members = [m for m in members if m is not None and isinstance(m, discord.Member) and not m.bot
               and not is_gladiator(m)]
    if not members:
        return
    role = await gladiator_role(client, members[0].guild)
    if role is None:
        return
    for m in members:
        try:
            await m.add_roles(role, reason="Бился на арене Колизея")
        except discord.HTTPException as e:
            log.warning("Роль «Гладиатор» для %s: %s", m, e)


# ---------- таблица матчей ----------

def load_log() -> list[dict]:
    try:
        return json.loads(LOG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def add_log(entry: dict) -> None:
    rows = (load_log() + [entry])[-50:]
    try:
        LOG_FILE.parent.mkdir(exist_ok=True)
        LOG_FILE.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log.warning("Таблица матчей: %s", e)


def by_days(rows: list[dict], line) -> str:
    """Записи по дням: дата мелко, под ней по строке на запись."""
    from cogs.operations import local_tz
    out, day = [], None
    for r in rows:
        when = datetime.fromtimestamp(r["ts"], local_tz())
        if (when.day, when.month) != day:
            day = (when.day, when.month)
            out.append(f"-# {when.day} {MONTHS[when.month - 1]}")
        out.append("- " + line(r, when))
    return "\n".join(out)


def fight_line(r: dict, when=None) -> str:
    a, b = (discord.utils.escape_markdown(short(r[k])) for k in "ab")
    if r.get("winner") == "b":
        a, b = b, a
    res = f"**{a}** побеждает {b}" if r.get("winner") else f"{a} и {b}: ничья"
    return res.replace("побеждает Лев", "побеждает льва") if r.get("kind") == "lion" else res


def match_line(r: dict, when) -> str:
    if r.get("kind") in ("league", "certamen"):
        what = f"Турнир «{r['name']}»" if r["kind"] == "league" else f"Своя игра №{r['sid']}"
        won = f"победа **{discord.utils.escape_markdown(short(r['winner']))}**" if r.get("winner") else "без победителя"
        res = f"{what}: {won}"
    else:
        res = fight_line(r)
    return f"`{when:%H:%M}` {res}"


def matches_embed() -> discord.Embed:
    """10 последних боёв и своих игр по дням."""
    return discord.Embed(title="📜 Последние бои и игры", color=discord.Color.dark_red(),
                         description=by_days(load_log()[:-11:-1], match_line) or "Боёв и игр ещё не было.")


async def say(interaction: discord.Interaction, text: str = None, **kw) -> None:
    kw.setdefault("ephemeral", True)
    kw.setdefault("allowed_mentions", discord.AllowedMentions.none())
    if interaction.response.is_done():
        await interaction.followup.send(text, **kw)
    else:
        await interaction.response.send_message(text, **kw)


# ================= ДУЭЛЬ =================
# механика боя (классы, ярость, криты, лев) — в cogs/gladiators.py

CLASS_TIMEOUT = 30
CROWD_TIME = 45
ROUND_PAUSE = 1
LION_ID = 0


def nick(member) -> str:
    return discord.utils.escape_markdown(short(member.display_name))


def won_line(winner: str, loser: str, rounds: int) -> str:
    from cogs.snow import plural
    return f"**{winner}** побеждает {'льва' if loser == 'Лев' else f'**{loser}**'} за {plural(rounds, 'раунд', 'раунда', 'раундов')}."


# Что нарисовано на картинке итога — одной понятной фразой. Новая картинка lion_win4.jpg = новая строка здесь.
SCENES = {
    "victory": "Проигравший лежит на песке и видит звёзды.",
    "victory2": "Проигравший сдаётся и машет белым флагом.",
    "victory3": "Проигравший бросает щит и убегает с арены.",
    "lion_win": "Лев лежит на песке и видит звёзды, трибуны ликуют.",
    "lion_win2": "Лев сдался и катает победителя по арене.",
    "lion_win3": "Лев убегает с арены с пластырем на лбу.",
    "lion_lose": "Боец бросает меч и каску и убегает с арены.",
    "lion_lose2": "Лев забирает каску бойца и ложится отдыхать.",
    "lion_lose3": "Боец спасается от льва на колонне.",
}


class ClassView(discord.ui.View):
    """Перед боем каждый выбирает класс гладиатора (30 секунд, иначе — случайный)."""

    def __init__(self, duel: "Duel") -> None:
        super().__init__(timeout=CLASS_TIMEOUT + 10)
        self.duel = duel
        for key, c in G.CLASSES.items():
            btn = discord.ui.Button(label=c["name"], emoji=c["emoji"], style=discord.ButtonStyle.secondary)
            btn.callback = self._make(key)
            self.add_item(btn)

    def _make(self, key: str):
        async def cb(interaction: discord.Interaction) -> None:
            d = self.duel
            if interaction.user.id not in d.humans:
                await say(interaction, "Это не твой бой. Смотри с трибун. 🍿")
                return
            if interaction.user.id in d.classes:
                await say(interaction, "Класс уже выбран.")
                return
            d.classes[interaction.user.id] = key
            await say(interaction, f"Ты — {G.CLASSES[key]['emoji']} **{G.CLASSES[key]['name']}**.")
            if all(h in d.classes for h in d.humans):
                d.ready.set()
        return cb


class MoveView(discord.ui.View):
    def __init__(self, duel: "Duel") -> None:
        super().__init__(timeout=MOVE_TIMEOUT + 10)
        self.duel = duel
        for key, (emoji, label) in G.MOVES.items():
            style = discord.ButtonStyle.danger if key == "finisher" else discord.ButtonStyle.primary
            btn = discord.ui.Button(label=label, emoji=emoji, style=style)
            btn.callback = self._make(key)
            self.add_item(btn)

    def _make(self, key: str):
        async def cb(interaction: discord.Interaction) -> None:
            d = self.duel
            uid = interaction.user.id
            if uid not in d.humans:
                await say(interaction, "Это не твой бой. Смотри с трибун. 🍿")
                return
            if uid in d.moves:
                await say(interaction, "🕸️ Ты в сети — этот ход пропускаешь." if d.moves[uid] == "tangled"
                          else "Ход уже сделан — ждём соперника.")
                return
            f = d.f[uid]
            if key == "finisher" and not f.can_finish():
                await say(interaction, f"Добить пока нельзя: ярость {f.rage} из {G.RAGE_MAX}. "
                                       "Она растёт, когда отбиваешь атаку щитом или получаешь рану.")
                return
            d.moves[uid] = key
            await interaction.response.defer()   # подтверждение видно на самой карточке, лишних сообщений нет
            if all(h in d.moves for h in d.humans):
                d.ready.set()
            else:
                await d.show_pending()     # сопернику видно: «✅ ход сделан» (но не какой)
        return cb


class Duel:
    """Бой двух легионеров или легионера со львом (b=None)."""

    def __init__(self, client: discord.Client, a: discord.Member, b: Optional[discord.Member],
                 thread: discord.Thread, tournament_id: Optional[int] = None) -> None:
        self.client = client
        self.a, self.b = a, b
        self.thread = thread
        self.tournament_id = tournament_id
        self.lion = b is None
        self.humans = [a.id] + ([] if self.lion else [b.id])
        self.classes: dict[int, str] = {}
        self.moves: dict[int, str] = {}
        self.ready = asyncio.Event()
        self.f: dict[int, G.Fighter] = {}
        self.best = (0, "")               # самый сильный удар: (урон, чей)
        self.last: Optional[dict] = None  # прошлый раунд: что было, ходы, урон
        self.rounds = 0
        self.fid: Optional[int] = None    # ставки на этот бой (cogs/treasury.py)
        self.round_msg = None
        self.tell = ""
        self.deadline = 0

    @property
    def fa(self) -> G.Fighter:
        return self.f[self.a.id]

    @property
    def fb(self) -> G.Fighter:
        return self.f[LION_ID if self.lion else self.b.id]

    def card(self, rnd: int, final: bool = False) -> discord.Embed:
        """Одна карточка на весь бой: здоровье обоих, прошлый раунд и чей ход. final — бой окончен, ходить уже нечем."""
        parts = []
        lost = {} if self.last is None else {self.fa.id: self.last["dealt"][self.fb.id], self.fb.id: self.last["dealt"][self.fa.id]}
        for f in (self.fa, self.fb):
            mark = "" if final or self.lion else "✅ ход сделан" if f.id in self.moves else "⌛ думает"
            parts.append(G.status(f, mark, lost.get(f.id, 0)))
        text = "\n\n".join(parts)
        if self.last is not None:
            moves = " · ".join(f"{f.name}: {G.move_name(f, self.last['moves'][f.id])}" for f in (self.fa, self.fb))
            text += f"\n### Раунд {self.last['round']}\n{moves}\n{self.last['text']}"
        if not final:
            text += (f"\n### {'Твой ход' if self.lion else 'Выбирайте ход'}\n" + (f"{self.tell}\n" if self.tell else "")
                     + f"-# {G.LION_RULES if self.lion else G.RULES}\n-# Не успеешь, бот походит за тебя <t:{self.deadline}:R>")
        return discord.Embed(title=f"⚔️ Раунд {rnd} из {MAX_ROUNDS}", description=text, color=discord.Color.dark_red())

    async def show(self, embed: discord.Embed, view: Optional[discord.ui.View]) -> None:
        """Карточка боя правится на месте; удалили её — ставим новую."""
        if self.round_msg is not None:
            try:
                await self.round_msg.edit(embed=embed, view=view)
                return
            except discord.NotFound:
                pass
        self.round_msg = await self.thread.send(embed=embed, **({"view": view} if view else {}))

    async def show_pending(self) -> None:
        if self.round_msg is not None:
            try:
                await self.round_msg.edit(embed=self.card(self.rounds))
            except discord.HTTPException:
                pass

    async def _wait(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self.ready.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass

    async def pick_classes(self) -> None:
        self.ready = asyncio.Event()
        view = ClassView(self)
        msg = await self.thread.send(embed=discord.Embed(
            title="🏛️ Выбери класс гладиатора", color=discord.Color.dark_red(),
            description="\n\n".join(G.class_line(k) for k in G.CLASSES)
            + f"\n\n-# Не выберешь за {CLASS_TIMEOUT} секунд, класс достанется случайный."), view=view)
        await self._wait(CLASS_TIMEOUT)
        view.stop()
        for uid in self.humans:
            self.classes.setdefault(uid, random.choice(list(G.CLASSES)))
        self.f[self.a.id] = G.make(self.a.id, nick(self.a), self.classes[self.a.id])
        if self.lion:
            self.f[LION_ID] = G.make(LION_ID, "Лев", "lion")
        else:
            self.f[self.b.id] = G.make(self.b.id, nick(self.b), self.classes[self.b.id])
        about = [f"**{f.name}**\n" + ("140 здоровья. Раненый бьёт сильнее, иногда выдаёт свой следующий ход." if f.lion
                                      else G.class_line(f.cls).split(" ", 1)[1]) for f in (self.fa, self.fb)]
        await msg.edit(embed=discord.Embed(title="⚔️ Бой начинается", description="\n\n".join(about),
                                           color=discord.Color.dark_red()), view=None)

    async def run(self) -> tuple[Optional[int], bool]:
        """Проводит бой. Возвращает (победитель или None, нужен ли суд толпы)."""
        await self.pick_classes()
        last = None
        for rnd in range(1, MAX_ROUNDS + 1):
            self.rounds = rnd
            if rnd == 2:
                await T.close_bets(self.client, self.fid)
            self.moves = {uid: "tangled" for uid in self.humans if self.f[uid].tangled}
            self.ready = asyncio.Event()
            planned = None
            self.tell = ""
            if self.lion:
                planned = G.lion_move(last)
                self.tell = G.lion_tell(planned) or ""
            self.deadline = int(time.time()) + int(MOVE_TIMEOUT)
            view = MoveView(self)
            await self.show(self.card(rnd), view)
            if not all(h in self.moves for h in self.humans):
                await self._wait(MOVE_TIMEOUT)
            view.stop()
            for uid in self.humans:
                self.moves.setdefault(uid, random.choice(G.BASIC))
            ma = self.moves[self.a.id]
            mb = planned if self.lion else self.moves[self.b.id]
            last = ma
            hp_a, hp_b = self.fa.hp, self.fb.hp
            text = G.resolve(self.fa, self.fb, ma, mb)
            dealt = {self.fa.id: hp_b - self.fb.hp, self.fb.id: hp_a - self.fa.hp}
            for f in (self.fa, self.fb):
                if dealt[f.id] > self.best[0]:
                    self.best = (dealt[f.id], f.name)
            self.last = {"round": rnd, "text": text, "dealt": dealt, "moves": {self.fa.id: ma, self.fb.id: mb}}
            if self.fa.hp <= 0 or self.fb.hp <= 0:
                break
            await asyncio.sleep(ROUND_PAUSE)
        await self.show(self.card(self.rounds, final=True), None)
        winner, crowd = G.winner_of(self.fa, self.fb)
        if self.lion and crowd:  # со львом толпа не судит: у кого больше HP
            winner = None if self.fa.hp == self.fb.hp else (self.a.id if self.fa.hp > self.fb.hp else LION_ID)
            crowd = False
        return winner, crowd

    def feats(self) -> list[str]:
        """Чем запомнился бой: самый сильный удар и что удалось каждому."""
        lines = [f"Самый сильный удар: {self.best[0]} ({self.best[1]})"] if self.best[0] else []
        for f in (self.fa, self.fb):
            bits = [f"{name} {f.stats[key]}" for key, name in (("finishers", "добиваний"), ("nets", "сетей"), ("crits", "критов"),
                                                                ("dodges", "уворотов")) if f.stats[key]]
            if bits:
                lines.append(f"{f.name}: {', '.join(bits)}")
        return lines

    def summary(self, winner: Optional[int]) -> str:
        """Одной строкой: кто кого победил и за сколько раундов."""
        if winner is None:
            return f"**{self.fa.name}** и **{self.fb.name}**: ничья после {self.rounds}-го раунда."
        w, l = (self.fa, self.fb) if winner == self.fa.id else (self.fb, self.fa)
        return won_line(w.name, l.name, self.rounds)

    def how(self, winner: Optional[int]) -> str:
        """Почему бой кончился именно так."""
        if winner is None:
            return ("Оба остались без сил одновременно." if self.fa.hp <= 0 and self.fb.hp <= 0
                    else "Здоровья у обоих осталось почти поровну.")
        w, l = (self.fa, self.fb) if winner == self.fa.id else (self.fb, self.fa)
        if w.hp <= 0:
            return "Оба остались без сил, всё решил последний удар."
        if l.hp <= 0:
            return f"Здоровье {'льва' if l.lion else 'бойца' if w.lion else 'соперника'} упало до нуля."
        return f"Все {self.rounds} раундов позади, больше здоровья осталось у {'льва' if w.lion else 'победителя'}."

    def end_card(self, winner: Optional[int], art: str = "", verdict: str = "") -> discord.Embed:
        """Итог боя: кто победил, как, с чем остались оба."""
        if winner is None:
            title = "⚔️ Ничья"
        elif self.lion:
            title = "🏆 Победа над львом" if winner == self.a.id else "🦁 Лев победил"
        else:
            title = "🏆 Победа в дуэли"
        text = [self.summary(winner), *([f"Решение толпы: {verdict}"] if verdict else [self.how(winner)])]
        if art in SCENES:
            text.append(SCENES[art])
        for f in (self.fa, self.fb):
            text += ["", f"**{f.name}**", G.bar(f.hp, f.max_hp)]
        if self.feats():
            text += ["### Как прошёл бой", *self.feats()]
        if winner is not None and not self.lion:
            wins = db.record(winner)[0]
            if title_for(wins) and title_for(wins - 1) != title_for(wins):
                text += ["### Новый титул", f"**{self.f[winner].name}**: {title_for(wins)}"]
        return discord.Embed(title=title, description="\n".join(text),
                             color=discord.Color.gold() if winner not in (None, LION_ID) else discord.Color.dark_red())


class CrowdView(discord.ui.View):
    """Суд толпы: бойцы почти вровень — зрители решают, кому победа."""

    def __init__(self, duel: Duel) -> None:
        super().__init__(timeout=CROWD_TIME + 15)
        self.duel = duel
        self.votes: dict[int, int] = {}       # голосующий → id бойца (0 — пощадить обоих)
        for target, label, emoji, style in (
                (duel.a.id, duel.a.display_name, "👑", discord.ButtonStyle.success),
                (duel.b.id, duel.b.display_name, "👑", discord.ButtonStyle.success),
                (0, "Пощадить обоих", "👍", discord.ButtonStyle.secondary)):
            btn = discord.ui.Button(label=label[:80], emoji=emoji, style=style)
            btn.callback = self._make(target)
            self.add_item(btn)

    def _make(self, target: int):
        async def cb(interaction: discord.Interaction) -> None:
            if interaction.user.id in self.duel.humans:
                await say(interaction, "Бойцы не голосуют — ждите приговора.")
                return
            self.votes[interaction.user.id] = target
            await say(interaction, "⚖️ Голос учтён (можно передумать до конца суда).")
        return cb

    def verdict(self) -> tuple[Optional[int], str]:
        n = {t: 0 for t in (self.duel.a.id, self.duel.b.id, 0)}
        for t in self.votes.values():
            n[t] += 1
        tally = f"👑 {self.duel.a.display_name} {n[self.duel.a.id]} · 👑 {self.duel.b.display_name} " \
                f"{n[self.duel.b.id]} · 👍 {n[0]}"
        top = max(n.values())
        leaders = [t for t, v in n.items() if v == top]
        if not self.votes:
            return None, "Трибуны молчат — ничья."
        if len(leaders) > 1 or leaders[0] == 0:
            return None, f"Толпа милует обоих — ничья. ({tally})"
        name = self.duel.a.display_name if leaders[0] == self.duel.a.id else self.duel.b.display_name
        return leaders[0], f"Толпа отдаёт победу **{name}**! ({tally})"


async def crowd_judgment(client: discord.Client, duel: Duel) -> tuple[Optional[int], str]:
    where = await arena_out(client)
    if where is None:
        return None, ""
    view = CrowdView(duel)
    embed = discord.Embed(title="⚖️ Суд толпы", color=discord.Color.dark_gold(),
                          description=f"**{duel.fa.name}**\n{G.bar(duel.fa.hp, duel.fa.max_hp)}\n\n"
                                      f"**{duel.fb.name}**\n{G.bar(duel.fb.hp, duel.fb.max_hp)}\n\n"
                                      f"Силы почти равны. Кому отдать победу? Решение <t:{int(time.time()) + CROWD_TIME}:R>.")
    try:
        msg = await where.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        return None, ""
    try:
        await duel.thread.send(f"⚖️ Силы почти равны. Победителя выбирает толпа в Арене: {msg.jump_url}")
    except discord.HTTPException:
        pass
    await asyncio.sleep(CROWD_TIME)
    view.stop()
    winner, line = view.verdict()
    embed.description = embed.description.rsplit("\n\n", 1)[0] + f"\n\n{line}"
    try:
        await msg.edit(embed=embed, view=None)
        from cogs.janitor import later
        later(msg, 60)   # суд окончен — карточка уходит через минуту
    except discord.HTTPException:
        pass
    return winner, line


# ---------- лев ----------

def lion_record(uid: int) -> tuple[int, int]:
    raw = (db.meta(f"lion:{uid}") or "0,0").split(",")
    return int(raw[0]), int(raw[1])


def add_lion_fight(uid: int, won: bool) -> None:
    wins, fights = lion_record(uid)
    db.set_meta(f"lion:{uid}", f"{wins + int(won)},{fights + 1}")


async def fight_lion(interaction: discord.Interaction) -> None:
    a = interaction.user
    if not is_fighter(a):
        await say(interaction, "⛔ На арену выходят легионеры, союзники и гладиаторы.")
        return
    if a.id in busy:
        await say(interaction, "Ты уже на арене!")
        return
    channel = colosseum_channel(interaction.client) or interaction.channel
    try:
        thread = await make_thread(channel, a, None, f"🦁 {a.display_name} против льва")
    except discord.HTTPException:
        await say(interaction, "⚠️ Не удалось открыть арену: дайте боту права «Создавать приватные ветки» "
                               "и «Управлять ветками» в Колизее.")
        return
    busy.add(a.id)
    await say(interaction, f"🦁 Ворота открываются… {thread.jump_url}")
    asyncio.create_task(run_duel(interaction.client, a, None, thread))


class RematchButton(discord.ui.DynamicItem[discord.ui.Button],
                    template=r"col:rematch:(?P<a>[0-9]+):(?P<b>[0-9]+)"):
    """Под итогом боя в Арене: «🔁 Реванш» (жмут только бойцы) или «🦁 Ещё раз» со львом."""

    def __init__(self, a: int, b: int) -> None:
        lion = b == LION_ID
        super().__init__(discord.ui.Button(label="Ещё раз со львом" if lion else "Реванш", emoji="🦁" if lion else "🔁",
                                           style=discord.ButtonStyle.danger, custom_id=f"col:rematch:{a}:{b}"))
        self.a, self.b = a, b

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(int(match["a"]), int(match["b"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        uid = interaction.user.id
        if uid not in (self.a, self.b):
            await say(interaction, "Реванш могут требовать только бойцы этого боя.")
            return
        if self.b == LION_ID:
            await fight_lion(interaction)
            return
        other_id = self.b if uid == self.a else self.a
        guild = interaction.guild
        other = guild.get_member(other_id) if guild is not None else None
        if other is None:
            await say(interaction, "Соперника больше нет на сервере.")
            return
        await challenge(interaction, other, edit=False, rematch=True)


def rematch_view(a: int, b: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(RematchButton(a, b))
    return view


def track(tid: Optional[int], msg: Optional[discord.Message]) -> None:
    """Запоминает служебное сообщение турнира — после финала оно будет удалено."""
    if tid is None or msg is None:
        return
    key = f"tmsgs:{tid}"
    old = db.meta(key) or ""
    db.set_meta(key, (old + "," if old else "") + f"{msg.channel.id}:{msg.id}")


async def cleanup_tournament(client: discord.Client, tid: int, keep: int, delay: int = 60) -> None:
    """Через минуту после финала убирает флуд турнира: объявления раундов, итоги боёв, служебные сообщения."""
    await asyncio.sleep(delay)
    t = db.q("SELECT * FROM tournaments WHERE id = ?", (tid,))[0]
    for item in filter(None, (db.meta(f"tmsgs:{tid}") or "").split(",")):
        cid, mid = map(int, item.split(":"))
        channel = client.get_channel(cid)
        if channel and mid != keep:
            try:
                await channel.get_partial_message(mid).delete()
            except discord.HTTPException:
                pass
            await asyncio.sleep(0.5)
    db.set_meta(f"tmsgs:{tid}", "")
    channel = client.get_channel(t["channel_id"])
    if channel is None or not t["message_id"]:
        return
    try:  # системные «бот начал ветку» за время турнира
        async for m in arena_parent(channel).history(after=discord.Object(id=t["message_id"]), limit=300):
            if m.type == discord.MessageType.thread_created and m.author.id == client.user.id:
                await m.delete()
                await asyncio.sleep(0.5)
    except discord.HTTPException:
        pass
    try:  # убрать пинг с карточки
        await channel.get_partial_message(t["message_id"]).edit(content=None)
    except discord.HTTPException:
        pass


async def make_thread(channel: discord.TextChannel, a: discord.Member, b: Optional[discord.Member],
                      name: str) -> discord.Thread:
    thread = await arena_parent(channel).create_thread(name=name[:90], type=discord.ChannelType.private_thread,
                                                       invitable=False, auto_archive_duration=60)
    await thread.add_user(a)
    if b is not None:
        await thread.add_user(b)
    return thread


async def close_thread(thread: discord.Thread, delay: int = 20) -> None:
    await asyncio.sleep(delay)
    try:
        await thread.delete()
    except discord.HTTPException:
        try:
            await thread.edit(archived=True, locked=True)
        except discord.HTTPException:
            pass


async def run_duel(client: discord.Client, a: discord.Member, b: Optional[discord.Member], thread: discord.Thread,
                   tournament_id: Optional[int] = None) -> Optional[int]:
    """Бой (b=None — со львом). Возвращает id победителя или None при ничьей."""
    ids = {a.id} | ({b.id} if b is not None else set())
    busy.update(ids)
    try:
        duel = Duel(client, a, b, thread, tournament_id)
        if b is not None:
            try:
                duel.fid = await T.open_bets(client, a, b)
            except Exception as e:
                log.warning("Ставки на бой: %s", e)
        lion = b is None
        intro = (f"## {nick(a)} против {'льва' if lion else nick(b)}\n"
                 f"Победит тот, у кого после {MAX_ROUNDS} раундов больше здоровья. Упало до нуля: бой окончен сразу.\n"
                 + ("🛡️ **Щит** отбивает прыжок\n⚔️ **Удар** быстрее лапы\n🏹 **Пилум** достаёт льва в засаде\n" if lion else
                    "⚔️ **Удар** быстрее пилума\n🏹 **Пилум** пробивает щит\n🛡️ **Щит** отбивает удар\n")
                 + "💥 **Добить**: двойной урон, когда ярость полная. Она растёт от ран и удачной защиты щитом.")
        await thread.send(intro, **pic(turn("lion" if lion else "duel"), thread))
        winner, crowd = await duel.run()
        verdict = ""
        if crowd:
            winner, verdict = await crowd_judgment(client, duel)
        try:
            await T.settle(client, duel.fid, winner)
        except Exception as e:
            log.warning("Расчёт ставок: %s", e)
        if b is None:
            add_lion_fight(a.id, winner == a.id)
        else:
            db.x("INSERT INTO duels (a_id, b_id, winner_id, result, rounds, a_hp, b_hp, tournament_id, ts) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (a.id, b.id, winner, "win" if winner else "draw", duel.rounds, max(duel.fa.hp, 0),
                  max(duel.fb.hp, 0), tournament_id, int(time.time())))
        text = duel.summary(winner) + (f"\n⚖️ {verdict}" if verdict else "")
        note = []
        if verdict:
            note.append("⚖️ суд толпы")
        if duel.fa.stats["finishers"] or duel.fb.stats["finishers"]:
            note.append("💥 добивание")
        if duel.fa.stats["nets"] or duel.fb.stats["nets"]:
            note.append("🕸️ сеть")
        if duel.best[0] >= 35:
            note.append(f"удар на {duel.best[0]}")
        scene = (None if winner is None else "victory" if b is not None else "lion_win" if winner == a.id else "lion_lose")
        scene = turn(scene) if scene else ""   # ничья — без картинки
        # итог боя — на панели Арены, картинка та же, что в ветке боя (Павел, 2026-12-31)
        add_log({"ts": int(time.time()), "kind": "lion" if b is None else ("tour" if tournament_id else "duel"),
                 "a": a.display_name, "b": b.display_name if b is not None else "Лев",
                 "a_cls": G.CLASSES[duel.fa.cls]["emoji"], "b_cls": "🦁" if b is None else G.CLASSES[duel.fb.cls]["emoji"],
                 "winner": "a" if winner == a.id else ("b" if winner is not None else None),
                 "rounds": duel.rounds, "score": f"{max(duel.fa.hp, 0)}:{max(duel.fb.hp, 0)} HP",
                 "note": ", ".join(note), "art": scene})
        if b is None and winner == a.id:   # роль «Гладиатор» — только за победу над львом
            await make_gladiators(client, [a])
        if b is not None:                  # победа идёт в таблицу долгого турнира, если он идёт
            try:
                from cogs import league
                await league.record(client, a.id, b.id, winner)
            except Exception as e:
                log.warning("Долгий турнир: %s", e)
        # итог — только в ветке боя (с кнопкой реванша) и строкой в таблице «Последние бои и игры»; карточек в Арене нет
        view = rematch_view(a.id, b.id if b is not None else LION_ID) if tournament_id is None else None
        end = duel.end_card(winner, scene, verdict)
        end.set_footer(text=f"Ветка закроется через {'минуту' if view else '20 секунд'}")
        await thread.send(embed=end, **({"view": view} if view else {}), **(framed(scene, thread, end) if scene else {}))
        if tournament_id is not None:  # итог — в ветку турнира (уберётся после финала)
            t = db.q("SELECT channel_id FROM tournaments WHERE id = ?", (tournament_id,))
            tch = client.get_channel(t[0]["channel_id"]) if t else None
            if tch is not None:
                try:
                    track(tournament_id, await tch.send(text, allowed_mentions=discord.AllowedMentions.none()))
                except discord.HTTPException:
                    pass
        asyncio.create_task(close_thread(thread, 60 if view else 20))
        await arena_thread(client)   # новый бой — картинка, итог и «Последние бои» на панели
        return winner
    finally:
        busy.difference_update(ids)


class InviteView(discord.ui.View):
    def __init__(self, client: discord.Client, a: discord.Member, b: discord.Member, thread: discord.Thread) -> None:
        super().__init__(timeout=INVITE_TIMEOUT)
        self.client = client
        self.a, self.b, self.thread = a, b, thread
        self.answered = False

    async def on_timeout(self) -> None:
        if self.answered:
            return
        busy.difference_update({self.a.id, self.b.id})
        db.x("INSERT INTO duels (a_id, b_id, result, ts) VALUES (?, ?, 'noshow', ?)",
             (self.a.id, self.b.id, int(time.time())))
        channel = await arena_out(self.client) or self.thread.parent
        if channel:
            try:
                from cogs.janitor import later
                later(await channel.send(f"🕯️ **{self.b.display_name}** не явился на вызов "
                                         f"**{self.a.display_name}**. Арена ждала напрасно."), 3600)
            except discord.HTTPException:
                pass
        await close_thread(self.thread, 0)

    @discord.ui.button(label="Принять", emoji="⚔️", style=discord.ButtonStyle.danger)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.b.id:
            await say(interaction, "Вызов адресован не тебе.")
            return
        self.answered = True
        self.stop()
        await interaction.response.edit_message(content=f"⚔️ **{self.b.display_name}** принимает вызов!", view=None)
        asyncio.create_task(run_duel(interaction.client, self.a, self.b, self.thread))

    @discord.ui.button(label="Струсить", emoji="🏃", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.b.id:
            await say(interaction, "Вызов адресован не тебе.")
            return
        self.answered = True
        self.stop()
        busy.difference_update({self.a.id, self.b.id})
        db.x("INSERT INTO duels (a_id, b_id, result, ts) VALUES (?, ?, 'declined', ?)",
             (self.a.id, self.b.id, int(time.time())))
        await interaction.response.edit_message(content="🏃 Вызов отклонён.", view=None)
        channel = await arena_out(interaction.client) or self.thread.parent
        if channel:
            from cogs.janitor import later
            later(await channel.send(f"🏃 **{self.b.display_name}** струсил перед **{self.a.display_name}**. "
                                     "Толпа свистит! 🍅"), 3600)
        asyncio.create_task(close_thread(self.thread, 5))


async def challenge(interaction: discord.Interaction, b: discord.abc.User, edit: bool, rematch: bool = False) -> None:
    """Бросить вызов: открыть закрытую ветку и отправить приглашение."""
    async def reply(text: str) -> None:
        if edit:
            await interaction.response.edit_message(content=text, view=None)
        else:
            await say(interaction, text)

    a = interaction.user
    if b.bot or b.id == a.id:
        await reply("Выбери живого соперника. 🙂")
        return
    if not isinstance(b, discord.Member) or not is_fighter(b):
        await reply("Вызывать можно легионеров, союзников и гладиаторов.")
        return
    if a.id in busy or b.id in busy:
        await reply("Кто-то из вас уже на арене. Подожди конца боя.")
        return
    channel = colosseum_channel(interaction.client) or interaction.channel
    try:
        thread = await make_thread(channel, a, b, f"⚔️ {a.display_name} vs {b.display_name}")
    except discord.HTTPException:
        await reply("⚠️ Не удалось открыть арену: дайте боту права «Создавать приватные ветки» "
                    "и «Управлять ветками» в Колизее.")
        return
    busy.update({a.id, b.id})
    await reply(f"⚔️ Вызов брошен! Арена: {thread.jump_url}")
    call = "требует реванша у тебя" if rematch else "вызывает тебя на бой"
    await thread.send(f"{b.mention}, {a.mention} {call}! У тебя 5 минут.",
                      view=InviteView(interaction.client, a, b, thread),
                      allowed_mentions=discord.AllowedMentions(users=True))


class ChallengeView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=300)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Кого вызываешь: легионер, союзник или гладиатор?")
    async def pick(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        await challenge(interaction, select.values[0], edit=True)


# ================= АРЕНА =================

def link(m) -> str:
    """Ник-ссылка на профиль. Квадратные скобки в нике ломают ссылку только непарные — их заменяем похожими."""
    nick = " ".join(m.display_name.split()).replace("://", ":/ /") or m.name
    if nick.count("[") != nick.count("]") or "[[" in nick or nick.find("]") < nick.find("["):
        nick = nick.replace("[", "［").replace("]", "］")
    return f"[{discord.utils.escape_markdown(nick)}](https://discord.com/users/{m.id})"


names: dict[int, str] = {}   # кто как подписан в рейтингах


def who(uid) -> str:
    return names.get(int(uid)) or f"<@{uid}>"


async def learn_names(client: discord.Client, ids=None) -> None:
    """Имена для рейтингов. Тег <@id> у ушедших с сервера (и у не загруженных телефоном) виден цифрами, поэтому
    пишем ник ссылкой, а ушедшим — последний известный ник; не знаем — спрашиваем у Discord один раз."""
    if ids is None:
        ids = [r["u"] for r in db.q(TOP_SQL)] + ([int(db.meta("champion"))] if db.meta("champion") else [])
        try:
            from cogs import certamen
            if certamen.db is not None:
                ids += [r["user_id"] for r in certamen.standings()[:10]]
        except Exception as e:
            log.warning("Имена знатоков: %s", e)
    guild = client.get_guild(config.GUILD_ID) if hasattr(client, "get_guild") else None
    if guild is None:
        return
    for uid in dict.fromkeys(ids):
        m = guild.get_member(uid)
        key = f"name:{uid}"
        if isinstance(getattr(m, "display_name", None), str):
            names[uid] = link(types.SimpleNamespace(display_name=short(m.display_name), name=m.name, id=m.id))
            if db.meta(key) != m.display_name:
                db.set_meta(key, m.display_name)
            continue
        if db.meta(key) is None and hasattr(client, "fetch_user"):
            try:
                db.set_meta(key, (await client.fetch_user(uid)).display_name)
            except discord.NotFound:
                db.set_meta(key, "Ушедший боец")
            except discord.HTTPException as e:
                log.warning("Имя %s: %s", uid, e)
        if db.meta(key):
            names[uid] = discord.utils.escape_markdown(short(db.meta(key)))


TOP_SQL = ("SELECT winner_id AS u, COUNT(*) AS w FROM duels WHERE result = 'win' "
           "GROUP BY winner_id ORDER BY w DESC LIMIT 10")


def top_three() -> str:
    """Три лучших бойца для панели Арены (Павел, 2026-12-31). Полный рейтинг — в меню."""
    rows = [(r["u"], *db.record(r["u"])[:2]) for r in db.q(TOP_SQL)[:3]]
    width = max((len(f"{w}:{l}") for _, w, l in rows), default=0)
    return "\n".join(f"{mark} `{f'{w}:{l}'.rjust(width)}` {who(uid)}" for mark, (uid, w, l) in zip("🥇🥈🥉", rows))


def top_embed(viewer: Optional[discord.abc.User] = None) -> discord.Embed:
    """Рейтинг бойцов: топ-10 по победам. Счёт ровным столбиком, имена без тега клана (Павел, 2026-12-30: «аккуратнее»)."""
    from cogs.snow import plural
    rows = [(r["u"], *db.record(r["u"])[:2]) for r in db.q(TOP_SQL)]
    width = max((len(f"{w}:{l}") for _, w, l in rows), default=0)
    lines, titles = ["-# победы : поражения"] if rows else ["Арена пока пуста, брось первый вызов!"], []
    for i, (uid, wins, losses) in enumerate(rows):
        mark = "🥇🥈🥉"[i] if i < 3 else f"**{i + 1}.**"
        title = title_for(wins) or ""
        if title and title not in titles:
            titles.append(title)
        # от титула в строке только значок, расшифровка внизу: с названием строка на телефоне не помещалась
        lines.append(f"{mark} `{f'{wins}:{losses}'.rjust(width)}` {who(uid)} {title.split(' ')[0]}".rstrip())
    champ = db.meta("champion")
    if champ:
        lines += ["### Чемпион Арены", who(champ)]
    if viewer is not None:
        w, l, dr = db.record(viewer.id)
        lines.append("### Твой счёт")
        if w or l or dr:
            lines.append(f"{plural(w, 'победа', 'победы', 'побед')}, {plural(l, 'поражение', 'поражения', 'поражений')}, "
                         f"{plural(dr, 'ничья', 'ничьи', 'ничьих')}")
            if title_for(w):
                lines.append(f"Титул: {title_for(w)}")
        else:
            lines.append("Боёв ещё не было.")
    e = discord.Embed(title="🏆 Рейтинг бойцов", color=discord.Color.gold(), description="\n".join(lines))
    if titles:
        e.set_footer(text=f"Титулы: {', '.join(titles)}")
    return e


RATINGS_TTL = 120   # секунд висит скрытое окно («Рейтинги», «Своя игра») после последнего нажатия


def rating_page(page: str, viewer: discord.abc.User) -> discord.Embed:
    if page == "scholars":
        from cogs import certamen
        return certamen.rating_embed(viewer)
    return matches_embed() if page == "matches" else top_embed(viewer)


class RatingsView(discord.ui.View):
    """Скрытое окно «Рейтинги»: бойцы, знатоки, последние бои. Открытая страница — неактивная кнопка."""

    def __init__(self, page: str = "fighters") -> None:
        super().__init__(timeout=600)
        for key, label, emoji in (("fighters", "Бойцы", "⚔️"), ("scholars", "Знатоки", "🧠"), ("matches", "Последние бои", "📜")):
            btn = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.secondary, disabled=key == page)
            btn.callback = self._make(key)
            self.add_item(btn)

    def _make(self, page: str):
        async def cb(interaction: discord.Interaction) -> None:
            from cogs.janitor import forget_later
            await interaction.response.edit_message(embed=rating_page(page, interaction.user), view=RatingsView(page))
            forget_later(interaction, ttl=RATINGS_TTL, message_id=interaction.message.id)
        return cb


async def show_ratings(interaction: discord.Interaction) -> None:
    from cogs.janitor import track as keep
    await interaction.response.defer(ephemeral=True, thinking=True)   # имена ушедших спрашиваем у Discord
    await learn_names(interaction.client)
    msg = await interaction.followup.send(embed=rating_page("fighters", interaction.user), view=RatingsView(),
                                          ephemeral=True, wait=True, allowed_mentions=discord.AllowedMentions.none())
    if msg is not None:
        keep(interaction, msg.id, ttl=RATINGS_TTL)


def arena_embed(viewer: discord.abc.User) -> discord.Embed:
    rows = db.q("SELECT winner_id AS u, COUNT(*) AS w FROM duels WHERE result = 'win' "
                "GROUP BY winner_id ORDER BY w DESC LIMIT 10")
    lines = []
    medals = ["🥇", "🥈", "🥉"]
    for i, r in enumerate(rows):
        wins, losses, _ = db.record(r["u"])
        mark = medals[i] if i < 3 else f"{i + 1}."
        lines.append(f"{mark} <@{r['u']}> — **{wins}** побед / {losses} пораж. · {title_for(wins) or ''}")
    e = discord.Embed(title="🏆 АРЕНА — лучшие бойцы", description="\n".join(lines) or "Арена пока пуста.",
                      color=discord.Color.gold())
    w, l, d = db.record(viewer.id)
    lw, lf = lion_record(viewer.id)
    e.add_field(name="Ты", value=f"{w} побед · {l} пораж. · {d} ничьих · {title_for(w) or 'ещё без титула'}"
                                 + (f"\n🦁 Львов повержено: {lw} из {lf}" if lf else "")
                                 + (f"\n👛 {T.money(T.balance(viewer.id))}" if T.db is not None else ""), inline=False)
    champ = db.meta("champion")
    if champ:
        e.add_field(name="👑 Чемпион Арены", value=f"<@{champ}>", inline=False)
    return e


# ================= ТУРНИР =================

def t_embed(t: dict) -> discord.Embed:
    players = db.q("SELECT user_id, alive FROM t_players WHERE tournament_id = ?", (t["id"],))
    state = {"signup": "📝 Запись открыта", "running": f"⚔️ Идёт раунд {t['round']}",
             "done": "🏁 Завершён", "cancelled": "🚫 Отменён"}[t["status"]]
    lines = [f"{state} · старт <t:{t['starts_at']}:f> (<t:{t['starts_at']}:R>)",
             f"Бойцов: **{len(players)}**"]
    if players:
        names = " ".join(("" if p["alive"] or t["status"] == "signup" else "~~") + f"<@{p['user_id']}>"
                         + ("" if p["alive"] or t["status"] == "signup" else "~~") for p in players)
        lines.append(names[:1500])
    prize = T.tprize_line(t["id"])
    if prize:
        lines.append(prize)
    if t["winner_id"]:
        lines.append(f"\n👑 Победитель: <@{t['winner_id']}> — **{CHAMPION_ROLE}**!")
    return discord.Embed(title=f"🦁 ТУРНИР: {t['name']}", description="\n".join(lines),
                         color=discord.Color.dark_red())


class TButton(discord.ui.DynamicItem[discord.ui.Button], template=r"tour:(?P<tid>[0-9]+):(?P<act>[a-z]+)"):
    def __init__(self, tid: int, act: str, label: Optional[str] = None, emoji: Optional[str] = None,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary) -> None:
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"tour:{tid}:{act}"))
        self.tid = tid
        self.act = act

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(int(match["tid"]), match["act"])

    async def callback(self, interaction: discord.Interaction) -> None:
        t = db.q("SELECT * FROM tournaments WHERE id = ?", (self.tid,))
        if not t or t[0]["status"] != "signup":
            await say(interaction, "Запись на турнир закрыта.")
            return
        t = t[0]
        if self.act == "join":
            if not is_fighter(interaction.user):
                await say(interaction, "⛔ На арену выходят легионеры, союзники и гладиаторы.")
                return
            ok, note = await T.join_fee(t["id"], interaction.user.id)
            if not ok:
                await say(interaction, f"💰 Не хватает денариев на взнос. {note}")
                return
            db.x("INSERT OR IGNORE INTO t_players (tournament_id, user_id) VALUES (?, ?)", (t["id"], interaction.user.id))
        elif self.act == "leave":
            db.x("DELETE FROM t_players WHERE tournament_id = ? AND user_id = ?", (t["id"], interaction.user.id))
            await T.leave_fee(t["id"], interaction.user.id)
        elif self.act == "cancel":
            if interaction.user.id != t["author_id"] and not can_create(interaction.user):
                await say(interaction, "⛔ Отменить может организатор.")
                return
            db.x("UPDATE tournaments SET status = 'cancelled' WHERE id = ?", (t["id"],))
            await T.cancel_fees(t["id"])
            if isinstance(interaction.channel, discord.Thread):
                from cogs.janitor import later_channel
                later_channel(interaction.channel.id, 3600)
        elif self.act == "start":
            if interaction.user.id != t["author_id"] and not can_create(interaction.user):
                await say(interaction, "⛔ Начать турнир может организатор.")
                return
            players = [p["user_id"] for p in
                       db.q("SELECT user_id FROM t_players WHERE tournament_id = ?", (t["id"],))]
            if len(players) < 2:
                await say(interaction, "Нужно хотя бы 2 записавшихся бойца.")
                return
            now = int(time.time())
            db.x("UPDATE tournaments SET starts_at = ?, status = 'running' WHERE id = ?", (now, t["id"]))
            t = db.q("SELECT * FROM tournaments WHERE id = ?", (self.tid,))[0]
            await interaction.response.edit_message(embed=t_embed(t), view=None)
            track(t["id"], await interaction.channel.send(
                f"⚔️ {interaction.user.mention} открыл турнир «{t['name']}» досрочно!",
                allowed_mentions=discord.AllowedMentions.none()))
            try:
                await start_round(interaction.client, t["id"], players)
            except Exception:
                log.exception("Старт турнира %s", t["id"])
            return
        t = db.q("SELECT * FROM tournaments WHERE id = ?", (self.tid,))[0]
        await interaction.response.edit_message(embed=t_embed(t), view=t_view(t))


def t_view(t: dict) -> Optional[discord.ui.View]:
    if t["status"] != "signup":
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(TButton(t["id"], "join", "Записаться", "📝", discord.ButtonStyle.success))
    view.add_item(TButton(t["id"], "leave", None, "↩️"))
    view.add_item(TButton(t["id"], "start", None, "▶️"))
    view.add_item(TButton(t["id"], "cancel", None, "🚫"))
    return view


WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


class TournamentNameModal(discord.ui.Modal, title="Название турнира"):
    def __init__(self, setup: "TournamentSetupView") -> None:
        super().__init__()
        self.setup = setup
        self.name = discord.ui.TextInput(label="Название", max_length=60, default=setup.name)
        self.add_item(self.name)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.setup.name = self.name.value.strip() or self.setup.name
        await interaction.response.edit_message(content=self.setup.summary(), view=self.setup)


class TournamentSetupView(discord.ui.View):
    """Турнир: день и время выбираются из меню — ничего не нужно печатать."""

    def __init__(self) -> None:
        super().__init__(timeout=900)
        from cogs.operations import local_tz, tz_name
        self.tz = local_tz()
        self.name = "Игры в честь Легиона"
        self.day = 0          # смещение в днях от сегодня
        self.time: Optional[str] = None   # "HH:MM" или "+15" / "+60"
        self.fee = 0
        self.prize = 0
        self.done = False
        if T.db is None:  # казна пока выключена — без взносов и призов
            self.remove_item(self.fee_select)
            self.remove_item(self.prize_select)
        today = datetime.now(self.tz)
        days = []
        for i in range(7):
            d = today + timedelta(days=i)
            label = {0: "Сегодня", 1: "Завтра"}.get(i, f"{WEEKDAYS[d.weekday()]} {d:%d.%m}")
            if i in (0, 1):
                label += f" ({WEEKDAYS[d.weekday()]} {d:%d.%m})"
            days.append(discord.SelectOption(label=label, value=str(i), default=i == 0))
        self.day_select.options = days
        times = [discord.SelectOption(label="Через 15 минут", value="+15", emoji="⚡"),
                 discord.SelectOption(label="Через 1 час", value="+60", emoji="⏱️")]
        for h in range(12, 24):
            times.append(discord.SelectOption(label=f"{h}:00", value=f"{h:02d}:00"))
            if h in (19, 20, 21, 22):
                times.append(discord.SelectOption(label=f"{h}:30", value=f"{h:02d}:30"))
        self.time_select.options = times[:25]
        self.time_select.placeholder = f"Время ({tz_name()})"

    def starts_at(self) -> Optional[int]:
        if not self.time:
            return None
        now = datetime.now(self.tz)
        if self.time.startswith("+"):
            return int(now.timestamp()) + int(self.time[1:]) * 60
        h, m = map(int, self.time.split(":"))
        start = (now + timedelta(days=self.day)).replace(hour=h, minute=m, second=0, microsecond=0)
        return int(start.timestamp())

    def summary(self) -> str:
        ts = self.starts_at()
        when = f"<t:{ts}:F> (<t:{ts}:R>)" if ts else "выберите время"
        warn = "\n⚠️ Это время уже прошло — выберите другое." if ts and ts <= time.time() else ""
        money = f"\n💰 Взнос: {T.money(self.fee)} · фонд казны: {T.money(self.prize)}" if self.fee or self.prize else ""
        return (f"🦁 **{self.name}**\nСтарт: {when}{warn}{money}\n\n"
                "Выберите день, время, при желании — взнос и приз, и нажмите «Объявить».")

    @discord.ui.select(placeholder="День", options=[discord.SelectOption(label="—")], row=0)
    async def day_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.day = int(select.values[0])
        for o in select.options:
            o.default = o.value == select.values[0]
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.select(placeholder="Время", options=[discord.SelectOption(label="—")], row=1)
    async def time_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.time = select.values[0]
        for o in select.options:
            o.default = o.value == select.values[0]
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.select(placeholder="💰 Взнос участника (по умолчанию — без взноса)", row=2, options=[
        discord.SelectOption(label="Без взноса" if v == 0 else f"Взнос {v} денариев", value=str(v)) for v in T.FEES])
    async def fee_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.fee = int(select.values[0])
        for o in select.options:
            o.default = o.value == select.values[0]
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.select(placeholder="👑 Приз из казны (по умолчанию — без приза)", row=3, options=[
        discord.SelectOption(label="Без приза казны" if v == 0 else f"Приз {v} денариев", value=str(v)) for v in T.PRIZES])
    async def prize_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.prize = int(select.values[0])
        for o in select.options:
            o.default = o.value == select.values[0]
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Название", emoji="✏️", style=discord.ButtonStyle.secondary, row=4)
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(TournamentNameModal(self))

    @discord.ui.button(label="Объявить", emoji="🦁", style=discord.ButtonStyle.success, row=4)
    async def publish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.done:
            return
        from cogs.league import can_announce
        if not can_announce(interaction.user):
            await say(interaction, "⛔ Турниры объявляют Сенаторы и Принцепс.")
            return
        starts = self.starts_at()
        if not starts or starts <= time.time():
            await say(interaction, "Сначала выберите день и время в будущем.")
            return
        self.done = True
        self.stop()
        channel = arena_parent(colosseum_channel(interaction.client) or interaction.channel)
        await interaction.response.edit_message(content="⏳ Открываю ветку турнира…", view=None)
        try:  # у каждого турнира — своя ветка, в канале ничего не висит
            where = await channel.create_thread(name=f"🦁 {self.name}"[:90], auto_archive_duration=1440,
                                                type=discord.ChannelType.public_thread, reason="Турнир")
        except discord.HTTPException:
            where = channel
        tid = db.x("INSERT INTO tournaments (name, channel_id, starts_at, author_id) VALUES (?, ?, ?, ?)",
                   (self.name, where.id, starts, interaction.user.id))
        if self.fee or self.prize:
            T.set_tprize(tid, self.fee, self.prize)
        t = db.q("SELECT * FROM tournaments WHERE id = ?", (tid,))[0]
        ping = f"<@&{config.MEMBER_ROLE_ID}>" if config.MEMBER_ROLE_ID else None
        msg = await where.send(content=ping, embed=t_embed(t), view=t_view(t), **pic("tournament", where),
                               allowed_mentions=discord.AllowedMentions(roles=True))
        db.x("UPDATE tournaments SET message_id = ? WHERE id = ?", (msg.id, tid))
        await interaction.edit_original_response(content=f"🦁 Турнир объявлен: {msg.jump_url}")
        return


async def refresh_t(client: discord.Client, tid: int) -> None:
    t = db.q("SELECT * FROM tournaments WHERE id = ?", (tid,))[0]
    channel = client.get_channel(t["channel_id"])
    if channel and t["message_id"]:
        try:
            await channel.get_partial_message(t["message_id"]).edit(embed=t_embed(t), view=t_view(t))
        except discord.HTTPException:
            pass


async def start_round(client: discord.Client, tid: int, players: list[int]) -> None:
    t = db.q("SELECT * FROM tournaments WHERE id = ?", (tid,))[0]
    rnd = t["round"] + 1
    db.x("UPDATE tournaments SET round = ?, status = 'running' WHERE id = ?", (rnd, tid))
    random.shuffle(players)
    channel = client.get_channel(t["channel_id"])
    if isinstance(channel, discord.Thread) and channel.archived:
        try:
            await channel.edit(archived=False)
        except discord.HTTPException:
            pass
    guild = channel.guild
    pairs = []
    while len(players) >= 2:
        pairs.append((players.pop(), players.pop()))
    if players:  # нечётный — проходит дальше без боя
        bye = players.pop()
        db.x("INSERT INTO t_matches (tournament_id, round, a_id, b_id, winner_id, status) VALUES (?, ?, ?, NULL, ?, 'done')",
             (tid, rnd, bye, bye))
        track(tid, await channel.send(f"🍀 <@{bye}> проходит в следующий раунд без боя.",
                                      allowed_mentions=discord.AllowedMentions.none()))
    lines = []
    for a_id, b_id in pairs:
        mid = db.x("INSERT INTO t_matches (tournament_id, round, a_id, b_id, status) VALUES (?, ?, ?, ?, 'running')",
                   (tid, rnd, a_id, b_id))
        a, b = guild.get_member(a_id), guild.get_member(b_id)
        if a is None or b is None:  # кто-то ушёл с сервера — техническая победа
            winner = a_id if a else b_id
            db.x("UPDATE t_matches SET winner_id = ?, status = 'done' WHERE id = ?", (winner, mid))
            continue
        lines.append(f"⚔️ <@{a_id}> vs <@{b_id}>")
        asyncio.create_task(tournament_match(client, tid, mid, a, b, channel))
    await refresh_t(client, tid)
    if lines:
        track(tid, await channel.send(f"🦁 **{t['name']} — раунд {rnd}!**\n" + "\n".join(lines) +
                                      "\nБои идут в закрытых ветках, ходы — минута на раунд.",
                                      allowed_mentions=discord.AllowedMentions(users=True)))
    await maybe_next_round(client, tid)


async def tournament_match(client: discord.Client, tid: int, mid: int, a: discord.Member, b: discord.Member,
                           channel: discord.TextChannel) -> None:
    try:
        thread = await make_thread(channel, a, b, f"🦁 Турнир: {a.display_name} vs {b.display_name}")
        await thread.send(f"{a.mention} {b.mention} — турнирный бой! Отказаться нельзя. Начинаем через 30 секунд.",
                          allowed_mentions=discord.AllowedMentions(users=True))
        await asyncio.sleep(30)
        winner = await run_duel(client, a, b, thread, tid)
        if winner is None:  # ничья в турнире — решает жребий
            winner = random.choice([a.id, b.id])
            track(tid, await channel.send(f"🎲 Ничья! Жребий отдаёт победу <@{winner}>.",
                                          allowed_mentions=discord.AllowedMentions.none()))
    except Exception:
        log.exception("Турнирный бой %s", mid)
        winner = random.choice([a.id, b.id])
    loser = b.id if winner == a.id else a.id
    db.x("UPDATE t_matches SET winner_id = ?, status = 'done' WHERE id = ?", (winner, mid))
    db.x("UPDATE t_players SET alive = 0 WHERE tournament_id = ? AND user_id = ?", (tid, loser))
    await refresh_t(client, tid)
    await maybe_next_round(client, tid)


_t_locks: dict[int, asyncio.Lock] = {}


async def maybe_next_round(client: discord.Client, tid: int) -> None:
    """Если все бои раунда сыграны — следующий раунд или финал (защищено от двойного запуска)."""
    lock = _t_locks.setdefault(tid, asyncio.Lock())
    async with lock:
        t = db.q("SELECT * FROM tournaments WHERE id = ?", (tid,))[0]
        if t["status"] != "running":
            return
        matches = db.q("SELECT * FROM t_matches WHERE tournament_id = ? AND round = ?", (tid, t["round"]))
        if not matches or any(m["status"] != "done" for m in matches):
            return
        winners = [m["winner_id"] for m in matches]
        if len(winners) == 1:
            await finish_tournament(client, tid, winners[0])
            return
    await start_round(client, tid, winners)


def roman(n: int) -> str:
    out = ""
    for v, r in ((10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= v:
            out += r
            n -= v
    return out


async def crown(guild, winner_id: int, reason: str) -> str:
    """Роль «Чемпион Арены» — победителю (у прежнего снимается). Возвращает приписку об ошибке или ""."""
    try:
        role = discord.utils.get(guild.roles, name=CHAMPION_ROLE)
        if role is None:
            role = await guild.create_role(name=CHAMPION_ROLE, colour=discord.Colour.gold(), hoist=True,
                                           reason="Чемпион Арены")
        for m in list(role.members):
            if m.id != winner_id:
                await m.remove_roles(role, reason="Новый чемпион")
        member = guild.get_member(winner_id)
        if member:
            await member.add_roles(role, reason=reason)
    except discord.HTTPException:
        return "\n(роль выдать не удалось — проверьте права бота «Управлять ролями»)"
    finally:
        db.set_meta("champion", str(winner_id))
    return ""


async def finish_tournament(client: discord.Client, tid: int, winner_id: int) -> None:
    db.x("UPDATE tournaments SET status = 'done', winner_id = ? WHERE id = ?", (winner_id, tid))
    t = db.q("SELECT * FROM tournaments WHERE id = ?", (tid,))[0]
    channel = client.get_channel(t["channel_id"])
    guild = channel.guild
    note = await crown(guild, winner_id, f"Победа в турнире №{tid}")
    prize = await T.pay_prize(tid, winner_id)
    if prize:
        note += f"\n💰 Призовой фонд **{T.money(prize)}** — победителю!"
    await refresh_t(client, tid)
    rounds = []
    for r in range(1, t["round"] + 1):
        fights = []
        for m in db.q("SELECT * FROM t_matches WHERE tournament_id = ? AND round = ? ORDER BY id", (tid, r)):
            if m["b_id"] is None:
                fights.append(f"🍀 <@{m['a_id']}> — милостью Фортуны прошёл без боя")
            else:
                loser = m["b_id"] if m["winner_id"] == m["a_id"] else m["a_id"]
                fights.append(f"⚔️ <@{m['winner_id']}> поверг <@{loser}>")
        name = "Последний бой" if r == t["round"] else f"Круг {roman(r)}"
        rounds.append(f"**{name}**\n" + "\n".join(fights))
    text = (f"🏛️ **Игры «{t['name']}» окончены!**\n"
            f"Песок арены остыл. Венец победителя по праву достаётся <@{winner_id}> — "
            f"отныне он **{CHAMPION_ROLE}**! 🌿{note}\n\n"
            "📜 **Летопись арены**\n" + "\n\n".join(rounds) +
            "\n\n*Ave, victor! Толпа бросает розы на песок.* 🌹")
    final = await channel.send(text[:2000], allowed_mentions=discord.AllowedMentions(users=[discord.Object(winner_id)]))
    champ = discord.Embed(title=f"👑 {t['name']} — чемпион", color=discord.Color.gold(),
                          description=(f"<@{winner_id}> — **{CHAMPION_ROLE}**! 🌿\n\n📜 **Летопись арены**\n"
                                       + "\n\n".join(rounds))[:4000], timestamp=datetime.now(timezone.utc))
    member = guild.get_member(winner_id)
    if member is not None:
        champ.set_thumbnail(url=member.display_avatar.url)
    await post_fame(client, champ)
    asyncio.create_task(cleanup_tournament(client, tid, final.id))


# ================= ПАНЕЛЬ =================

TIGER_SCENES = [
    "Решётка поднимается. Из тени выходит тигр — медленно, не торопясь. {who} успевает сделать ровно два шага. "
    "Трибуны ревут. От {who} остаются только сандалии.",
    "Песок арены ещё тёплый. {who} пытается договориться с тигром. Тигр не ведёт переговоров. Обед подан.",
    "{who} выходит на арену с деревянным мечом и уверенным видом. Через минуту у тигра довольный вид, "
    "а у меча — новый хозяин.",
    "Принцепс опускает большой палец. Тигр понимает знак правильно. {who} — больше не проблема Республики.",
    "{who} бежит три круга по арене — публика аплодирует выносливости. На четвёртом круге тигр срезает угол.",
    "Тигр голоден третий день. {who} — первое, что попалось ему на глаза. Совпадение? Нет. Решение Сената.",
]
TIGER_ART = ("tiger", "tiger4", "tiger2", "tiger", "tiger3", "tiger5")   # картинка к каждой сцене, по порядку
_tiger_last = ""
TIGER_ON = False   # пункт меню скрыт, пока Павел не согласовал (тогда же — "cogs.tiger" в bot.py)


def tiger_scene() -> tuple[str, str]:
    """(текст, картинка): случайная сцена, картинка не та же, что в прошлый раз."""
    global _tiger_last
    text, art = random.choice([p for p in zip(TIGER_SCENES, TIGER_ART) if p[1] != _tiger_last])
    _tiger_last = art
    return text, art


class TigerPick(discord.ui.View):
    """Скормить тигру: выбрать жертву — сцена на арене, жертва пингуется и получает мут (cogs/tiger.py)."""

    def __init__(self) -> None:
        super().__init__(timeout=120)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Кого скормить тигру?")
    async def pick(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        victim = select.values[0]
        self.stop()
        await interaction.response.edit_message(content="🐅 Тигр выпущен.", view=None)
        text, art_name = tiger_scene()
        scene = text.format(who=f"**{victim.display_name}**")
        e = discord.Embed(title="🐅 Скормлен тигру", description=scene, color=0x8B1E1E)
        e.set_footer(text="По воле Принцепса")
        where = colosseum_channel(interaction.client) or interaction.channel  # в общий чат Колизея
        try:   # громко: жертва должна получить уведомление (Павел, 2026-12-22)
            art = framed(art_name, where, e)
            msg = await where.send(content=victim.mention, embed=e, silent=False, **art,
                                   allowed_mentions=discord.AllowedMentions(users=[victim]))
            posted = f"\nСообщение с пингом: {msg.jump_url}"
        except discord.HTTPException as err:
            log.warning("Сцена с тигром: %s", err)
            posted = f"\n⚠️ Сообщение в Колизей не отправилось ({err.status})."
        if not isinstance(victim, discord.Member):
            await interaction.edit_original_response(content="🐅 Этого человека уже нет на сервере.")
            return
        from cogs import tiger
        await interaction.edit_original_response(content=f"🐅 **{victim.display_name}**: {await tiger.feed(victim)}{posted}")


class ColosseumPanel(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        if T.db is None:  # казна (денарии, ставки) пока выключена — пункт «Богачи» скрыт
            self.menu.options = [o for o in self.menu.options if o.value != "rich"]
        if not TIGER_ON:
            self.menu.options = [o for o in self.menu.options if o.value != "tiger"]

    @discord.ui.button(label="Вызвать на дуэль", emoji="⚔️", style=discord.ButtonStyle.danger, custom_id="col:duel")
    async def duel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not is_fighter(interaction.user):
            await say(interaction, "⛔ На арену выходят легионеры, союзники и гладиаторы.")
            return
        if interaction.user.id in busy:
            await say(interaction, "Ты уже на арене!")
            return
        await say(interaction, "⚔️ Кого вызываешь?", view=ChallengeView())

    @discord.ui.button(label="Бой со львом", emoji="🐾", style=discord.ButtonStyle.secondary, custom_id="col:lion")
    async def lion(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await fight_lion(interaction)

    @discord.ui.button(label="Своя игра", emoji="🏛️", style=discord.ButtonStyle.primary, custom_id="col:cert")
    async def certamen(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not is_fighter(interaction.user):
            await say(interaction, "⛔ Играть могут легионеры, союзники и гладиаторы.")
            return
        from cogs import certamen
        from cogs.janitor import forget_later
        res = await interaction.response.send_message(certamen.PLAY_TEXT, view=certamen.PlayView(), ephemeral=True)
        forget_later(interaction, ttl=RATINGS_TTL, message_id=getattr(res, "message_id", None))

    @discord.ui.select(placeholder="🏟️ Колизей…", custom_id="col:menu", options=[
        discord.SelectOption(label="Рейтинги", value="ratings", emoji="🏆"),
        discord.SelectOption(label="Богачи и мой кошелёк", value="rich", emoji="💰"),
        discord.SelectOption(label="Объявить турнир (Сенат, Принцепс)", value="tournament", emoji="🦁"),
        discord.SelectOption(label="Добавить вопрос (командование)", value="addq", emoji="➕"),
        discord.SelectOption(label="Скормить тигру (Принцепс)", value="tiger", emoji="🐅"),
    ])
    async def menu(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        choice = select.values[0]
        if choice == "ratings":
            await show_ratings(interaction)
            try:   # сбросить галочку: иначе телефон не даёт выбрать тот же пункт второй раз
                await interaction.message.edit(view=ColosseumPanel())
            except discord.HTTPException:
                pass
        elif choice == "arena":
            await say(interaction, embed=arena_embed(interaction.user))
        elif choice == "matches":
            await say(interaction, embed=matches_embed())
        elif choice == "rich":
            await say(interaction, embed=T.rich_embed(interaction.user))
        elif choice == "scholars":
            from cogs import certamen
            await say(interaction, embed=certamen.rating_embed(interaction.user))
        elif choice == "tournament":
            from cogs.league import TournamentKindView, can_announce
            if not can_announce(interaction.user):
                await say(interaction, "⛔ Турниры объявляют Сенаторы и Принцепс.")
                return
            await say(interaction, "🦁 Какой турнир объявить?\n⚡ **Быстрый** — сетка на выбывание в назначенный час.\n"
                                   "🏆 **Долгий** — несколько дней: каждая победа на арене — очко в таблице.",
                      view=TournamentKindView())
        elif choice == "addq":
            if not can_create(interaction.user):
                await say(interaction, "⛔ Это для Принцепса, Консулов и Сената.")
                return
            from cogs import certamen
            await interaction.response.send_modal(certamen.QuestionModal())
        elif choice == "tiger" and TIGER_ON:
            if interaction.user.id != interaction.guild.owner_id:
                await say(interaction, "⛔ Тигра выпускает только Принцепс.")
                return
            await say(interaction, "🐅 Кого скормить тигру?", view=TigerPick())


MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")


def short(name: str) -> str:
    """Ник без тега клана и значков впереди, чтобы строка влезала в экран телефона: «[=Л=] Марк» → «Марк»."""
    cut = re.sub(r"^(?:\\?[\[［(【][^\]］)】]*[\]］)】]|[\s|·•\u200b\ufe0f\u2300-\u2bff\U0001F000-\U0001FAFF])+", "", name).strip()
    return cut or name


def last_fights(n: int = 5) -> str:
    """Последние бои для панели: дуэли, турнирные бои и лев (без «Своей игры»). По дням, один бой — одна строка."""
    return by_days([r for r in load_log() if r.get("kind") in (None, "duel", "tour", "lion")][:-n - 1:-1], fight_line)


def panel_embed() -> discord.Embed:
    """Порядок (Павел, 2026-12-31): итог последнего боя, топ-3, последние бои, в самом низу, над кнопками, чем заняться."""
    parts = []
    if result := last_result():
        parts.append(f"### Итог последнего боя\n{result}")
    if top := top_three():
        parts.append(f"### Лучшие бойцы\n-# победы : поражения в дуэлях\n{top}")
    if fights := last_fights():   # всегда на виду (Павел, 2026-12-30); новый бой — панель правится на месте
        parts.append(f"### Последние бои\n{fights}")
    parts.append(("### Чем заняться\n" if parts else "")
                 + "**Дуэль:** бой один на один\n"
                   "**Бой со львом:** за победу роль «Гладиатор»\n"
                   "**Своя игра:** 10 вопросов о Риме")
    return discord.Embed(title="🏟️ КОЛИЗЕЙ", description="\n".join(parts), color=discord.Color.dark_red())


class Colosseum(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Стал легионером, союзником или гладиатором — лично позвать в Арену (пинг сразу удаляется)."""
        if {r.id for r in before.roles} == {r.id for r in after.roles}:
            return
        from cogs.util import gained, invite
        glad = discord.utils.get(after.guild.roles, name=GLADIATOR_ROLE)
        ids = [config.MEMBER_ROLE_ID, config.ALLY_ROLE_ID, glad.id if glad else 0]
        if gained(before, after, ids):
            await invite(await get_thread(self.bot, db.meta("arena_thread")), after,
                         "тебе открыта Арена Колизея: дуэли, лев, турниры")

    async def cog_load(self) -> None:
        self.ticker.start()

    async def cog_unload(self) -> None:
        self.ticker.cancel()

    @tasks.loop(minutes=1)
    async def ticker(self) -> None:
        now = time.time()
        try:  # долгие турниры: закрыть в срок, потом убрать ветку в архив
            from cogs import league
            await league.tick(self.bot)
        except Exception:
            log.exception("Долгий турнир")
        # турниры: старт
        for t in db.q("SELECT * FROM tournaments WHERE status = 'signup' AND starts_at <= ?", (int(now),)):
            players = [p["user_id"] for p in db.q("SELECT user_id FROM t_players WHERE tournament_id = ?", (t["id"],))]
            channel = self.bot.get_channel(t["channel_id"])
            if len(players) < 2:
                db.x("UPDATE tournaments SET status = 'cancelled' WHERE id = ?", (t["id"],))
                await T.cancel_fees(t["id"])
                await refresh_t(self.bot, t["id"])
                if channel:
                    from cogs.janitor import later, later_channel
                    msg = await channel.send(f"🚫 Турнир «{t['name']}» не состоялся — мало бойцов.")
                    if isinstance(channel, discord.Thread):
                        later_channel(channel.id, 3 * 3600)
                    else:
                        later(msg, 3 * 3600)
                continue
            try:
                await start_round(self.bot, t["id"], players)
            except Exception:
                log.exception("Старт турнира %s", t["id"])

    @ticker.before_loop
    async def before_ticker(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if getattr(self, "_started", False):
            return
        self._started = True
        if colosseum_channel(self.bot):
            await arena_thread(self.bot)

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        if db.meta("arena_thread") == str(after.id) and after.archived and not after.locked:
            try:
                await after.edit(archived=False)
            except discord.HTTPException:
                pass

    @app_commands.command(name="колизей", description="Панель Колизея — в ветку «Арена Колизея» этого канала")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def post_panel(self, interaction: discord.Interaction) -> None:
        if not can_create(interaction.user):
            await say(interaction, "⛔ Недостаточно прав.")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        db.set_meta("channel_id", str(arena_parent(interaction.channel).id))
        where = await arena_thread(self.bot, repost=True)
        await interaction.followup.send(f"✅ Арена Колизея: {where.mention}" if where else
                                        "⚠️ Не удалось создать ветку арены.", ephemeral=True)

    @app_commands.command(name="дуэль", description="Вызвать легионера на дуэль")
    @app_commands.describe(соперник="Кого вызываешь")
    @app_commands.guild_only()
    async def duel_cmd(self, interaction: discord.Interaction, соперник: discord.Member) -> None:
        if not is_fighter(interaction.user):
            await say(interaction, "⛔ На арену выходят легионеры, союзники и гладиаторы.")
            return
        await challenge(interaction, соперник, edit=False)


async def setup(bot: commands.Bot) -> None:
    global db
    db = DB(DB_PATH)
    bot.add_view(ColosseumPanel())
    bot.add_dynamic_items(TButton, RematchButton)
    await bot.add_cog(Colosseum(bot))
