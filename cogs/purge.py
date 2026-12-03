"""Чистка неактивных: раз в неделю (понедельник, 10:00) список молчащих 30+ дней — в ветку «Принципия».
Сенат выбирает бойца: «📨 Напомнить» (ЛС) или «🪓 Разжаловать» (все роли снимаются, выдаётся «Плебей»).
Вручную: /неактивные. Активность — как в кадровом отчёте (чат, голос, операции, голосования…), брейквар не трогаем.
"""
import json
import logging
import time
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config

log = logging.getLogger("purge")
PURGE_DAYS = 30
STATE_FILE = config.DATA_DIR / "purge.json"   # {"week", "channel_id", "message_id", "reminded": {uid: ts}}
SHOW = 25                                     # в выпадающем списке — не больше 25


def _state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state), encoding="utf-8")


def candidates(guild: discord.Guild) -> list[tuple[int, discord.Member]]:
    from cogs.reports import inactive_members
    return [(last, m) for last, m in inactive_members(guild, PURGE_DAYS) if not m.guild_permissions.administrator]


def days_ago(last: int) -> str:
    return f"{int((time.time() - last) // 86400)} дн." if last else "нет данных"


def list_message(guild: discord.Guild) -> tuple[discord.Embed, discord.ui.View | None]:
    from cogs import profiles
    from cogs.reports import top_rank_id
    people = candidates(guild)
    reminded = _state().get("reminded", {})
    e = discord.Embed(title=f"🧹 Чистка: молчат {PURGE_DAYS}+ дней — {len(people)}", color=discord.Color.dark_orange())
    lines = []
    for last, m in people[:SHOW]:
        rid = top_rank_id(m)
        mark = f" · 📨 <t:{reminded[str(m.id)]}:R>" if str(m.id) in reminded else ""
        lines.append(f"{m.mention} {f'<@&{rid}>' if rid else ''} — {f'<t:{last}:R>' if last else 'нет данных'}{mark}")
    e.description = "\n".join(lines) or "Все в строю. 💪"
    if len(people) > SHOW:
        e.description += f"\n…и ещё {len(people) - SHOW} — появятся, когда разберёте этих"
    since = profiles.db.tracking_since() if profiles.db else int(time.time())
    if time.time() - since < PURGE_DAYS * 86400:
        e.add_field(name="⚠️", value=f"Учёт активности идёт с <t:{since}:D> — список полный "
                                     f"<t:{since + PURGE_DAYS * 86400}:R>.", inline=False)
    e.set_footer(text="Выберите бойца ниже · брейквар не трогаем · список обновляется каждый понедельник")
    if not people:
        return e, None
    view = discord.ui.View(timeout=None)
    view.add_item(PurgePick([discord.SelectOption(label=m.display_name[:100], value=str(m.id),
                                                  description=f"тишина: {days_ago(last)}")
                             for last, m in people[:SHOW]]))
    return e, view


async def post_list(client: discord.Client, guild: discord.Guild) -> discord.Message | None:
    """Новый список в Принципию (старый удаляется)."""
    from cogs.registration import principia
    from cogs.util import get_thread
    state = _state()
    old = await get_thread(client, state.get("channel_id"))
    if old is not None and state.get("message_id"):
        try:
            await old.get_partial_message(state["message_id"]).delete()
        except discord.HTTPException:
            pass
    thread = await principia(client)
    if thread is None:
        return None
    embed, view = list_message(guild)
    msg = await thread.send(embed=embed, view=view,
                            allowed_mentions=discord.AllowedMentions.none())
    state.update(channel_id=msg.channel.id, message_id=msg.id)
    _save(state)
    return msg


async def refresh_list(client: discord.Client, guild: discord.Guild) -> None:
    from cogs.util import get_thread
    state = _state()
    ch = await get_thread(client, state.get("channel_id"))
    if ch is None or not state.get("message_id"):
        return
    embed, view = list_message(guild)
    try:
        await ch.get_partial_message(state["message_id"]).edit(embed=embed, view=view)
    except discord.HTTPException as e:
        log.warning("Список чистки не обновлён: %s", e)


def card(member: discord.Member, last: int) -> tuple[discord.Embed, discord.ui.View]:
    reminded = _state().get("reminded", {}).get(str(member.id))
    e = discord.Embed(description=f"**{member.mention}**\nПоследняя активность: "
                                  f"{f'<t:{last}:R>' if last else 'нет данных'}"
                                  + (f"\n📨 Напоминали <t:{reminded}:R>" if reminded else ""),
                      color=discord.Color.dark_orange())
    view = discord.ui.View(timeout=None)
    view.add_item(PurgeAct(member.id, "remind"))
    view.add_item(PurgeAct(member.id, "demote"))
    return e, view


class PurgePick(discord.ui.DynamicItem[discord.ui.Select], template=r"purge:pick"):
    def __init__(self, options: list[discord.SelectOption] | None = None) -> None:
        super().__init__(discord.ui.Select(custom_id="purge:pick", placeholder="Выберите бойца…",
                                           options=options or [discord.SelectOption(label="—", value="0")]))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        from cogs.registration import is_reviewer
        if not is_reviewer(interaction.user):
            await interaction.response.send_message("Только для Сената.", ephemeral=True)
            return
        uid = int((interaction.data.get("values") or ["0"])[0])
        member = interaction.guild.get_member(uid)
        if member is None:
            await interaction.response.send_message("Боец уже покинул сервер.", ephemeral=True)
            await refresh_list(interaction.client, interaction.guild)
            return
        from cogs.reports import last_activity
        embed, view = card(member, last_activity().get(uid, 0))
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True, delete_after=300)


