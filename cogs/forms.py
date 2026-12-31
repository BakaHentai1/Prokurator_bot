"""Надёжные формы (перенесено из TRIBUNUS): ни одна всплывающая форма не теряет то, что человек написал.

Работает сразу для всех форм бота (discord.ui.Modal), самим формам ничего делать не нужно:
1. Получение формы подтверждается Discord сразу, до любой работы (Discord ждёт ответа 3 секунды).
   Не успели подтвердить — форма у человека остаётся открытой с текстом, а бот ничего не делает,
   поэтому повторная отправка не создаст второй заказ.
2. Открытая форма записывается в data/forms.db: перезапуск бота её не ломает.
3. Ошибка при обработке — человек получает свой текст и кнопку «Открыть форму снова», уже заполненную.
Пока бот выключен, принять форму некому: Discord покажет «Что-то пошло не так», но форма не закроется.

После подтверждения обычный ответ Discord уже потрачен, поэтому interaction.response.* внутри on_submit
здесь переводится в followup — код форм пишется как обычно.
"""
import asyncio
import importlib
import inspect
import json
import logging
import sqlite3
import time

import aiohttp
import discord
from discord import ui
from discord.ext import commands

import config
from cogs import janitor

log = logging.getLogger("forms")

KEEP = 3 * 86400        # сколько помнить открытую форму
TEXT_TTL = 14 * 60      # сообщение с сохранённым текстом: дольше Discord не даёт его удалить
WAIT_TEXT = "⏳ Принято, выполняю…"

_conn = sqlite3.connect(config.DATA_DIR / "forms.db")
_conn.execute("PRAGMA journal_mode=WAL")
_conn.execute("PRAGMA synchronous=NORMAL")
_conn.execute("CREATE TABLE IF NOT EXISTS forms (id TEXT PRIMARY KEY, form TEXT, args TEXT, fields TEXT, "
              "answers TEXT, used INTEGER NOT NULL DEFAULT 0, at INTEGER NOT NULL)")
_conn.commit()


# ---------- запись формы ----------

class Unsavable(Exception):
    """Аргумент формы нельзя записать (например, окно-меню, которое живёт только в памяти)."""


def pack(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, (list, tuple, set)):
        return [pack(x) for x in v]
    if isinstance(v, sqlite3.Row):
        v = dict(v)
    if isinstance(v, dict):
        return {"dict": [[pack(k), pack(x)] for k, x in v.items()]}
    if isinstance(v, (discord.Member, discord.User)):
        return {"user": v.id}
    if isinstance(v, (discord.Message, discord.PartialMessage)):
        return {"message": [v.channel.id, v.id]}
    if isinstance(v, discord.Embed):
        return {"embed": v.to_dict()}
    raise Unsavable(type(v).__name__)


async def unpack(v, interaction):
    if isinstance(v, list):
        return [await unpack(x, interaction) for x in v]
    if not isinstance(v, dict):
        return v
    (kind, data), = v.items()
    if kind == "dict":
        return {await unpack(k, interaction): await unpack(x, interaction) for k, x in data}
    if kind == "embed":
        return discord.Embed.from_dict(data)
    if kind == "user":
        if interaction.user.id == data:
            return interaction.user
        return interaction.guild.get_member(data) or await interaction.client.fetch_user(data)
    channel_id, message_id = data
    if interaction.message is not None and interaction.message.id == message_id:
        return interaction.message
    channel = interaction.client.get_channel(channel_id) or await interaction.client.fetch_channel(channel_id)
    return await channel.fetch_message(message_id)


def form_key(cls):
    """Имя формы в базе. Форме, созданной внутри функции, задать своё — form_key."""
    return getattr(cls, "form_key", None) or f"{cls.__module__}:{cls.__qualname__}"


def find_form(key):
    if ":" in key and "<locals>" not in key:
        module, name = key.split(":", 1)
        return getattr(importlib.import_module(module), name, None)
    stack = list(ui.Modal.__subclasses__())
    while stack:
        cls = stack.pop()
        if form_key(cls) == key:
            return cls
        stack.extend(cls.__subclasses__())
    return None


def fields(modal):
    """Поля формы: [(подпись, элемент)]."""
    out = []
    for child in modal.children:
        if isinstance(child, ui.Label):
            out.append((child.text, child.component))
        elif getattr(child, "custom_id", None):
            out.append((child.to_component_dict().get("label") or "", child))
    return out


