"""Закрытые ветки с панелями управления: «🏛️ Панель Консулата», «🏛️ Панель Сената».

Ветка — приватная, в неё зовут пингом нужные роли (пинг остаётся, иначе ветка пропадает из списка).
Всё, что публикуют из ветки (голосования, эдикты, представления, поручения), уходит в сам канал.
Состояние — data/panels.json: {ключ: {"thread", "msg", "pinged", "ping", "cleaned"}}.
Новых людей в ветку не добавляем по одному (Discord пишет неудаляемое «добавляет … к ветке»),
а перепинговываем роли: старый пинг удаляется, в ветке всегда один.
"""
import asyncio
import json
import logging
from typing import Optional

import discord
from discord.ext import commands, tasks

import config

log = logging.getLogger("panels")
STATE_FILE = config.DATA_DIR / "panels.json"
_locks: dict[str, asyncio.Lock] = {}


def _spec(key: str, client: Optional[discord.Client] = None) -> dict:
    """Что за панель: канал, название ветки, содержимое, кого звать, по каким кнопкам узнать старую панель."""
    if key == "consulate":
        from cogs.compact import consulate_panel
        from cogs.consulate import panel_embed
        ids = [config.PRINCEPS_ROLE_ID, config.CONSUL_ROLE_ID, config.SENATE_ROLE_ID, config.LEGATE_ROLE_ID]
        return {"channel": config.CONSULATE_CHANNEL_ID, "name": "🏛️ Панель Консулата", "title": "Консулата",
                "embed": panel_embed, "view": lambda: consulate_panel()(), "roles": ids,
                "old": {"cons:menu", "cons:poll", "cons:op"}}
    if key == "senate":
        from cogs.compact import senate_panel
        from cogs.senate import panel_embed
        ids = [config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID, config.CONSUL_ROLE_ID]  # от Консула и выше
        return {"channel": config.SENATE_CHANNEL_ID, "name": "🏛️ Панель Сената", "title": "Сената",
                "embed": panel_embed, "view": lambda: senate_panel()(), "roles": ids,
                "old": {"sen:menu", "sen:dossier", "sen:blacklist"}}
    if key == "damage":  # пока видят только старшие: Принцепс, Сенат, Консулы, Легаты
        from cogs.damage import DamagePanel, mode_embed
        ids = [config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID, config.CONSUL_ROLE_ID, config.LEGATE_ROLE_ID]
        return {"channel": legion_channel_id(client), "name": "💥 Калькулятор урона", "title": "калькулятора урона",
                "embed": mode_embed, "view": DamagePanel, "roles": ids, "old": set()}
    if key == "clans":  # в разработке: видят только Принцепс и Сенат
        from cogs.clans import ClansPanel, table_embed
        ids = [config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID]
        return {"channel": channel_by_name(client, "колони"), "name": "🌍 Кланы и коалиции", "title": "кланов и коалиций",
                "embed": table_embed, "view": ClansPanel, "roles": ids, "old": set()}
    raise KeyError(key)


def channel_by_name(client: Optional[discord.Client], part: str) -> int:
    guild = client.get_guild(config.GUILD_ID) if client else None
    if guild is not None:
        for c in guild.text_channels:
            if part in c.name.casefold():
                return c.id
    return 0


def legion_channel_id(client: Optional[discord.Client]) -> int:
    """Канал Легиона (по названию «легион»), иначе чат Легиона."""
    guild = client.get_guild(config.GUILD_ID) if client else None
    if guild is not None:
        for c in guild.text_channels:
            if "легион" in c.name.casefold():
                return c.id
    return config.LEGION_CHAT_CHANNEL_ID or 0


