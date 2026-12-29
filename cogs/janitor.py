"""Уборщик: чтобы в каналах не копился мусор.

0. Системные сообщения Discord (добавил/убрал из ветки, переименовал…) — через 5 секунд, кроме журналов.
1. Ответы «Только вы видите это сообщение» удаляются через 30 секунд
   (после каждого нажатия в окне — отсчёт заново; очередь переживает перезапуск).
2. Временные объявления в каналах (напоминания, «не явился», «MPF ждёт» и т. п.)
   ставятся в очередь через later() и удаляются в срок — очередь переживает перезапуск.
3. Закрытые карточки (доставленные/отменённые заказы, забранные MPF, снятые объекты,
   прошедшие сборы и операции) удаляются через CARD_KEEP после закрытия.
"""
import asyncio
import json
import logging
import time

import discord
from discord.ext import commands, tasks

import config

log = logging.getLogger("janitor")

QUEUE = config.DATA_DIR / "cleanup.json"
CARD_KEEP = 6 * 3600  # закрытая карточка висит ещё 6 часов

# (модуль, атрибут БД, таблица, условие «закрыта и пора удалять»)
CLOSED_CARDS = [
    ("cogs.prefecture", "db", "orders", "status IN ('delivered', 'cancelled') AND updated_at < :t"),
    ("cogs.prefecture", "mpf", "mpf_jobs", "status IN ('collected', 'cancelled') AND COALESCE(closed_at, 0) < :t"),
    ("cogs.industry", "db", "facilities", "status = 'removed'"),
    ("cogs.industry", "db", "gatherings", "status IN ('done', 'cancelled') AND starts_at < :t"),
    ("cogs.operations", "db", "operations", "status IN ('done', 'cancelled') AND starts_at < :t"),
]


# ---------- 1. скрытые ответы ----------
# Все сообщения «Только вы видите это сообщение» удаляются через EPHEMERAL_TTL.
# Очередь хранится в файле — удаление не теряется и после перезапуска бота
# (Discord позволяет удалить такое сообщение в течение 15 минут).

EPHEMERAL_TTL = 30          # скрытые ответы живут 30 секунд (после каждого нажатия — заново)
SYSTEM_TTL = 5              # системные сообщения Discord — 5 секунд
MODAL_TTL = 10 * 60         # пока открыто окно для ввода — сообщение под ним не трогаем
TOKEN_LIFE = 15 * 60 - 30
EPH_QUEUE = config.DATA_DIR / "ephemeral.json"
_eph: dict[str, list] = {}  # "токен|сообщение" → [app_id, token, message, когда удалить, когда истекает токен]
_eph_loaded = False