def save(modal):
    """Записать открытую форму: какая она, с чем открыта и номера полей. Не вышло — не страшно, вернём только текст."""
    args, kwargs = getattr(modal, "_form_args", ((), {}))
    packed = {}
    try:
        sig = inspect.signature(type(modal).__init__)
        bound = sig.bind(modal, *args, **kwargs).arguments
        bound.pop("self")
        for name, value in bound.items():
            try:
                packed[name] = pack(value)
            except Unsavable:
                if sig.parameters[name].default is inspect.Parameter.empty:   # без него форму не собрать
                    raise
    except (Unsavable, TypeError, ValueError):
        packed = None
    now = int(time.time())
    _conn.execute("DELETE FROM forms WHERE at < ?", (now - KEEP,))
    _conn.execute("INSERT OR REPLACE INTO forms (id, form, args, fields, at) VALUES (?, ?, ?, ?, ?)",
                  (modal.custom_id, form_key(type(modal)), None if packed is None else json.dumps(packed),
                   json.dumps([[label, item.custom_id] for label, item in fields(modal)]), now))
    _conn.commit()


def record(form_id):
    row = _conn.execute("SELECT form, args, fields, answers, used FROM forms WHERE id = ?", (form_id,)).fetchone()
    return dict(zip(("form", "args", "fields", "answers", "used"), row)) if row else None


def set_record(form_id, column, value):
    _conn.execute(f"UPDATE forms SET {column} = ? WHERE id = ?", (value, form_id))
    _conn.commit()


async def rebuild(rec, interaction):
    """Собрать форму заново по записи. None — нельзя (открыта из окна, которого больше нет)."""
    cls = find_form(rec["form"]) if rec and rec["args"] is not None else None
    if cls is None:
        return None
    args = {k: await unpack(v, interaction) for k, v in json.loads(rec["args"]).items()}
    return cls(**args)


# ---------- ответы человека ----------

def answers(modal):
    """Что человек ввёл: {подпись: текст или список выбранного}. Пароли не храним и не показываем."""
    out = {}
    for label, item in fields(modal):
        if "парол" in label.casefold():
            continue
        if isinstance(item, ui.TextInput):
            out[label] = item.value or ""
        elif isinstance(item, ui.Select):
            out[label] = list(item.values)
        elif isinstance(item, ui.Checkbox):
            out[label] = bool(item.value)
    return out


def fill(modal, data):
    for label, item in fields(modal):
        if label not in data:
            continue
        value = data[label]
        if isinstance(item, ui.TextInput):
            item.default = value or None
        elif isinstance(item, ui.Select):
            for option in item.options:
                option.default = option.value in value
        elif isinstance(item, ui.Checkbox):
            item.default = value


def raw_texts(components):
    """Тексты из отправленной формы, о которой бот ничего не знает (подписей полей Discord не присылает)."""
    out = []
    for c in components:
        out += raw_texts(c.get("components") or ([c["component"]] if c.get("component") else []))
        if c.get("type") == discord.ComponentType.text_input.value and c.get("value"):
            out.append(c["value"])
    return out


def quote(parts):
    text = "\n\n".join(parts).replace("```", "'''")
    return f"\n```\n{text[:1400]}\n```" if text else ""


class ReopenButton(ui.DynamicItem[ui.Button], template=r"form:again:(?P<form>[0-9a-f]{32})"):
    """Открыть записанную форму, уже заполненную. Работает и после перезапуска бота."""

    def __init__(self, form_id, label="Открыть форму снова", emoji="📝"):
        super().__init__(ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.primary,
                                   custom_id=f"form:again:{form_id}"))
        self.form_id = form_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["form"])

    async def callback(self, interaction):
        rec = record(self.form_id)
        modal = None
        try:
            modal = await rebuild(rec, interaction)
        except Exception:
            log.exception("Форма %s не открылась повторно", rec and rec["form"])
        if modal is None:
            return await interaction.response.send_message(
                "Эту форму уже не открыть. Нажми кнопку на панели и вставь текст.", ephemeral=True)
        fill(modal, json.loads(rec["answers"] or "{}"))
        await interaction.response.send_modal(modal)


def reopen_view(form_id, **button):
    view = ui.View(timeout=None)
    view.add_item(ReopenButton(form_id, **button))
    return view


# ---------- подтверждение ----------

