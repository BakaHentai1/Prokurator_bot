"""Общие помощники для модулей Прокуратора (не модуль бота — просто библиотека)."""
import logging
from typing import Optional

import discord

log = logging.getLogger("util")

SYSTEM_NOTICES = (discord.MessageType.thread_created, discord.MessageType.pins_add)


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


async def drop_system_messages(channel, bot_id: int, limit: int = 5, kinds=SYSTEM_NOTICES) -> None:
    """Убрать служебные «бот начал ветку» / «бот закрепил сообщение» от бота."""
    try:
        async for m in channel.history(limit=limit):
            if m.author.id == bot_id and m.type in kinds:
                await m.delete()
    except (discord.HTTPException, AttributeError):
        pass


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