def _all() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if "consulate" not in data:  # перенос со старого файла
        try:
            data["consulate"] = json.loads((config.DATA_DIR / "consulate_panel.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return data


def _get(key: str) -> dict:
    return dict(_all().get(key) or {})


def _put(key: str, state: dict) -> None:
    data = _all()
    data[key] = state
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(data), encoding="utf-8")


def panel_thread_ids() -> set[int]:
    return {s.get("thread") for s in _all().values() if isinstance(s, dict) and s.get("thread")}


def out_channel(channel):
    """Из ветки панели публикуем в сам канал."""
    if isinstance(channel, discord.Thread) and channel.id in panel_thread_ids():
        return channel.parent or channel
    return channel


KEYS = ("consulate", "senate", "damage", "clans")


def allowed(key: str, member) -> bool:
    """Кто должен быть в закрытой ветке панели: обладатели её ролей (Легаты — и по названию роли)."""
    if getattr(member, "bot", False) or not hasattr(member, "roles"):
        return False
    roles = _spec(key)["roles"]
    if any(r.id in roles for r in member.roles if r.id):
        return True
    if config.LEGATE_ROLE_ID in roles or (not config.LEGATE_ROLE_ID and key in ("consulate", "damage")):
        from cogs.consulate import is_legate
        return is_legate(member)
    return False


SEEN_FILE = config.DATA_DIR / "panel_members.json"   # кого бот уже добавлял в ветки панелей
REMOVE_DELAY = 15 * 60                               # роль сняли — убираем из ветки через 15 минут


def _seen() -> dict:
    try:
        return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _mark(key: str, uids, on: bool = True) -> None:
    data = _seen()
    cur = set(data.get(key, []))
    cur = cur | set(uids) if on else cur - set(uids)
    data[key] = sorted(cur)
    try:
        SEEN_FILE.write_text(json.dumps(data), encoding="utf-8")
    except OSError as e:
        log.warning("Список участников панелей: %s", e)


async def sync_members(client: discord.Client, key: str) -> tuple[int, int]:
    """Новых обладателей ролей — в ветку (по одному разу: кто сам вышел, того не возвращаем),
    лишившихся роли — из ветки (администраторов не трогаем).
    «Добавляет/удаляет … к ветке» Discord удалить не даёт, поэтому лишних движений не делаем."""
    from cogs.util import get_thread, is_admin
    thread = await get_thread(client, _get(key).get("thread"))
    guild = getattr(thread, "guild", None)
    if thread is None or guild is None or getattr(thread, "type", None) != discord.ChannelType.private_thread:
        return 0, 0
    inside = {m.id for m in await thread.fetch_members()}
    seen = set(_seen().get(key, []))
    _mark(key, inside)
    added = removed = 0
    new = [m.id for m in guild.members if m.id not in inside and m.id not in seen and allowed(key, m)]
    if new:  # новичков не добавляем по одному — один перепинг ролей
        _mark(key, new)
        await reping_panel(client, key, delay=0)
        added = len(new)
    for uid in inside:
        member = guild.get_member(uid)
        if member is not None and not member.bot and not is_admin(member) and not allowed(key, member):
            try:
                await thread.remove_user(member)
                _mark(key, [uid], on=False)
                removed += 1
            except discord.HTTPException:
                pass
    return added, removed


async def remove_later(client: discord.Client, key: str, member: discord.Member) -> None:
    """Сняли роль — ждём 15 минут: если вернули (переназначение ролей), никого не трогаем."""
    from cogs.util import get_thread, is_admin, in_thread
    await asyncio.sleep(REMOVE_DELAY)
    guild = getattr(member, "guild", None)
    fresh = guild.get_member(member.id) if guild is not None else None
    if fresh is None or allowed(key, fresh) or is_admin(fresh):
        return
    thread = await get_thread(client, _get(key).get("thread"))
    if thread is None or not await in_thread(thread, member.id):
        return
    try:
        await thread.remove_user(fresh)
        _mark(key, [member.id], on=False)
    except discord.HTTPException as e:
        log.warning("Ветка панели %s, %s: %s", key, member, e)


def mentions(key: str) -> str:
    return " ".join(f"<@&{i}>" for i in dict.fromkeys(_spec(key)["roles"]) if i)


def ping_text(key: str) -> str:
    return f"🏛️ {mentions(key)} — здесь панель {_spec(key)['title']}."


_reping_wait: set[str] = set()
REPING_DELAY = 5


async def reping_panel(client: discord.Client, key: str, delay: Optional[float] = None) -> None:
    """Добавить новичков — перепинговать роли ветки (через 5 с: несколько смен ролей — один пинг)."""
    if key in _reping_wait or not mentions(key):
        return
    _reping_wait.add(key)
    try:
        await asyncio.sleep(REPING_DELAY if delay is None else delay)
        from cogs.util import get_thread, reping
        thread = await get_thread(client, _get(key).get("thread"), unarchive=True)
        if thread is None:
            return
        state = _get(key)
        new = await reping(thread, ping_text(key), state.get("ping"))
        if new:
            state["ping"] = new
            state["pinged"] = 1
            _put(key, state)
    finally:
        _reping_wait.discard(key)


async def ensure(client: discord.Client, key: str, repost: bool = False) -> Optional[discord.Thread]:
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:  # одновременно — одна проверка (иначе две ветки)
        return await _ensure(client, key, repost)


def _is_old(m: discord.Message, bot_id: int, ids: set[str]) -> bool:
    have = {getattr(c, "custom_id", None) for row in m.components for c in getattr(row, "children", [])}
    return m.author.id == bot_id and bool(have & ids)


async def _drop_old(client: discord.Client, channel, spec: dict, keep_id: Optional[int]) -> None:
    threads = {t.id: t for t in getattr(channel, "threads", [])}
    try:
        for t in await channel.guild.active_threads():
            if t.parent_id == channel.id:
                threads[t.id] = t
    except (discord.HTTPException, AttributeError):
        pass
    for t in threads.values():
        if t.id != keep_id and t.name == spec["name"] and t.owner_id == client.user.id:
            try:
                await t.delete()
            except discord.HTTPException as e:
                log.warning("Лишняя ветка «%s» не удалена: %s", spec["name"], e)
    try:
        seen = {m.id: m for m in await channel.pins()}
        async for m in channel.history(limit=200):
            seen[m.id] = m
        for m in seen.values():
            if _is_old(m, client.user.id, spec["old"]):
                await m.delete()
    except discord.HTTPException as e:
        log.warning("Старая панель %s не удалена: %s", spec["title"], e)


async def _ensure(client: discord.Client, key: str, repost: bool) -> Optional[discord.Thread]:
    from cogs.janitor import edit_cached
    from cogs.util import get_thread, ping_briefly
    spec = _spec(key, client)
    channel = client.get_channel(spec["channel"] or 0)
    if channel is None:
        return None
    state = _get(key)
    thread = await get_thread(client, state.get("thread"), unarchive=True)
    if thread is not None and thread.name != spec["name"]:
        try:  # название поменялось — переименовать ветку
            await thread.edit(name=spec["name"])
        except discord.HTTPException:
            pass
    try:
        if thread is None:
            thread = await channel.create_thread(name=spec["name"], auto_archive_duration=10080,
                                                 type=discord.ChannelType.private_thread, invitable=False,
                                                 reason=f"Панель {spec['title']}")
            state = {"thread": thread.id}
        if state.get("msg") and not repost:
            try:
                await edit_cached(thread.get_partial_message(state["msg"]), embed=spec["embed"](), view=spec["view"]())
            except discord.NotFound:
                state.pop("msg", None)
        elif state.get("msg"):
            try:
                await thread.get_partial_message(state["msg"]).delete()
            except discord.HTTPException:
                pass
            state.pop("msg", None)
        if not state.get("msg"):
            msg = await thread.send(embed=spec["embed"](), view=spec["view"]())
            state["msg"] = msg.id
            try:
                await msg.pin(reason=f"Панель {spec['title']}")
            except discord.HTTPException:
                pass
        _put(key, state)
        if not state.get("pinged") and mentions(key):
            msg = await ping_briefly(thread, ping_text(key))
            if msg:
                state["pinged"] = 1
                state["ping"] = msg.id
                _put(key, state)
    except discord.HTTPException as e:
        log.warning("Ветка панели %s: %s", spec["title"], e)
        return thread
    if not state.get("cleaned") or repost:
        await _drop_old(client, channel, spec, thread.id if thread else None)
        state["cleaned"] = 1
        _put(key, state)
    return thread


class Panels(commands.Cog):
    """Раз в 6 часов (и при запуске): ветки панелей на месте, не в архиве (иначе пропадают из списка)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.keeper.start()

    async def cog_unload(self) -> None:
        self.keeper.cancel()

    @tasks.loop(hours=6)
    async def keeper(self) -> None:
        for key in KEYS:
            try:
                await ensure(self.bot, key)
                state = _get(key)
                if state.get("ping") and not state.get("pings_clean"):  # лишние старые пинги — убрать один раз
                    from cogs.util import drop_old_pings, get_thread
                    thread = await get_thread(self.bot, state.get("thread"))
                    if thread is not None:
                        await drop_old_pings(thread, ping_text(key), keep=state["ping"])
                        state["pings_clean"] = 1
                        _put(key, state)
                await sync_members(self.bot, key)
            except Exception:
                log.exception("Панель %s", key)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Выдали или сняли роль — сразу добавить в закрытые ветки панелей или убрать из них."""
        if {r.id for r in before.roles} == {r.id for r in after.roles}:
            return
        from cogs.util import get_thread, in_thread, is_admin
        for key in KEYS:
            was, now = allowed(key, before), allowed(key, after)
            if was == now:
                continue
            if not now:
                if not is_admin(after):
                    asyncio.create_task(remove_later(self.bot, key, after))
                continue
            thread = await get_thread(self.bot, _get(key).get("thread"))
            if thread is not None and not await in_thread(thread, after.id):
                _mark(key, [after.id])
                asyncio.create_task(reping_panel(self.bot, key))

    @keeper.before_loop
    async def before_keeper(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Panels(bot))
