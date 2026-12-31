"""«Скормить тигру» (перенесено из TRIBUNUS) — мут на 5 минут, который до срока может снять только владелец сервера (Павел, 2026-12-22).

Мут — тайм-аут Discord: нельзя писать и заходить в голосовые. Кто уже сидит в голосовом — остаётся там, но с
выключенными микрофоном и звуком. Пока мут идёт, к ролям добавлена роль «Труп» (без прав), остальные не трогаются.
Если мут, «Труп» или заглушение снял кто-то другой, бот возвращает; снял владелец — жертва свободна целиком.
Сроки лежат в data/extras.json (cogs/store.py) и переживают перезапуск.
Самого владельца Discord мутить не даёт, ботов не трогаем — для них остаётся только сцена на арене.
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

import config
from cogs import store

log = logging.getLogger("tiger")

MUTE_FOR = 5 * 60
CORPSE_ROLE = "Труп"
KEY = "tiger_mutes"     # {id человека: до какого времени мут}
VOICE_KEY = "tiger_voice"   # {id: ["mute", "deafen"]} — что бот заглушил в голосовом и должен вернуть


def _until(guild: discord.Guild, uid: int) -> float:
    return (store.get(KEY) or {}).get(str(uid), 0)


def _save(guild: discord.Guild, uid: int, until: float) -> None:
    data = dict(store.get(KEY) or {})
    data.pop(str(uid), None)
    if until:
        data[str(uid)] = until
    store.put(KEY, data)


def _muted(member: discord.Member, until: float) -> bool:
    return member.timed_out_until is not None and member.timed_out_until.timestamp() >= until - 5


async def _mute(member: discord.Member, until: float) -> None:
    """Тайм-аут до until. Более долгий, уже стоящий, не укорачиваем."""
    if until > time.time() and not _muted(member, until):
        await member.edit(timed_out_until=datetime.fromtimestamp(until, timezone.utc), reason="Скормлен тигру")


def corpse_role(guild: discord.Guild):
    return (guild.get_role(store.get("corpse_role") or 0)
            or discord.utils.get(guild.roles, name=CORPSE_ROLE))


async def _give_corpse(member: discord.Member) -> None:
    guild = member.guild
    r = corpse_role(guild)
    if r is None:
        r = await guild.create_role(name=CORPSE_ROLE, permissions=discord.Permissions.none(), reason="Скормлен тигру")
    store.put("corpse_role", r.id)
    if r not in member.roles:
        await member.add_roles(r, reason="Скормлен тигру")


def _voice_flags(guild: discord.Guild, uid: int) -> list[str]:
    return (store.get(VOICE_KEY) or {}).get(str(uid), [])


def _save_voice(guild: discord.Guild, uid: int, flags: list[str]) -> None:
    data = dict(store.get(VOICE_KEY) or {})
    data.pop(str(uid), None)
    if flags:
        data[str(uid)] = flags
    store.put(VOICE_KEY, data)


async def _silence(member: discord.Member) -> None:
    """В голосовом: выключить микрофон и звук. Что было выключено до нас — запоминать не надо, оно так и останется."""
    v = member.voice
    if v is None or v.channel is None:
        return
    off = [k for k, already in (("mute", v.mute), ("deafen", v.deaf)) if not already]
    if off:
        _save_voice(member.guild, member.id, sorted({*_voice_flags(member.guild, member.id), *off}))
        await member.edit(**{k: True for k in off}, reason="Скормлен тигру")


async def _unsilence(member: discord.Member) -> None:
    """Вернуть микрофон и звук. Discord позволяет это, только пока человек в голосовом; иначе — когда зайдёт."""
    flags = _voice_flags(member.guild, member.id)
    if flags and member.voice is not None and member.voice.channel is not None:
        await member.edit(**{k: False for k in flags}, reason="Мут после тигра закончился")
        _save_voice(member.guild, member.id, [])


async def _release(guild: discord.Guild, uid: int) -> None:
    """Владелец снял что-то одно — отпустить целиком."""
    _save(guild, uid, 1)   # срок вышел досрочно; если дальше сбой — добьёт ticker
    try:
        member = guild.get_member(uid) or await guild.fetch_member(uid)
        if member.is_timed_out():
            await member.edit(timed_out_until=None, reason="Владелец снял мут после тигра")
    except discord.HTTPException as e:
        log.warning("Тайм-аут с %s не снят: %s", uid, e)
    await _finish(guild, uid)


async def _finish(guild: discord.Guild, uid: int) -> None:
    """Мут кончился: снять «Труп», вернуть звук. Не вышло — запись остаётся, следующий проход повторит."""
    r = corpse_role(guild)
    try:
        member = guild.get_member(uid) or await guild.fetch_member(uid)
        if r is not None and r in member.roles:
            await member.remove_roles(r, reason="Мут после тигра закончился")
        await _unsilence(member)
    except discord.NotFound:
        pass   # ушёл с сервера
    except discord.HTTPException as e:
        log.warning("Не снял «Труп» или заглушение с %s: %s", uid, e)
        return
    if _until(guild, uid) <= time.time():   # за это время могли скормить ещё раз
        _save(guild, uid, 0)


async def feed(member: discord.Member) -> str:
    """Замутить жертву. Возвращает, что ответить владельцу."""
    guild = member.guild
    if member.id == guild.owner_id:
        return "только сцена: владельца сервера Discord мутить не даёт."
    if member.bot:
        return "только сцена: это бот."
    member = guild.get_member(member.id) or member
    before, until = _until(guild, member.id), time.time() + MUTE_FOR
    _save(guild, member.id, until)
    try:
        await _mute(member, until)
    except discord.HTTPException as e:
        log.warning("Мут после тигра, %s: %s", member, e)
        _save(guild, member.id, before)
        return (f"мут не поставлен, Discord не дал ({e.status}). Так бывает, если роль жертвы выше роли бота "
                "или у жертвы права администратора.")
    problems = ""
    try:
        await _give_corpse(member)
    except discord.HTTPException as e:
        log.warning("Роль «Труп» для %s: %s", member, e)
        problems += f" Роль «Труп» выдать не вышло ({e.status})."
    try:
        await _silence(member)
    except discord.HTTPException as e:
        log.warning("Не заглушён в голосовом %s: %s", member, e)
        problems += f" Заглушить в голосовом не вышло ({e.status})."
    try:
        await member.send("🐅 По воле Сената ты был скормлен тигру. У тебя мут на 5 минут.")
    except discord.HTTPException as e:   # личка закрыта
        log.info("Личка после тигра, %s: %s", member, e)
        problems += " Личное сообщение не дошло: у человека закрыта личка."
    return "труп, мут на 5 минут. Раньше снять можешь только ты." + problems


async def by_owner(guild: discord.Guild, uid: int, action: discord.AuditLogAction) -> bool:
    """Это сейчас сделал владелец? По журналу аудита; не нашли запись — считаем, что нет."""
    since = discord.utils.utcnow() - timedelta(seconds=5)
    for _ in range(4):   # запись появляется чуть позже события
        await asyncio.sleep(1.5)
        try:
            async for e in guild.audit_logs(limit=10, action=action):
                if (getattr(e.target, "id", None) == uid and e.created_at >= since
                        and e.user is not None and e.user.id != guild.me.id):
                    return e.user.id == guild.owner_id
        except discord.HTTPException as e:
            log.warning("Журнал аудита: %s", e)
            return False
    return False


class Tiger(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.ticker.start()

    async def cog_unload(self) -> None:
        self.ticker.cancel()

    @tasks.loop(seconds=15)
    async def ticker(self) -> None:
        guild = self.bot.get_guild(config.GUILD_ID)
        for uid, until in list((store.get(KEY) or {}).items()) if guild else []:
            if until <= time.time():
                try:
                    await _finish(guild, int(uid))
                except Exception:
                    log.exception("Конец мута после тигра")

    @ticker.before_loop
    async def before_ticker(self) -> None:
        await self.bot.wait_until_ready()

    async def guard(self, member: discord.Member, action: discord.AuditLogAction) -> None:
        """Наказание сняли раньше срока: владелец — отпустить, кто-то другой — вернуть всё на место."""
        guild = member.guild
        if await by_owner(guild, member.id, action):
            await _release(guild, member.id)
            return
        until = _until(guild, member.id)
        if until <= time.time():   # пока искали, срок вышел
            return
        member = guild.get_member(member.id) or member
        try:
            await _mute(member, until)
            await _give_corpse(member)
            await _silence(member)
        except discord.HTTPException as e:
            log.warning("Мут после тигра не вернулся, %s: %s", member, e)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        until = _until(after.guild, after.id)
        if until <= time.time():
            return
        r = corpse_role(after.guild)
        if _muted(before, until) and not _muted(after, until):
            await self.guard(after, discord.AuditLogAction.member_update)
        elif r in before.roles and r not in after.roles:
            await self.guard(after, discord.AuditLogAction.member_role_update)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState) -> None:
        if after.channel is None:
            return
        guild = member.guild
        active = _until(guild, member.id) > time.time()
        try:
            if before.channel is None:   # зашёл: заглушить труп или вернуть звук тому, чей срок уже вышел
                await (_silence(member) if active else _unsilence(member))
            elif active and ((before.mute and not after.mute) or (before.deaf and not after.deaf)):
                await self.guard(member, discord.AuditLogAction.member_update)
        except discord.HTTPException as e:
            log.warning("Голосовой, %s: %s", member, e)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Вышел и вернулся до срока — «Труп» и мут снова на месте."""
        if _until(member.guild, member.id) <= time.time():
            return
        await asyncio.sleep(5)   # сначала регистрация снимет старые роли и выдаст «Плебея»
        until = _until(member.guild, member.id)
        if until <= time.time():
            return
        member = member.guild.get_member(member.id) or member
        try:
            await _mute(member, until)
            await _give_corpse(member)
        except discord.HTTPException as e:
            log.warning("Труп %s вернулся на сервер: %s", member, e)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Tiger(bot))
