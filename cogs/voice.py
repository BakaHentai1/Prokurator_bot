"""Временные голосовые: зашёл в «+ Создать канал» — бот создаёт твой канал и переносит туда; пустой удаляется сам.

«+ Создать канал» ставится один раз: последним в разделе, где больше всего голосовых, открытых легионерам,
с такими же правами, как у соседнего. Удалили вручную — сам не возвращается. Состояние — cogs/store.py.
"""
import logging

import discord
from discord import PermissionOverwrite
from discord.ext import commands

import config
from cogs import store

log = logging.getLogger("voice")
HUB_NAME = "+ Создать канал"
REASON = "Временный голосовой канал"


def neighbours(guild) -> list:
    """Голосовые того раздела, где их больше всего для легионеров. Трибуна не в счёт: она открыта и Плебеям."""
    member = guild.get_role(config.MEMBER_ROLE_ID or 0)
    best = []
    for cat in guild.categories if member else []:
        ok = [c for c in cat.voice_channels if "трибун" not in c.name.casefold()
              and c.permissions_for(member).view_channel and c.permissions_for(member).connect]
        if len(ok) > len(best):
            best = ok
    return best


async def ensure_hub(guild) -> None:
    if store.get("voice_hub"):
        return
    near = neighbours(guild)
    if not near:
        log.warning("Голосовых для легионеров не нашлось — «%s» не создан", HUB_NAME)
        return
    try:
        ch = await guild.create_voice_channel(HUB_NAME, category=near[-1].category, overwrites=dict(near[-1].overwrites),
                                              reason=REASON)
    except discord.HTTPException as e:
        log.error("«%s» не создан: %s", HUB_NAME, e)
        return
    store.put("voice_hub", ch.id)


async def drop(ch) -> bool:
    try:
        await ch.delete(reason=REASON)
    except discord.NotFound:
        pass
    except discord.HTTPException as e:
        log.warning("Пустой голосовой «%s» не удалён: %s", ch.name, e)
        return False
    return True


def forget(cid: int) -> None:
    store.put("voice_temps", [i for i in store.get("voice_temps", []) if i != cid])


class TempVoice(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.started = False

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        guild = self.bot.get_guild(config.GUILD_ID)
        if self.started or guild is None:
            return
        self.started = True
        for cid in store.get("voice_temps", []):   # опустели, пока бот был выключен
            ch = guild.get_channel(cid)
            if ch is None or (not ch.members and await drop(ch)):
                forget(cid)
        await ensure_hub(guild)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after) -> None:
        if member.guild.id != config.GUILD_ID or before.channel == after.channel:
            return
        if after.channel is not None and after.channel.id == store.get("voice_hub") and not member.bot:
            await self.open(member, after.channel)
        old = before.channel
        if old is not None and old.id in store.get("voice_temps", []) and not old.members and await drop(old):
            forget(old.id)

    async def open(self, member, hub) -> None:
        overwrites = dict(hub.overwrites)
        # хозяин может переименовать канал, ограничить число мест и убрать лишнего
        overwrites[member] = PermissionOverwrite(view_channel=True, connect=True, speak=True, manage_channels=True,
                                                 move_members=True, mute_members=True)
        try:
            ch = await member.guild.create_voice_channel(f"🔊 {member.display_name}"[:90], category=hub.category,
                                                         overwrites=overwrites, reason=REASON)
        except discord.HTTPException as e:
            log.warning("Голосовой для %s не создан: %s", member, e)
            return
        store.put("voice_temps", [*store.get("voice_temps", []), ch.id])
        try:
            await member.move_to(ch, reason=REASON)
        except discord.HTTPException:   # уже вышел
            if not ch.members and await drop(ch):
                forget(ch.id)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TempVoice(bot))
