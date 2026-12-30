"""Панель объявлений — всегда последним сообщением канала «Консулат» (как в «объявлениях» сервера SPQR).

Сверху «Ближайшие планы» (открытые операции и сборы на добычу этого канала), под ними меню «Объявить…».
Кто-то написал в канал — панель через несколько секунд опускается вниз, без звука. Планы изменились —
правится на месте. При запуске не трогаем, если панель стоит последней и ничего не поменялось.
Состояние — data/plans.json: {"channel", "msg", "sign"}.
Закрытая ветка «Панель Консулата» (cogs/panels.py) остаётся: там ещё выборы и пересоздание веток.
"""
import asyncio
import json
import logging
import time

import discord
from discord.ext import commands, tasks

import config

log = logging.getLogger("plans")
STATE_FILE = config.DATA_DIR / "plans.json"
MENU_ID = "cons:pub"   # не "cons:menu": по нему cogs/panels.py ищет и удаляет старые панели в канале
FOLLOW_DELAY = 8
MAX_TEXT = 3300        # с запасом до предела карточки (4096)


def _load() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state), encoding="utf-8")


# ---------- карточка ----------

def person_link(m) -> str:
    """Ник-ссылка на профиль: тег <@id> в карточке телефон показывает цифрами, если человек ещё не загружен."""
    nick = " ".join(m.display_name.split()).replace("://", ":/ /").replace("[", "［").replace("]", "］") or m.name
    for ch in "\\*_~`|":
        nick = nick.replace(ch, "\\" + ch)
    return f"[{nick}](https://discord.com/users/{m.id})"


def upcoming(channel) -> list[tuple]:
    """[(начало, что, где, кто ведёт, ссылка)] по времени начала — только объявленное в этом канале."""
    from cogs import industry, operations
    rows = []
    for o in operations.db.open_ops() if operations.db else []:
        if o["channel_id"] == channel.id:
            rows.append((o["starts_at"], o["title"], o["place"], o["creator_id"], o["message_id"]))
    for g in industry.db.gat_open() if industry.db else []:
        if g["channel_id"] == channel.id:
            rows.append((g["starts_at"], f"Сбор на добычу: {g['what']}", g["place"], g["author_id"], g["message_id"]))
    return [(at, what, place, who, f"https://discord.com/channels/{config.GUILD_ID}/{channel.id}/{mid}")
            for at, what, place, who, mid in sorted(rows, key=lambda r: r[0])]


def plans_embed(channel) -> discord.Embed:
    now, blocks, items = time.time(), [], upcoming(channel)
    for at, what, place, who, link in items:
        name = " ".join(what.split())[:90].replace("[", "［").replace("]", "］")
        member = channel.guild.get_member(who)
        block = (f"**[{name}]({link})**\n"
                 + ("Идёт сейчас, началось " if at <= now else f"<t:{at}:f> · ") + f"<t:{at}:R>"
                 + (f"\nГде: {' '.join(place.split())}" if place else "")
                 + (f"\nВедёт: {person_link(member)}" if member else ""))
        if sum(len(b) + 2 for b in blocks) + len(block) > MAX_TEXT:
            break
        blocks.append(block)
    if len(items) > len(blocks):
        blocks.append(f"И ещё {len(items) - len(blocks)} — выше в канале.")
    e = discord.Embed(title="📅 Ближайшие планы", color=discord.Color.dark_red(),
                      description="\n\n".join(blocks) or "Пока ничего не назначено.")
    e.set_footer(text="Объявить операцию, сбор, голосование или эдикт — в меню ниже: Принцепс, Сенат, Консулы и Легаты")
    return e


def sign(embed: discord.Embed) -> str:
    """Отпечаток панели. Поменялись пункты меню — поднять номер в конце."""
    return f"{embed.title}|{embed.description}|{embed.footer.text}|меню 1"


# ---------- панель ----------

_lock = asyncio.Lock()


def _channel(client):
    return client.get_channel(config.CONSULATE_CHANNEL_ID or 0)


async def repost(client) -> None:
    """Поставить панель вниз канала: новая — без звука, старая удаляется."""
    from cogs.compact import announce_panel
    channel = _channel(client)
    if channel is None:
        return
    async with _lock:   # иначе две панели разом
        old, embed = _load(), plans_embed(channel)
        msg = await channel.send(embed=embed, view=announce_panel()(), silent=True)
        _save({"channel": channel.id, "msg": msg.id, "sign": sign(embed)})
        if old.get("msg") and old.get("channel") == channel.id:
            try:
                await channel.get_partial_message(old["msg"]).delete()
            except discord.NotFound:
                pass


async def refresh(client) -> None:
    """Планы изменились — поправить панель на месте, без нового сообщения."""
    from cogs.compact import announce_panel
    channel = _channel(client)
    if channel is None:
        return
    async with _lock:
        state, embed = _load(), plans_embed(channel)
        if not state.get("msg") or state.get("channel") != channel.id or state.get("sign") == sign(embed):
            return
        try:
            await channel.get_partial_message(state["msg"]).edit(embed=embed, view=announce_panel()())
        except discord.NotFound:
            pass   # удалили вручную — вернётся со следующим постом или запуском
        _save({**state, "sign": sign(embed)})


class Plans(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.placed = False
        self.waiting = False
        self.jobs: set[asyncio.Task] = set()

    async def cog_load(self) -> None:
        self.ticker.start()

    async def cog_unload(self) -> None:
        self.ticker.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Панели ещё нет или под ней писали, пока бот был выключен, — поставить вниз."""
        channel = _channel(self.bot)
        if self.placed or channel is None:
            return
        self.placed = True
        state = _load()
        if state.get("channel") == channel.id and state.get("msg") == channel.last_message_id:
            return
        try:
            await repost(self.bot)
        except discord.HTTPException as e:
            log.warning("Панель объявлений: %s", e)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.channel.id != (config.CONSULATE_CHANNEL_ID or 0):
            return
        if message.flags.ephemeral or message.is_system():   # системные уборщик удалит сам
            return
        if message.author.id == self.bot.user.id and any(
                getattr(c, "custom_id", None) == MENU_ID
                for row in message.components for c in getattr(row, "children", [])):
            return   # это сама панель
        if self.waiting:
            return
        self.waiting = True
        job = asyncio.create_task(self._follow())
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)

    async def _follow(self) -> None:
        """Несколько сообщений подряд — панель опускается один раз."""
        try:
            await asyncio.sleep(FOLLOW_DELAY)
        finally:
            self.waiting = False
        try:
            await repost(self.bot)
        except discord.HTTPException as e:
            log.warning("Панель объявлений: %s", e)

    @tasks.loop(minutes=1)
    async def ticker(self) -> None:
        try:
            await refresh(self.bot)
        except Exception:
            log.exception("Ближайшие планы")

    @ticker.before_loop
    async def before_ticker(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Plans(bot))
