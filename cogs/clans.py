"""Ветка «🌍 Кланы Колонии» в канале «колония»: ссылки на Discord-серверы кланов.

Сверху — закреплённая таблица со всеми кланами (название-ссылка, участники, описание) и кнопки управления.
Ниже — по сообщению на каждый клан: карточка с шапкой (баннер сервера) и приглашением, по которому Discord
рисует кнопку «Присоединиться». Пока ветка в разработке — видят Принцепс и Сенат (они же управляют).
Хранение — data/clans.json.
"""
import json
import logging
import re
import time
from typing import Optional

import discord
from discord.ext import commands

import config
from cogs.util import has_any, is_admin

log = logging.getLogger("clans")
FILE = config.DATA_DIR / "clans.json"
INVITE_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/([A-Za-z0-9-]+)")


def load() -> list[dict]:
    try:
        return json.loads(FILE.read_text(encoding="utf-8")).get("clans", [])
    except (OSError, ValueError):
        return []


def save(clans: list[dict]) -> None:
    FILE.parent.mkdir(exist_ok=True)
    FILE.write_text(json.dumps({"clans": clans}, ensure_ascii=False, indent=1), encoding="utf-8")


def can_manage(member) -> bool:
    return is_admin(member) or has_any(member, {config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID} - {0, None})


def table_embed() -> discord.Embed:
    clans = load()
    lines = []
    for i, c in enumerate(clans, 1):
        members = f" · 👥 {c['members']}" if c.get("members") else ""
        desc = f"\n  ↳ {c['desc']}" if c.get("desc") else ""
        lines.append(f"**{i}.** [{c['name']}]({c['invite']}){members}{desc}")
    e = discord.Embed(title="🌍 Кланы Колонии", color=discord.Color.dark_green(),
                      description="\n".join(lines) or "Кланов пока нет — нажмите «➕ Добавить клан».")
    e.set_footer(text=f"Кланов: {len(clans)} · нажмите на название — откроется приглашение · ниже карточки кланов")
    return e


def clan_embed(c: dict) -> discord.Embed:
    e = discord.Embed(title=f"🛡️ {c['name']}", url=c["invite"], color=discord.Color.dark_green(),
                      description=c.get("desc") or None)
    if c.get("members"):
        e.add_field(name="Участников", value=f"👥 {c['members']}")
    if c.get("icon"):
        e.set_thumbnail(url=c["icon"])
    if c.get("banner"):
        e.set_image(url=c["banner"])  # «шапка» сервера
    return e


async def invite_info(client: discord.Client, link: str) -> Optional[dict]:
    """Проверить приглашение и взять с сервера название, иконку, баннер и число участников."""
    m = INVITE_RE.search(link.strip())
    if not m:
        return None
    try:
        inv = await client.fetch_invite(m.group(1), with_counts=True)
    except discord.HTTPException:
        return None
    g = inv.guild
    banner = getattr(g, "banner", None) or getattr(g, "splash", None)
    return {"invite": f"https://discord.gg/{m.group(1)}", "guild_name": getattr(g, "name", None),
            "icon": str(g.icon.url) if getattr(g, "icon", None) else None,
            "banner": str(banner.url) if banner else None,
            "members": inv.approximate_member_count}


async def refresh(client: discord.Client) -> Optional[discord.Thread]:
    from cogs.panels import ensure
    return await ensure(client, "clans")


class AddClanModal(discord.ui.Modal, title="Добавить клан"):
    link = discord.ui.TextInput(label="Ссылка-приглашение", max_length=100, placeholder="https://discord.gg/…")
    name = discord.ui.TextInput(label="Название клана (пусто — как у сервера)", max_length=60, required=False)
    desc = discord.ui.TextInput(label="Описание", style=discord.TextStyle.paragraph, max_length=300, required=False,
                                placeholder="Танкисты, логистика, морской клан…")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        info = await invite_info(interaction.client, self.link.value)
        if info is None:
            await interaction.followup.send("⚠️ Ссылка не работает: проверьте, что приглашение бессрочное и не истекло.",
                                            ephemeral=True)
            return
        clans = load()
        if any(c["invite"] == info["invite"] for c in clans):
            await interaction.followup.send("Этот клан уже в списке.", ephemeral=True)
            return
        clan = {"id": max([c["id"] for c in clans], default=0) + 1,
                "name": self.name.value.strip() or info["guild_name"] or "Клан",
                "desc": self.desc.value.strip(), "added_by": interaction.user.id, "added_at": int(time.time()), **info}
        thread = await refresh(interaction.client)
        if thread is not None:
            try:  # карточка клана: шапка + приглашение (Discord покажет кнопку «Присоединиться»)
                msg = await thread.send(content=clan["invite"])  # только карточка Discord с «Перейти на сервер»
                clan["msg"] = msg.id
            except discord.HTTPException as e:
                log.warning("Карточка клана не отправлена: %s", e)
        clans.append(clan)
        save(clans)
        await refresh(interaction.client)
        await interaction.followup.send(f"✅ Клан «{clan['name']}» добавлен.", ephemeral=True)


