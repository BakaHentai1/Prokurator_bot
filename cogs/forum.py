"""Форум — открытый чат. Раз в сутки бот напоминает: интел, скрины и сведения Легиона сюда не кидать.
Старое напоминание удаляется, а если после него никто не писал — новое не публикуется."""
import json
import logging
import os
import time
from typing import Optional

import discord
from discord.ext import commands, tasks

import config

log = logging.getLogger(__name__)
STATE = config.DATA_DIR / "forum.json"

def reminder() -> discord.Embed:
    # Регистратум — ветка, её id бот хранит сам (REGISTRATUM_CHANNEL_ID в .env может быть устаревшим)
    from cogs.registration import _threads
    rid = _threads().get("registratum") or config.REGISTRATUM_CHANNEL_ID
    reg = f"<#{rid}>" if rid else "Регистратум"
    return discord.Embed(
        title="🏛️ Форум — открытый чат",
        description="Здесь бывают чужие глаза.\n"
                    "🚫 Не кидайте интел, скрины карты, складов и техники.\n"
                    "🤐 Не распространяйте сведения Легиона — для этого есть закрытые каналы.\n"
                    f"📜 Хотите вступить в Легион или сменить роль — {reg}.",
        color=discord.Color.dark_red(),
    )


def forum_channel(client: discord.Client) -> Optional[discord.TextChannel]:
    cid = int(os.getenv("FORUM_CHANNEL_ID", "0").strip() or 0)
    if cid:
        ch = client.get_channel(cid)
        if isinstance(ch, discord.TextChannel):
            return ch
    guild = client.get_guild(config.GUILD_ID)
    if guild is None:
        return None
    for ch in guild.text_channels:
        if "форум" in ch.name.casefold():
            return ch
    return None


def _load() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(data), encoding="utf-8")


async def post_reminder(client: discord.Client) -> None:
    channel = forum_channel(client)
    if channel is None:
        return
    data = _load()
    if data.get("reminder") and data.get("v") != 3:  # текст напоминания обновился — поправить висящее
        try:
            await channel.get_partial_message(data["reminder"]).edit(embed=reminder())
        except discord.HTTPException:
            pass
        data["v"] = 3
        _save(data)
    if time.time() - data.get("ts", 0) < 24 * 3600:
        return  # раз в сутки (перезапуск бота не сбивает)
    old = data.get("reminder")
    if old and channel.last_message_id == old:
        return  # после прошлого напоминания тишина — не повторяемся
    if old:
        try:
            await channel.get_partial_message(old).delete()
        except discord.HTTPException:
            pass
    try:
        msg = await channel.send(embed=reminder())
    except discord.HTTPException as e:
        log.warning("Напоминание в Форуме: %s", e)
        return
    data["reminder"] = msg.id
    data["ts"] = int(time.time())
    data["v"] = 3
    _save(data)


async def open_forum(client: discord.Client) -> None:
    """Форум открыт всем: видеть, писать, читать историю (и Плебеям до регистрации)."""
    channel = forum_channel(client)
    if channel is None:
        return
    data = _load()
    if data.get("open_v1") == channel.id:
        return
    perms = dict(view_channel=True, send_messages=True, read_message_history=True,
                 send_messages_in_threads=True, add_reactions=True, attach_files=True, embed_links=True)
    targets = [channel.guild.default_role]
    if config.NEWCOMER_ROLE_ID and channel.guild.get_role(config.NEWCOMER_ROLE_ID):
        targets.append(channel.guild.get_role(config.NEWCOMER_ROLE_ID))
    try:
        for role in targets:
            ow = channel.overwrites_for(role)
            ow.update(**perms)
            await channel.set_permissions(role, overwrite=ow, reason="Форум открыт всем")
    except discord.Forbidden:
        log.warning("Форум: у бота нет права «Управлять каналами/ролями» — права не выставлены")
        return
    except discord.HTTPException as e:
        log.warning("Форум: права не выставлены: %s", e)
        return
    data["open_v1"] = channel.id
    _save(data)
    log.info("Форум открыт всем")


class Forum(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await open_forum(self.bot)

    async def cog_load(self) -> None:
        self.hourly.start()

    async def cog_unload(self) -> None:
        self.hourly.cancel()

    @tasks.loop(hours=1)
    async def hourly(self) -> None:
        await post_reminder(self.bot)

    @hourly.before_loop
    async def before(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Forum(bot))
