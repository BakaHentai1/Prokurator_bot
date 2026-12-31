"""Общие помощники для модулей Прокуратора (не модуль бота — просто библиотека)."""
import asyncio
import logging
from typing import Optional

import discord

log = logging.getLogger("util")



async def get_thread(client: discord.Client, tid: Optional[int], unarchive: bool = False):
    """Ветка или канал по id: из кэша, иначе запросом. С unarchive=True — вернуть ветку из архива."""
    if not tid:
        return None
    channel = client.get_channel(int(tid))
    if channel is None:
        try:
            channel = await client.fetch_channel(int(tid))
        except discord.HTTPException:
            return None
    if unarchive and isinstance(channel, discord.Thread) and channel.archived:
        try:
            await channel.edit(archived=False)
        except discord.HTTPException:
            pass
    return channel


async def ping_briefly(where, text: str, seconds: int = 60, roles: bool = True, users: bool = False):
    """Пинг ролей. В ветке он остаётся навсегда: пинг добавляет людей в ветку, и если его удалить,
    ветка пропадает у них из списка слева. В обычном канале — удаляется через seconds."""
    try:
        msg = await where.send(text, allowed_mentions=discord.AllowedMentions(roles=roles, users=users))
    except discord.HTTPException as e:
        log.warning("Пинг не отправлен: %s", e)
        return None
    if isinstance(where, discord.Thread):
        return msg
    from cogs.janitor import later
    later(msg, seconds)
    return msg


def _ping_marker(text: str) -> str:
    """Хвост пинга после упоминаний ролей («— здесь панель Консулата.») — по нему узнаём старые пинги."""
    return text.rsplit(">", 1)[-1].strip()


async def drop_old_pings(thread, text: str, keep: Optional[int] = None, limit: int = 200) -> int:
    """Удалить прежние пинги бота в этой ветке (кроме keep) — чтобы был один. Узнаём по началу хвоста
    («— здесь панель …», «— арена здесь…»): так находятся и пинги со старым текстом."""
    marker = _ping_marker(text)
    me = getattr(getattr(thread, "guild", None), "me", None)
    if not marker or me is None or not hasattr(thread, "history"):
        return 0
    n = 0
    try:
        async for m in thread.history(limit=limit):
            if m.author.id == me.id and m.id != keep and m.role_mentions and marker[:14] in m.content:
                try:
                    await m.delete()
                    n += 1
                except discord.HTTPException:
                    pass
    except discord.HTTPException as e:
        log.warning("Старые пинги в %s: %s", getattr(thread, "name", thread), e)
    return n


async def reping(thread, text: str, old_id: Optional[int] = None) -> Optional[int]:
    """Новый пинг ролей в ветке вместо добавления по одному: упомянутые роли попадают в ветку без
    системного «добавляет … к ветке» (его нельзя удалить). Все прежние такие пинги убираются —
    в ветке всегда один."""
    try:
        msg = await thread.send(text, allowed_mentions=discord.AllowedMentions(roles=True, users=False,
                                                                               everyone=False))
    except discord.HTTPException as e:
        log.warning("Пинг в ветке %s не отправлен: %s", getattr(thread, "name", thread), e)
        return None
    if old_id and int(old_id) != msg.id:
        try:
            await thread.get_partial_message(int(old_id)).delete()
        except discord.HTTPException:
            pass
    await drop_old_pings(thread, text, keep=msg.id)
    return msg.id


async def ping_users(thread, user_ids, text: str = "открыт доступ к этой панели", ttl: float = 2,
                     silent: bool = False):
    """Позвать конкретных людей в ветку упоминанием (без «добавляет … к ветке») и сразу убрать пинг.
    В ветке они остаются за счёт постоянного пинга их ролей."""
    ids = [int(u) for u in dict.fromkeys(user_ids)]
    if not ids:
        return None
    try:
        msg = await thread.send("👋 " + " ".join(f"<@{u}>" for u in ids) + f" — {text}.", silent=silent,
                                allowed_mentions=discord.AllowedMentions(
                                    users=[discord.Object(id=u) for u in ids], roles=False, everyone=False))
    except discord.HTTPException as e:
        log.warning("Пинг в ветке %s не отправлен: %s", getattr(thread, "name", thread), e)
        return None
    from cogs.janitor import later
    later(msg, 60)          # запасной вариант — если бот перезапустится в эти секунды

    async def drop() -> None:
        await asyncio.sleep(ttl)   # пара секунд — Discord успевает добавить человека в ветку
        try:
            await msg.delete()
        except discord.HTTPException:
            pass
    asyncio.get_running_loop().create_task(drop())
    return msg


def gained(before, after, role_ids) -> bool:
    """Получил ли человек доступ: раньше ни одной из ролей не было, теперь есть."""
    ids = {int(i) for i in role_ids if i}
    had = any(r.id in ids for r in getattr(before, "roles", []))
    has = any(r.id in ids for r in getattr(after, "roles", []))
    return has and not had


async def invite(thread, member, text: str) -> bool:
    """Новичок с ролью — позвать лично (пинг сразу удаляется); уже в ветке — ничего."""
    if thread is None or await in_thread(thread, member.id):
        return False
    return await ping_users(thread, [member.id], text) is not None


async def in_thread(thread, uid: int) -> bool:
    try:
        await thread.fetch_member(uid)
        return True
    except discord.NotFound:
        return False
    except (discord.HTTPException, AttributeError):
        return False


async def add_once(thread, member) -> bool:
    """Добавить в ветку, только если человека там ещё нет. Discord пишет «добавляет … к ветке»,
    и это сообщение нельзя удалить даже боту — поэтому лишних добавлений не делаем."""
    if await in_thread(thread, member.id):
        return False
    try:
        await thread.add_user(member)
        return True
    except discord.HTTPException as e:
        log.warning("Не добавил %s в ветку %s: %s", member, getattr(thread, "name", thread), e)
        return False


def connect_db(path):
    """SQLite с журналом WAL: быстрее пишет на телефоне и не блокирует чтение во время записи."""
    import sqlite3
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.DatabaseError:
        pass
    return conn


# ---------- права (общие для всех модулей) ----------

def is_admin(member) -> bool:
    """Администратор сервера или владелец."""
    return isinstance(member, discord.Member) and (
        member.guild_permissions.administrator or member.guild.owner_id == member.id
    )


def has_any(member, roles) -> bool:
    return isinstance(member, discord.Member) and any(r.id in roles for r in member.roles)


def officer(member) -> bool:
    """Офицеры (Центурион и выше) и администраторы."""
    from cogs.consulate import officer_roles
    return is_admin(member) or has_any(member, officer_roles())


class SqlMixin:
    """Общие методы баз: meta-значения и короткие запросы. Нужен self.conn и таблица meta(key, value)."""

    def meta(self, key: str):
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
        self.conn.commit()

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, args)]

    def x(self, sql: str, args: tuple = ()) -> int:
        cur = self.conn.execute(sql, args)
        self.conn.commit()
        return cur.lastrowid