class RemoveClanModal(discord.ui.Modal, title="Удалить клан"):
    def __init__(self) -> None:
        super().__init__()
        self.pick = discord.ui.Select(placeholder="Какой клан…", options=[
            discord.SelectOption(label=c["name"][:100], value=str(c["id"])) for c in load()[:25]])
        self.add_item(discord.ui.Label(text="Клан", component=self.pick))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cid = int(self.pick.values[0]) if self.pick.values else 0
        clans = load()
        clan = next((c for c in clans if c["id"] == cid), None)
        if clan is None:
            await interaction.response.send_message("Клан не найден.", ephemeral=True)
            return
        await interaction.response.send_message(f"🗑️ Клан «{clan['name']}» удалён.", ephemeral=True)
        save([c for c in clans if c["id"] != cid])
        thread = await refresh(interaction.client)
        if thread is not None and clan.get("msg"):
            try:
                await thread.get_partial_message(clan["msg"]).delete()
            except discord.HTTPException:
                pass


class ClansPanel(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if can_manage(interaction.user):
            return True
        await interaction.response.send_message("⛔ Кланами управляют Принцепс и Сенат.", ephemeral=True)
        return False

    @discord.ui.button(label="Добавить клан", emoji="➕", style=discord.ButtonStyle.success, custom_id="clans:add")
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(AddClanModal())

    @discord.ui.button(label="Удалить клан", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="clans:del")
    async def remove(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not load():
            await interaction.response.send_message("Кланов пока нет.", ephemeral=True)
            return
        await interaction.response.send_modal(RemoveClanModal())

    @discord.ui.button(label="Обновить", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="clans:sync")
    async def sync(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """Заново спросить у Discord число участников, иконки и шапки; карточки — обновить."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        clans = load()
        thread = await refresh(interaction.client)
        broken = []
        for c in clans:
            info = await invite_info(interaction.client, c["invite"])
            if info is None:
                broken.append(c["name"])
                continue
            c.update({k: v for k, v in info.items() if k != "invite"})
            if thread is not None and c.get("msg"):
                try:
                    await thread.get_partial_message(c["msg"]).edit(content=c["invite"], embed=None)
                except discord.NotFound:
                    c.pop("msg", None)
                except discord.HTTPException:
                    pass
        save(clans)
        await refresh(interaction.client)
        await interaction.followup.send("🔄 Обновлено." + (f"\n⚠️ Не работают ссылки: {', '.join(broken)}" if broken else ""),
                                        ephemeral=True)


class Clans(commands.Cog):
    """Ветку создаёт и держит panels.Panels (ключ "clans"). Здесь — разовая чистка старых карточек."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.done = False

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Карточки кланов: только приглашение (карточка Discord с кнопкой), без нашей вставки — один раз."""
        if self.done:
            return
        self.done = True
        flag = config.DATA_DIR / "clans_cards_v2"
        if flag.exists() or not load():
            return
        from cogs.panels import _get
        from cogs.util import get_thread
        thread = await get_thread(self.bot, _get("clans").get("thread"))
        if thread is None:
            return
        for c in load():
            if c.get("msg"):
                try:
                    await thread.get_partial_message(c["msg"]).edit(content=c["invite"], embed=None)
                except discord.HTTPException:
                    pass
        flag.write_text("1", encoding="utf-8")


async def setup(bot: commands.Bot) -> None:
    bot.add_view(ClansPanel())
    await bot.add_cog(Clans(bot))