ACTS = {"remind": ("Напомнить", "📨", discord.ButtonStyle.primary),
        "demote": ("Разжаловать", "🪓", discord.ButtonStyle.danger),
        "confirm": ("Да, разжаловать в плебеи", "🪓", discord.ButtonStyle.danger)}


class PurgeAct(discord.ui.DynamicItem[discord.ui.Button], template=r"purge:(?P<uid>[0-9]+):(?P<act>[a-z]+)"):
    def __init__(self, uid: int, act: str) -> None:
        label, emoji, style = ACTS.get(act, ACTS["remind"])
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"purge:{uid}:{act}"))
        self.uid, self.act = uid, act

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["uid"]), match["act"])

    async def callback(self, interaction: discord.Interaction) -> None:
        from cogs.registration import is_reviewer
        if not is_reviewer(interaction.user):
            await interaction.response.send_message("Только для Сената.", ephemeral=True)
            return
        member = interaction.guild.get_member(self.uid)
        if member is None:
            await interaction.response.edit_message(content="Боец уже покинул сервер.", embed=None, view=None)
            return
        if self.act == "remind":
            await remind(interaction, member)
        elif self.act == "demote":
            view = discord.ui.View(timeout=None)
            view.add_item(PurgeAct(member.id, "confirm"))
            await interaction.response.edit_message(
                content=f"Разжаловать {member.mention} в плебеи? Все роли и звания будут сняты.", view=view)
        elif self.act == "confirm":
            await demote(interaction, member)


async def remind(interaction: discord.Interaction, member: discord.Member) -> None:
    text = (f"🏛️ **Ave, {member.display_name}!**\n"
            f"Легион давно не слышал тебя — больше {PURGE_DAYS} дней тишины. "
            f"Отзовись в чате сервера «{member.guild.name}» или возьми брейквар, если ты в отпуске.\n"
            "Иначе Сенат может разжаловать тебя в плебеи.")
    try:
        await member.send(text)
        result = f"📨 Напоминание отправлено {member.mention}."
    except discord.HTTPException:
        result = f"⚠️ У {member.mention} закрыты ЛС — напоминание не доставлено."
    state = _state()
    state.setdefault("reminded", {})[str(member.id)] = int(time.time())
    _save(state)
    await interaction.response.edit_message(content=result, embed=None, view=None)
    await refresh_list(interaction.client, interaction.guild)


async def demote(interaction: discord.Interaction, member: discord.Member) -> None:
    guild = interaction.guild
    pleb = guild.get_role(config.NEWCOMER_ROLE_ID or 0)
    top = guild.me.top_role
    old = [r for r in member.roles if not r.is_default() and not r.managed and r < top and r != pleb]
    reason = f"Разжалован за неактивность: {interaction.user}"
    try:
        if old:
            await member.remove_roles(*old, reason=reason)
        if pleb is not None and pleb not in member.roles:
            await member.add_roles(pleb, reason=reason)
    except discord.HTTPException as e:
        await interaction.response.edit_message(content=f"⚠️ Не вышло: {e}"[:1900], view=None)
        return
    state = _state()
    state.get("reminded", {}).pop(str(member.id), None)
    _save(state)
    await interaction.response.edit_message(content=f"🪓 {member.mention} разжалован в плебеи.", embed=None, view=None)
    roles = ", ".join(r.mention for r in old) or "—"
    try:
        await interaction.channel.send(
            f"🪓 {member.mention} разжалован в плебеи за неактивность — {interaction.user.mention}.\nСнято: {roles}",
            allowed_mentions=discord.AllowedMentions.none())
    except (discord.HTTPException, AttributeError):
        pass
    try:
        await member.send(f"🏛️ Ты разжалован в плебеи Легиона «{guild.name}» за долгую неактивность. "
                          "Чтобы вернуться в строй — подай заявку в Регистратуме.")
    except discord.HTTPException:
        pass
    await refresh_list(interaction.client, guild)


class Purge(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.weekly.start()

    async def cog_unload(self) -> None:
        self.weekly.cancel()

    @tasks.loop(minutes=10)
    async def weekly(self) -> None:
        from cogs.operations import local_tz
        now = datetime.now(local_tz())
        if now.weekday() != 0 or now.hour < 10:  # понедельник, с 10:00
            return
        week = now.strftime("%G-%V")
        if _state().get("week") == week:
            return
        guild = self.bot.get_guild(config.GUILD_ID)
        if guild is None:
            return
        try:
            if await post_list(self.bot, guild):
                state = _state()
                state["week"] = week
                _save(state)
                log.info("Список чистки отправлен в Принципию")
        except discord.HTTPException as e:
            log.error("Список чистки не отправлен: %s", e)

    @weekly.before_loop
    async def before_weekly(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(name="неактивные", description=f"Молчат {PURGE_DAYS}+ дней — список в Принципию")
    async def inactive(self, interaction: discord.Interaction) -> None:
        from cogs.registration import is_reviewer
        if not isinstance(interaction.user, discord.Member) or not is_reviewer(interaction.user):
            await interaction.response.send_message("Только для Сената.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        msg = await post_list(self.bot, interaction.guild)
        await interaction.followup.send(f"🧹 Список в Принципии: {msg.jump_url}" if msg else
                                        "⚠️ Не нашёл ветку «Принципия».", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    bot.add_dynamic_items(PurgePick, PurgeAct)
    await bot.add_cog(Purge(bot))
