"""Новогоднее оформление сервера (Павел, 2026-12-28): праздничные значки разделов и снежинка перед названиями каналов.

Включается само через минуту после запуска и само снимается 14 января 2027 (END).
Разделы: «🏛️ ШТАБ» → «🎄 ШТАБ» (слова остаются, меняется только значок). Каналы: «📢объявления» → «❅📢объявления»,
голосовые — «❅ Трибуна». Ветки, права и порядок не трогаются.
Список составляется один раз, при первом запуске: каналы, созданные позже, бот не украшает.
Прежние названия — в data/newyear.json. Что переименовали вручную, бот больше не трогает.
"""
import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

import config

log = logging.getLogger("holiday")

END = datetime(2027, 1, 14, tzinfo=timezone(timedelta(hours=config.TZ_OFFSET)))
FLAKE = "❅"
ICONS = ("🎄", "❄️", "🎁", "⛄", "🎅", "🔔", "⭐")   # разделам по порядку сверху вниз
SYSTEM_ICON = "🧊"                                  # раздел «Система»
STATE_FILE = config.DATA_DIR / "newyear.json"      # {id: {"was", "now", "state": "todo"|"on"|"done"}}
RETRY = 6 * 3600                                   # после ошибки Discord — не чаще раза в 6 часов
PAUSE = 1                                          # секунд между переименованиями


def active() -> bool:
    return datetime.now(timezone.utc) < END


def load():
    """Список названий или None, если его ещё не составляли. Испорченный файл — ошибка, а не «пусто»:
    иначе новогодние названия записались бы как обычные."""
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def save(state: dict) -> None:
    STATE_FILE.parent.mkdir(exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


def category_name(name: str, icon: str) -> str:
    """Заменить значок в начале названия раздела; если значка нет — поставить."""
    i = 0
    while i < len(name) and (name[i].isspace() or ord(name[i]) >= 0x1F000 or 0x2190 <= ord(name[i]) <= 0x2BFF
                             or name[i] in "\ufe0f\u200d"):
        i += 1
    return f"{icon} {name[i:]}" if name[i:] else name


def plan(guild) -> dict:
    """Что и как переименовать: разделы и каналы в том порядке, в каком они стоят на сервере."""
    out, n = {}, 0
    for cat, channels in guild.by_category():
        if cat is not None:
            if "систем" in cat.name.casefold():
                icon = SYSTEM_ICON
            else:
                icon, n = ICONS[n % len(ICONS)], n + 1
            out[str(cat.id)] = {"was": cat.name, "now": category_name(cat.name, icon)}
        for ch in channels:
            if ch.name.startswith((FLAKE, "+", "➕")):   # «+ Создать канал» — по сути кнопка
                continue
            spaced = isinstance(ch, (discord.VoiceChannel, discord.StageChannel))
            out[str(ch.id)] = {"was": ch.name, "now": f"{FLAKE} {ch.name}" if spaced else f"{FLAKE}{ch.name}"}
    return {k: {**v, "state": "todo"} for k, v in out.items() if v["was"] != v["now"] and len(v["now"]) <= 100}


class Holiday(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.failed: dict[str, float] = {}   # id → когда не вышло

    async def cog_load(self) -> None:
        self.ticker.start()

    async def cog_unload(self) -> None:
        self.ticker.cancel()

    @tasks.loop(minutes=10)
    async def ticker(self) -> None:
        guild = self.bot.get_guild(config.GUILD_ID)
        if guild is None:
            return
        try:
            await self.run(guild)
        except Exception:
            log.exception("Новогоднее оформление")

    @ticker.before_loop
    async def _wait(self) -> None:
        await self.bot.wait_until_ready()
        await asyncio.sleep(60)   # сначала — обычные стартовые задачи

    async def run(self, guild) -> None:
        state = load()
        festive = active()
        if state is None:
            if not festive:
                return
            state = plan(guild)
            save(state)
        for cid, rec in state.items():
            if rec["state"] == "done" or (festive and rec["state"] == "on"):
                continue
            ch = guild.get_channel(int(cid))
            if ch is None:
                continue
            if festive:
                if ch.name == rec["was"]:
                    name = await self.rename(ch, rec["now"])
                    if name is None:
                        continue
                    rec.update(now=name, state="on")
                else:   # уже наше (бот перезапустили посреди работы) или переименовано вручную
                    rec["state"] = "on" if ch.name == rec["now"] else "done"
            else:
                if ch.name == rec["now"] and await self.rename(ch, rec["was"]) is None:
                    continue   # не вышло — повторим позже
                rec["state"] = "done"
            save(state)

    async def rename(self, ch, name: str):
        """→ название, которое в итоге поставил Discord, или None, если не вышло."""
        key = str(ch.id)
        if key in self.failed and time.monotonic() - self.failed[key] < RETRY:
            return None
        try:
            new = await ch.edit(name=name, reason="Новогоднее оформление")
        except discord.HTTPException as e:
            self.failed[key] = time.monotonic()
            log.warning("Не переименован «%s»: %s", ch.name, e)
            return None
        await asyncio.sleep(PAUSE)
        return new.name if new is not None else name


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Holiday(bot))
