"""Ветка «🌍 Кланы и коалиции» в канале «колония»: ссылки на Discord-серверы кланов.
Главный сервер фракции (The Colonial Sigil) всегда первый — и в таблице, и в карточках.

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
SIGIL_GUILD_ID = 1016647837745946625          # The Colonial Sigil — главный сервер Колонии
SIGIL_CODES = ("colonialsigil", "sigil", "thecolonialsigil", "colonial-sigil")
RU_GUILD_ID = 109778223776202752              # Foxhole Russian — всегда вторым
# Закреплённые серверы: место в списке (0 — первый), подпись, как искать приглашение, запасная ссылка
PINNED = {
    SIGIL_GUILD_ID: {"rank": 0, "name": "The Colonial Sigil",
                     "desc": "Главный сервер Колонии: кланы, помощь ветеранов, техи войны", "codes": SIGIL_CODES,
                     "fallback": "https://discord.com/servers/the-colonial-sigil-1016647837745946625"},
    RU_GUILD_ID: {"rank": 1, "name": "Foxhole Russian", "desc": "🇷🇺 Русскоязычное сообщество Foxhole",
                  "codes": ("foxhole-russian", "foxholerussian", "foxhole-ru", "fhru"),
                  "fallback": "https://discord.com/servers/foxhole-russian-109778223776202752"},
}
DISCOVERY_RE = re.compile(r"(?:discord\.com/servers/|discord\.gg/)([a-z0-9-]*?-?(\d{17,20}))(?![\d])", re.I)
INVITE_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/([A-Za-z0-9-]+)")


def load() -> list[dict]:
    """Кланы по порядку: главный сервер фракции — всегда первым."""
    try:
        clans = json.loads(FILE.read_text(encoding="utf-8")).get("clans", [])
    except (OSError, ValueError):
        return []
    return sorted(clans, key=rank)


def rank(c: dict) -> int:
    """Место в списке: Sigil — 0, Foxhole Russian — 1, остальные — дальше (в порядке добавления)."""
    if c.get("guild_id") in PINNED:
        return PINNED[c["guild_id"]]["rank"]
    return 0 if c.get("main") else 2


def save(clans: list[dict]) -> None:
    FILE.parent.mkdir(exist_ok=True)
    FILE.write_text(json.dumps({"clans": clans}, ensure_ascii=False, indent=1), encoding="utf-8")


def can_manage(member) -> bool:
    return is_admin(member) or has_any(member, {config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID} - {0, None})


def _line(c: dict, prefix: str) -> str:
    members = f" · 👥 {c['members']}" if c.get("members") else ""
    desc = f"\n  ↳ {c['desc']}" if c.get("desc") else ""
    return f"{prefix}[{c['name']}]({c['invite']}){members}{desc}"


def table_embed() -> discord.Embed:
    clans = load()
    main = [c for c in clans if rank(c) == 0]
    second = [c for c in clans if rank(c) == 1]
    rest = [c for c in clans if rank(c) >= 2]
    parts = []
    if main:
        parts.append("⭐ **Главный сервер фракции**\n" + "\n".join(_line(c, "") for c in main))
    if second:
        parts.append("\n".join(_line(c, "") for c in second))
    if rest:
        parts.append("🛡️ **Кланы и коалиции**\n" + "\n".join(_line(c, f"**{i}.** ") for i, c in enumerate(rest, 1)))
    e = discord.Embed(title="🌍 Кланы и коалиции", color=discord.Color.dark_green(),
                      description="\n\n".join(parts) or "Кланов пока нет — нажмите «➕ Добавить клан».")
    e.set_footer(text=f"Кланов: {len(rest)} · нажмите на название — откроется приглашение · ниже — карточки серверов")
    return e


async def invite_info(client: discord.Client, link: str) -> Optional[dict]:
    """Проверить приглашение и взять с сервера название, иконку, баннер и число участников."""
    m = INVITE_RE.search(link.strip())
    disc = DISCOVERY_RE.search(link.strip())
    if not m and not disc:
        return None
    inv = None
    if m:
        try:
            inv = await client.fetch_invite(m.group(1), with_counts=True)
        except discord.HTTPException:
            inv = None
    if inv is None:
        if disc:  # ссылка на страницу сервера в каталоге Discord — без проверки, по ID из ссылки
            return {"invite": f"https://discord.com/servers/{disc.group(1)}", "guild_name": None,
                    "guild_id": int(disc.group(2)), "icon": None, "banner": None, "members": None}
        return None
    g = inv.guild
    banner = getattr(g, "banner", None) or getattr(g, "splash", None)
    return {"invite": f"https://discord.gg/{m.group(1)}", "guild_name": getattr(g, "name", None),
            "guild_id": getattr(g, "id", None),
            "icon": str(g.icon.url) if getattr(g, "icon", None) else None,
            "banner": str(banner.url) if banner else None,
            "members": inv.approximate_member_count}


async def refresh(client: discord.Client) -> Optional[discord.Thread]:
    from cogs.panels import ensure
    return await ensure(client, "clans")


async def repost_cards(client: discord.Client) -> None:
    """Карточки заново по порядку (главный сервер — первым): старые удалить, новые отправить."""
    thread = await refresh(client)
    if thread is None:
        return
    clans = load()
    for c in clans:
        if c.get("msg"):
            try:
                await thread.get_partial_message(c["msg"]).delete()
            except discord.HTTPException:
                pass
            c.pop("msg", None)
    for c in clans:
        try:
            c["msg"] = (await thread.send(content=c["invite"])).id
        except discord.HTTPException as e:
            log.warning("Карточка клана не отправлена: %s", e)
    save(clans)


def _key(text: Optional[str]) -> str:
    return re.sub(r"[^\w]+", "", (text or "").casefold())


def find_same(clans: list[dict], info: dict, name: str = "") -> Optional[dict]:
    """Тот же сервер: по ID сервера, по ссылке или по названию (ссылки бывают временными и меняются)."""
    names = {_key(info.get("guild_name")), _key(name)} - {""}
    for c in clans:
        if info.get("guild_id") and c.get("guild_id") == info["guild_id"]:
            return c
        if c.get("invite") == info.get("invite") or names & ({_key(c.get("guild_name")), _key(c.get("name"))} - {""}):
            return c
    return None


async def dedupe(client: discord.Client) -> int:
    """Убрать повторы одного сервера (вставляли разными временными ссылками): оставить первый,
    ссылку взять самую свежую. Возвращает, сколько убрано."""
    clans = sorted(load(), key=lambda c: c.get("added_at", 0))
    keep: list[dict] = []
    extra: list[dict] = []
    for c in clans:
        same = find_same(keep, c, c.get("name", ""))
        if same is None:
            keep.append(c)
            continue
        before = same.get("invite")
        for k in ("invite", "members", "icon", "banner", "guild_name"):
            if c.get(k):
                same[k] = c[k]
        if c.get("guild_id") and not same.get("guild_id"):   # иначе закреплённый сервер «пропадает»
            same["guild_id"] = c["guild_id"]                 # и при каждом запуске добавляется заново
        if same.get("invite") != before:
            same["_changed"] = 1
        same["desc"] = same.get("desc") or c.get("desc", "")
        extra.append(c)
    if not extra:
        return 0
    save(keep)
    from cogs.panels import _get
    from cogs.util import get_thread
    thread = await get_thread(client, _get("clans").get("thread"))
    if thread is not None:
        for c in extra:
            if c.get("msg"):
                try:
                    await thread.get_partial_message(c["msg"]).delete()
                except discord.HTTPException:
                    pass
        for c in keep:   # правим только карточки, у которых сменилась ссылка
            if c.pop("_changed", None) and c.get("msg"):
                try:
                    await thread.get_partial_message(c["msg"]).edit(content=c["invite"], embed=None)
                except discord.HTTPException:
                    pass
        save(keep)
    await refresh(client)
    return len(extra)


async def ensure_pinned(client: discord.Client) -> bool:
    """Закреплённые серверы (Sigil, Foxhole Russian): нет в списке — найти приглашение (проверяем по ID сервера),
    иначе поставить ссылку на страницу сервера в каталоге Discord. Порядок карточек — по местам."""
    clans = load()
    have = {c.get("guild_id") for c in clans}
    added = False
    for gid, pin in PINNED.items():
        if gid in have or (pin["rank"] == 0 and any(c.get("main") for c in clans)):
            continue
        same = find_same(clans, {"guild_id": gid, "invite": pin["fallback"]}, pin["name"])
        if same is not None:   # уже есть (добавлен вручную, без ID сервера) — просто запомнить ID
            same["guild_id"] = gid
            save(clans)
            continue
        info = None
        for code in pin["codes"]:
            got = await invite_info(client, f"https://discord.gg/{code}")
            if got and got.get("guild_id") == gid:
                info = got
                break
        if info is None:
            info = {"invite": pin["fallback"], "guild_name": None, "guild_id": gid, "icon": None, "banner": None,
                    "members": None}
            log.info("%s: приглашение не найдено — поставлена ссылка на страницу сервера", pin["name"])
        clans.append({"id": max([c["id"] for c in clans], default=0) + 1, "name": pin["name"], "desc": pin["desc"],
                      "main": pin["rank"] == 0, "added_at": int(time.time()), **info})
        added = True
    if added:
        save(clans)
        await repost_cards(client)
    return added


ensure_sigil = ensure_pinned


class AddClanModal(discord.ui.Modal, title="Добавить клан"):
    link = discord.ui.TextInput(label="Ссылка-приглашение", max_length=100, placeholder="https://discord.gg/…")
    name = discord.ui.TextInput(label="Название клана (пусто — как у сервера)", max_length=60, required=False)
    desc = discord.ui.TextInput(label="Описание", style=discord.TextStyle.paragraph, max_length=300, required=False,
                                placeholder="Танкисты, логистика, морской клан…")

    def __init__(self) -> None:
        super().__init__()
        self.main = discord.ui.Select(required=False, options=[
            discord.SelectOption(label="Нет — обычный клан или коалиция", value="0", default=True),
            discord.SelectOption(label="Да — главный сервер фракции (всегда первым)", value="1", emoji="⭐")])
        self.add_item(discord.ui.Label(text="Главный сервер фракции?", component=self.main))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        info = await invite_info(interaction.client, self.link.value)
        if info is None:
            await interaction.followup.send("⚠️ Ссылка не работает: проверьте, что приглашение бессрочное и не истекло.",
                                            ephemeral=True)
            return
        clans = load()
        same = find_same(clans, info, self.name.value)
        if same is not None:  # сервер уже есть — не дублируем, только освежаем ссылку (временные меняются)
            same.update({k: v for k, v in info.items() if v is not None})
            if self.desc.value.strip():
                same["desc"] = self.desc.value.strip()
            save(clans)
            thread = await refresh(interaction.client)
            if thread is not None and same.get("msg"):
                try:
                    await thread.get_partial_message(same["msg"]).edit(content=same["invite"], embed=None)
                except discord.HTTPException:
                    pass
            await interaction.followup.send(f"«{same['name']}» уже в списке — ссылку обновил.", ephemeral=True)
            return
        pin = PINNED.get(info.get("guild_id"))
        main = (self.main.values or ["0"])[0] == "1" or info.get("guild_id") == SIGIL_GUILD_ID
        clan = {"id": max([c["id"] for c in clans], default=0) + 1,
                "name": self.name.value.strip() or info["guild_name"] or "Клан", "main": main,
                "desc": self.desc.value.strip(), "added_by": interaction.user.id, "added_at": int(time.time()), **info}
        if pin and not clan["desc"]:
            clan["desc"] = pin["desc"]
        if main or pin:  # закреплённые места — карточки перевыкладываются по порядку
            if main:
                for c in clans:
                    c.pop("main", None)
            clans = [c for c in clans if c.get("guild_id") != info.get("guild_id")]
            clans.insert(0, clan)
            save(clans)
            await repost_cards(interaction.client)
            await refresh(interaction.client)
            place = "первым" if rank(clan) == 0 else "вторым"
            await interaction.followup.send(f"⭐ «{clan['name']}» закреплён — стоит {place}.", ephemeral=True)
            return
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
        """Повторы серверов и закреплённые (Sigil, Foxhole Russian) — при запуске."""
        if self.done:
            return
        self.done = True
        try:
            await dedupe(self.bot)
            await ensure_pinned(self.bot)
        except Exception:
            log.exception("Кланы: повторы / закреплённые")
        # Старая разовая переделка карточек (правка каждой при запуске) убрана: карточки и так
        # отправляются в нужном виде, а правка десятков сообщений подряд упиралась в лимиты Discord.


async def setup(bot: commands.Bot) -> None:
    bot.add_view(ClansPanel())
    await bot.add_cog(Clans(bot))