def _eph_load() -> None:
    global _eph, _eph_loaded
    if _eph_loaded:
        return
    _eph_loaded = True
    try:
        _eph = json.loads(EPH_QUEUE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _eph = {}


def _eph_save() -> None:
    try:
        EPH_QUEUE.parent.mkdir(parents=True, exist_ok=True)
        EPH_QUEUE.write_text(json.dumps(_eph), encoding="utf-8")
    except OSError:
        pass


def forget_later(interaction: discord.Interaction, message: str | int = "@original", ttl: int = 0,
                 message_id: int | None = None) -> None:
    """Поставить скрытое сообщение в очередь на удаление. Одно сообщение — одна запись
    (новое нажатие продлевает срок и обновляет токен)."""
    try:
        _eph_load()
        now = time.time()
        key = f"m{message_id}" if message_id else f"{interaction.token[-12:]}|{message}"
        _eph[key] = [
            interaction.application_id, interaction.token, message,
            now + (ttl or EPHEMERAL_TTL), now + TOKEN_LIFE]
        _eph_save()
    except Exception:
        pass


def track(interaction: discord.Interaction, message_id: int, ttl: int = 0) -> None:
    """Скрытое сообщение, посланное через followup: нажатия в нём продлевают срок, как у обычного ответа."""
    _eph.pop(f"{interaction.token[-12:]}|{message_id}", None)
    forget_later(interaction, message=message_id, ttl=ttl, message_id=message_id)


_orig_send = discord.InteractionResponse.send_message
_orig_edit = discord.InteractionResponse.edit_message
_orig_defer = discord.InteractionResponse.defer
_orig_modal = discord.InteractionResponse.send_modal
_orig_webhook_send = discord.Webhook.send


async def _send_message(self, *args, **kwargs):
    if "view" in kwargs and kwargs["view"] is None:
        kwargs.pop("view")  # discord.py падает на view=None — «без кнопок» значит просто не передавать
    result = await _orig_send(self, *args, **kwargs)
    if kwargs.get("ephemeral") and kwargs.get("delete_after") is None:
        forget_later(self._parent, message_id=getattr(result, "message_id", None))
    return result


async def _edit_message(self, *args, **kwargs):
    result = await _orig_edit(self, *args, **kwargs)
    message = getattr(self._parent, "message", None)
    if message is not None and message.flags.ephemeral:
        forget_later(self._parent, message_id=message.id)  # свежий токен — отсчёт заново
    return result


async def _send_modal(self, *args, **kwargs):
    result = await _orig_modal(self, *args, **kwargs)
    message = getattr(self._parent, "message", None)
    if message is not None and message.flags.ephemeral:
        forget_later(self._parent, ttl=MODAL_TTL, message_id=message.id)  # заполняет окно — не торопимся
    return result


async def _defer(self, *args, **kwargs):
    result = await _orig_defer(self, *args, **kwargs)
    if kwargs.get("ephemeral") and kwargs.get("thinking"):
        forget_later(self._parent)
    return result


async def _webhook_send(self, *args, **kwargs):
    if not kwargs.get("ephemeral"):
        return await _orig_webhook_send(self, *args, **kwargs)
    asked_wait = kwargs.get("wait", False)
    kwargs["wait"] = True
    msg = await _orig_webhook_send(self, *args, **kwargs)
    try:
        if self.token and msg is not None:
            _eph_load()
            now = time.time()
            _eph[f"{self.token[-12:]}|{msg.id}"] = [self.id, self.token, msg.id, now + EPHEMERAL_TTL, now + TOKEN_LIFE]
            _eph_save()
    except Exception:
        pass
    return msg if asked_wait else None


async def sweep_ephemeral(client: discord.Client) -> None:
    _eph_load()
    if not _eph:
        return
    now = time.time()
    changed = False
    for key, (app_id, token, message, due, expires) in list(_eph.items()):
        if now > expires:
            _eph.pop(key, None)  # токен истёк — Discord уже не даст удалить
            changed = True
            continue
        if now < due:
            continue
        try:
            await discord.Webhook.partial(app_id, token, client=client).delete_message(message)
        except discord.HTTPException:
            pass
        _eph.pop(key, None)
        changed = True
    if changed:
        _eph_save()


async def _report(interaction: discord.Interaction, error: Exception, where: str) -> None:
    """Вместо немой «Ошибки взаимодействия» — понятное сообщение и запись в консоль."""
    log.error("Ошибка в %s (%s): %r", where, interaction.user, error, exc_info=error)
    text = f"⚠️ Что-то пошло не так: `{type(error).__name__}: {str(error)[:150]}`\nПокажите это Принцепсу."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        pass


async def _view_error(self, interaction, error, item):
    await _report(interaction, error, f"кнопке/меню {getattr(item, 'custom_id', item)}")


async def _modal_error(self, interaction, error):
    await _report(interaction, error, f"окне «{self.title}»")


def install() -> None:
    discord.ui.View.on_error = _view_error
    discord.ui.Modal.on_error = _modal_error
    discord.InteractionResponse.send_message = _send_message
    discord.InteractionResponse.edit_message = _edit_message
    discord.InteractionResponse.defer = _defer
    discord.InteractionResponse.send_modal = _send_modal
    discord.Webhook.send = _webhook_send


# ---------- 2. временные объявления ----------

def _load() -> list[list[int]]:
    try:
        return json.loads(QUEUE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save(items: list[list[int]]) -> None:
    try:
        QUEUE.parent.mkdir(parents=True, exist_ok=True)
        QUEUE.write_text(json.dumps(items), encoding="utf-8")
    except OSError as e:
        log.warning("Очередь уборки не сохранена: %s", e)



# ---------- правка сообщения только если оно изменилось ----------
EDIT_CACHE = config.DATA_DIR / "edit_cache.json"
_edit_cache: dict | None = None


def _payload_hash(kwargs: dict) -> str:
    import hashlib
    def norm(v):
        if isinstance(v, discord.Embed):
            return v.to_dict()
        if isinstance(v, discord.ui.View):
            return v.to_components()
        if isinstance(v, (list, tuple)):
            return [norm(x) for x in v]
        if isinstance(v, discord.AllowedMentions):
            return None
        return v
    data = {k: norm(v) for k, v in sorted(kwargs.items())}
    return hashlib.sha1(json.dumps(data, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


async def edit_cached(message, **kwargs) -> bool:
    """Править сообщение, только если содержимое изменилось (меньше запросов к Discord, меньше «rate limited»).
    Только для сообщений, которые правятся ТОЛЬКО через эту функцию (списки, панели) — иначе кэш устареет.
    Возвращает True, если правка была отправлена."""
    global _edit_cache
    if _edit_cache is None:
        try:
            _edit_cache = json.loads(EDIT_CACHE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _edit_cache = {}
    channel = getattr(message, "channel", None)
    key = f"{getattr(channel, 'id', 0)}:{message.id}"
    digest = _payload_hash(kwargs)
    if _edit_cache.get(key) == digest:
        return False
    try:
        await message.edit(**kwargs)
    except discord.NotFound:
        _edit_cache.pop(key, None)
        raise
    _edit_cache[key] = digest
    if len(_edit_cache) > 2000:  # не разрастаться
        for k in list(_edit_cache)[:500]:
            _edit_cache.pop(k, None)
    try:
        EDIT_CACHE.parent.mkdir(exist_ok=True)
        EDIT_CACHE.write_text(json.dumps(_edit_cache), encoding="utf-8")
    except OSError:
        pass
    return True


def later(message: discord.Message | None, seconds: int) -> discord.Message | None:
    """Удалить сообщение в канале через seconds секунд (переживает перезапуск бота)."""
    if message is None:
        return None
    items = _load()
    items.append([message.channel.id, message.id, int(time.time()) + seconds])
    _save(items)
    return message


def later_channel(channel_id: int, seconds: int) -> None:
    """Удалить ветку/канал целиком через seconds секунд (переживает перезапуск)."""
    items = _load()
    items.append([channel_id, 0, int(time.time()) + seconds])
    _save(items)


async def archive_card(client: discord.Client, embed: discord.Embed, title: str) -> None:
    """Резервная копия карточки (заказа, склада) — в «Инвентариум»."""
    if not config.AUDIT_CHANNEL_ID:
        return
    channel = client.get_channel(config.AUDIT_CHANNEL_ID)
    if channel is None:
        return
    copy = discord.Embed.from_dict(embed.to_dict())
    copy.title = f"🗄️ {title} · {copy.title or ''}"[:256]
    copy.set_footer(text=f"Копия на {time.strftime('%d.%m.%Y %H:%M', time.gmtime(time.time() + config.TZ_OFFSET * 3600))}")
    try:
        await channel.send(embed=copy, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as e:
        log.warning("Копия карточки в Инвентариум не ушла: %s", e)


class Janitor(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Системные сообщения («добавил в ветку», «убрал из ветки», «переименовал», «закрепил»…)
        удаляются через 5 секунд — везде, кроме журналов."""
        if message.guild is None or not message.is_system():
            return
        channel = message.channel
        journals = {config.AUDIT_CHANNEL_ID, config.ARCHIVE_CHANNEL_ID} - {0, None}
        if channel.id in journals or getattr(channel, "parent_id", None) in journals:
            return

        async def drop() -> None:
            await asyncio.sleep(SYSTEM_TTL)
            try:
                await message.delete()
            except discord.HTTPException:
                pass
        asyncio.get_running_loop().create_task(drop())

    async def cog_load(self) -> None:
        self.sweep.start()
        self.cards.start()
        self.ephemeral.start()

    async def cog_unload(self) -> None:
        self.sweep.cancel()
        self.cards.cancel()
        self.ephemeral.cancel()

    @tasks.loop(minutes=1)
    async def sweep(self) -> None:
        items = _load()
        if not items:
            return
        now = time.time()
        keep = []
        for cid, mid, when in items:
            if when > now:
                keep.append([cid, mid, when])
                continue
            channel = self.bot.get_channel(cid)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(cid) if mid == 0 else None
                except discord.HTTPException:
                    channel = None
            if channel is None:
                continue
            try:
                if mid == 0:  # удалить ветку целиком
                    await channel.delete()
                else:
                    await channel.get_partial_message(mid).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                if when > now - 86400:  # временная ошибка — попробуем позже, но не дольше суток
                    keep.append([cid, mid, when])
            await asyncio.sleep(0.5)
        _save(keep)

    @tasks.loop(seconds=5)
    async def ephemeral(self) -> None:
        await sweep_ephemeral(self.bot)

    @tasks.loop(minutes=10)
    async def cards(self) -> None:
        import importlib
        t = int(time.time()) - CARD_KEEP
        for module, attr, table, where in CLOSED_CARDS:
            try:
                store = getattr(importlib.import_module(module), attr, None)
                if store is None:
                    continue
                rows = store.conn.execute(
                    f"SELECT id, channel_id, message_id FROM {table} "
                    f"WHERE message_id IS NOT NULL AND {where} LIMIT 50", {"t": t}).fetchall()
            except Exception as e:
                log.warning("Уборка %s: %s", table, e)
                continue
            for rid, cid, mid in rows:
                channel = self.bot.get_channel(cid) if cid else None
                if channel is not None:
                    try:
                        await channel.get_partial_message(mid).delete()
                    except discord.NotFound:
                        pass
                    except discord.HTTPException as e:
                        log.warning("Не удалось убрать карточку %s №%s: %s", table, rid, e)
                        continue
                    await asyncio.sleep(0.5)
                store.conn.execute(f"UPDATE {table} SET message_id = NULL WHERE id = ?", (rid,))
                store.conn.commit()

    @sweep.before_loop
    @cards.before_loop
    @ephemeral.before_loop
    async def _wait(self) -> None:
        await self.bot.wait_until_ready()


install()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Janitor(bot))