async def accept(interaction, title):
    """Сразу сказать Discord «форма получена». False — не вышло: у человека форма осталась открытой."""
    late = (discord.utils.utcnow() - interaction.created_at).total_seconds()
    try:
        if interaction.message is not None:
            await interaction.response.defer()
        else:   # форма открыта командой: сообщения под ней нет, Discord сам покажет «бот думает» до первого ответа
            await interaction.response.defer(ephemeral=True, thinking=True)
    except (discord.HTTPException, aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
        log.warning("Форма «%s» (%s) не подтверждена, дошла до бота через %.1f с: %s. "
                    "У человека она осталась открытой, ничего не создано.", title, interaction.user, late, e)
        return False
    interaction.extras["form"] = {"target": "source", "msg": None}   # что правит edit_original_response
    return True


async def check(self, interaction):
    interaction.extras["form_seen"] = True
    if "form_restored" in interaction.extras:   # уже подтверждена в orphan()
        return True
    if not await accept(interaction, self.title):
        return False
    if getattr(self, "_form_used", False):   # отправили дважды подряд
        await reply(interaction, "Эта форма уже принята.", ephemeral=True)
        return False
    self._form_used = True
    set_record(self.custom_id, "used", 1)
    return True


async def failed(self, interaction, error):
    """Форма принята, но дело не доделано: вернуть человеку его текст."""
    interaction.extras["form_seen"] = True
    log.error("Ошибка в форме «%s» (%s): %r", self.title, interaction.user, error, exc_info=error)
    if "form" not in interaction.extras and not await accept(interaction, self.title):
        return
    data = answers(self)
    can_reopen = False
    rec = record(self.custom_id)
    if rec and rec["args"] is not None:
        set_record(self.custom_id, "answers", json.dumps(data, ensure_ascii=False))
        can_reopen = True
    text = ("⚠️ Форма дошла, но при выполнении случилась ошибка. Покажи это Принцепсу.\n"
            "Проверь, не появился ли результат в канале. Если нет, отправь ещё раз: текст сохранён.")
    text += quote([f"{k}: {v}" for k, v in data.items() if isinstance(v, str) and v])
    kwargs = {"view": reopen_view(self.custom_id)} if can_reopen else {}
    try:
        await reply(interaction, text, ephemeral=True, delete_after=TEXT_TTL, **kwargs)
    except discord.HTTPException as e:
        log.warning("Не вернул текст формы «%s»: %s", self.title, e)


async def orphan(interaction):
    """Форма, открытая до перезапуска: собрать её по записи и выполнить как обычно."""
    data = interaction.data
    rec = record(data["custom_id"])
    title = rec["form"] if rec else "неизвестная"
    if not await accept(interaction, title):
        return
    if rec and rec["used"]:
        return await reply(interaction, "Эта форма уже принята.", ephemeral=True)
    client = interaction.client
    if not client.is_ready():
        await client.wait_until_ready()
    if interaction.guild is not None:   # форма могла прийти раньше, чем загрузился сервер
        interaction.user = interaction.guild.get_member(interaction.user.id) or interaction.user
    modal = None
    try:
        modal = await rebuild(rec, interaction)
    except Exception:
        log.exception("Форма %s не восстановилась после перезапуска", title)
    if modal is None:
        return await reply(interaction, "⚠️ Бот перезапустился, пока форма была открыта, и продолжить её нельзя. "
                                        "Открой форму заново, вот твой текст:" + quote(raw_texts(data["components"])),
                           ephemeral=True, delete_after=TEXT_TTL)
    ids = {}
    for label, cid in json.loads(rec["fields"]):
        ids.setdefault(label, cid)
    for label, item in fields(modal):
        if label in ids:
            item.custom_id = ids[label]
    modal.custom_id = data["custom_id"]
    set_record(modal.custom_id, "used", 1)
    log.info("Форма «%s» (%s) открыта до перезапуска — выполняю", modal.title, interaction.user)
    interaction.extras["form_restored"] = True
    modal._dispatch_submit(interaction, data["components"], data.get("resolved", {}))


# ---------- ответы формы: response → followup ----------

_waiting = {}   # токен → interaction, у которого висит «⏳ Принято…»: первый followup его заменит


async def reply(interaction, content=None, **kwargs):
    state = interaction.extras["form"]
    ttl = kwargs.pop("delete_after", None)
    if kwargs.get("view", 0) is None:
        kwargs.pop("view")
    if content is not None:
        kwargs["content"] = content
    msg = await interaction.followup.send(wait=True, **kwargs)
    state.update(target="reply", msg=msg)
    if kwargs.get("ephemeral"):
        janitor.track(interaction, msg.id, int(ttl or 0))
    if ttl and ttl <= 60:
        await msg.delete(delay=ttl)
    return msg


def install():
    R, I = discord.InteractionResponse, discord.Interaction
    send_message, defer, edit_message, send_modal = R.send_message, R.defer, R.edit_message, R.send_modal
    edit_original, delete_original, webhook_send = (I.edit_original_response, I.delete_original_response,
                                                    discord.Webhook.send)

    def new(cls, *args, **kwargs):
        self = object.__new__(cls)
        self._form_args = (args, kwargs)
        return self

    async def _send_message(self, content=None, **kwargs):
        if "form" in self._parent.extras:
            return await reply(self._parent, content, **kwargs)
        return await send_message(self, content, **kwargs)

    async def _defer(self, *, ephemeral=False, thinking=False):
        state = self._parent.extras.get("form")
        if state is None:
            return await defer(self, ephemeral=ephemeral, thinking=thinking)
        if thinking and state["msg"] is None and self._parent.message is not None:   # подтверждено раньше; здесь только показать, что работа идёт
            try:
                await reply(self._parent, WAIT_TEXT, ephemeral=ephemeral)
                _waiting[self._parent.token] = self._parent
            except discord.HTTPException as e:
                log.warning("«Принято» не показано: %s", e)

    async def _edit_message(self, **kwargs):
        interaction = self._parent
        state = interaction.extras.get("form")
        if state is None:
            return await edit_message(self, **kwargs)
        kwargs.pop("delete_after", None)
        if interaction.message is None:
            return await interaction.edit_original_response(**kwargs)
        state["target"] = "source"
        msg = await edit_original(interaction, **kwargs)
        if interaction.message.flags.ephemeral:
            janitor.track(interaction, interaction.message.id)
        return msg

    async def _send_modal(self, modal):
        result = await send_modal(self, modal)
        try:
            save(modal)
        except Exception:
            log.warning("Форма «%s» не записана", modal.title, exc_info=True)
        return result

    async def _edit_original(self, **kwargs):
        state = self.extras.get("form")
        if state is None or state["target"] == "source":
            return await edit_original(self, **kwargs)
        _waiting.pop(self.token, None)
        return await state["msg"].edit(**kwargs)

    async def _delete_original(self):
        state = self.extras.get("form")
        if state is None:
            return await delete_original(self)
        if state["msg"] is not None:
            _waiting.pop(self.token, None)
            await state["msg"].delete()

    async def _webhook_send(self, *args, **kwargs):
        interaction = _waiting.pop(self.token, None) if self.token else None
        if interaction is None:
            return await webhook_send(self, *args, **kwargs)
        put = {"content": args[0] if args else kwargs.get("content"),
               "attachments": kwargs.get("files") or ([kwargs["file"]] if kwargs.get("file") else [])}
        for key in ("embed", "embeds", "view", "allowed_mentions"):
            if kwargs.get(key) is not None:
                put[key] = kwargs[key]
        try:
            msg = await interaction.extras["form"]["msg"].edit(**put)
        except discord.NotFound:   # работали дольше 30 секунд — «Принято» уже убрано уборщиком
            for f in put["attachments"]:
                f.reset()
            return await webhook_send(self, *args, **kwargs)
        janitor.track(interaction, msg.id)
        return msg

    ui.Modal.__new__ = new
    ui.Modal.interaction_check = check
    ui.Modal.on_error = failed
    R.send_message, R.defer, R.edit_message, R.send_modal = _send_message, _defer, _edit_message, _send_modal
    I.edit_original_response, I.delete_original_response = _edit_original, _delete_original
    discord.Webhook.send = _webhook_send


class Forms(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_interaction(self, interaction):
        """Discord.py молча отбрасывает формы, которых нет в памяти, — здесь они подхватываются.
        Знакомая форма к этому моменту уже отмечена в check()."""
        if interaction.type is discord.InteractionType.modal_submit and "form_seen" not in interaction.extras:
            await orphan(interaction)


install()


async def setup(bot):
    bot.add_dynamic_items(ReopenButton)
    await bot.add_cog(Forms(bot))
