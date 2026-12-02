"""Регистратум: анкета новичка и рассмотрение заявок офицерами.

Как это работает:
0. «Регистратум» — постоянная ветка в «Форуме» с закреплённым меню (бот создаёт её сам).
   Новичку дают роль «Плебей», пишут в личку и зовут по имени в ветку Регистратума.
   Зов удаляется, когда человек подал заявку или ушёл с сервера.
1. /регистратум — пересоздать ветку с меню.
2. Новичок жмёт кнопку и заполняет анкету.
3. Анкета уходит в ветку «Принципия» в Сенате (пинг офицеров, выдающих роли) с кнопками «Принять» / «Отклонить».
4. Решение принимает человек с ролью рецензента. При принятии бот выдаёт роль
   легионера и пишет новичку в личку; при отказе — сообщает причину.
"""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

import config

log = logging.getLogger("registration")

DATA_FILE: Path = config.DATA_DIR / "applications.json"
GREETINGS_FILE: Path = config.DATA_DIR / "greetings.json"  # user_id → [channel_id, message_id]

STATUS_FIELD = "Статус"
STATUS_PENDING = "⏳ На рассмотрении"
COLOR_PENDING = discord.Color.gold()
COLOR_APPROVED = discord.Color.green()
COLOR_REJECTED = discord.Color.red()


# ---------- хранение заявок ----------

def load_data() -> dict:
    if DATA_FILE.exists():
        try:
            return json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.error("Файл %s повреждён, начинаю с пустого списка", DATA_FILE)
    return {}


def save_data(data: dict) -> None:
    DATA_FILE.parent.mkdir(exist_ok=True)
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_greetings() -> dict:
    if GREETINGS_FILE.exists():
        try:
            return json.loads(GREETINGS_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.error("Файл %s повреждён, начинаю с пустого списка", GREETINGS_FILE)
    return {}


def save_greetings(data: dict) -> None:
    GREETINGS_FILE.parent.mkdir(exist_ok=True)
    GREETINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- где живут Регистратум и Принципия ----------
THREADS_FILE: Path = config.DATA_DIR / "reg_threads.json"  # {"registratum": id, "principia": id}
REGISTRATUM_NAME = "🏛️ Регистратум"
PRINCIPIA_NAME = "📜 Принципия"


def _threads() -> dict:
    try:
        return json.loads(THREADS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_threads(data: dict) -> None:
    THREADS_FILE.parent.mkdir(exist_ok=True)
    THREADS_FILE.write_text(json.dumps(data), encoding="utf-8")


async def _get_thread(client: discord.Client, key: str):
    tid = _threads().get(key)
    if not tid:
        return None
    thread = client.get_channel(tid)
    if thread is None:
        try:
            thread = await client.fetch_channel(tid)
        except discord.HTTPException:
            return None
    if isinstance(thread, discord.Thread) and thread.archived:
        try:
            await thread.edit(archived=False)
        except discord.HTTPException:
            pass
    return thread


def registratum_embed() -> discord.Embed:
    return discord.Embed(
        title="🏛️ РЕГИСТРАТУМ ЛЕГИОНА",
        description=(
            "AVE! Приветствуем тебя!\n\n"
            "⚔️ Кто ты, воин?\n\n"
            "📜 Желаешь вступить в ряды Легиона? Нажми «Вступить в Легион» и заполни анкету.\n\n"
            "🤝 Прибыл из союзного полка? Нажми «Я союзник».\n\n"
            "🛡️ Сражаешься на стороне варденов? Нажми «Я варден».\n\n"
            "Офицерский состав рассмотрит твою анкету и ответит в личных сообщениях.\n\n"
            "*Senatus Populusque Legionis*"
        ),
        color=discord.Color.dark_red(),
    )


async def registratum(client: discord.Client, create: bool = True):
    """Постоянная ветка «Регистратум» в Форуме с закреплённым меню. Нет Форума — старый канал."""
    thread = await _get_thread(client, "registratum")
    if thread is not None or not create:
        return thread or client.get_channel(config.REGISTRATUM_CHANNEL_ID)
    data = _threads()
    for k in ("link", "arrivals", "reg_pinged"):
        data.pop(k, None)
    _save_threads(data)
    from cogs.forum import forum_channel
    forum = forum_channel(client)
    if forum is None:
        return client.get_channel(config.REGISTRATUM_CHANNEL_ID)
    try:
        thread = await forum.create_thread(name=REGISTRATUM_NAME, auto_archive_duration=10080,
                                           type=discord.ChannelType.public_thread, reason="Регистратум")
        panel = await thread.send(embed=registratum_embed(), view=RegistrationView())
    except discord.HTTPException as e:
        log.error("Ветка Регистратума не создана: %s", e)
        return client.get_channel(config.REGISTRATUM_CHANNEL_ID)
    try:
        await panel.pin(reason="Меню Регистратума")
    except discord.HTTPException:
        pass
    for where in (forum, thread):  # служебные «начал ветку» / «закрепил»
        try:
            async for m in where.history(limit=5):
                if m.author.id == client.user.id and m.type in (discord.MessageType.thread_created,
                                                                discord.MessageType.pins_add):
                    await m.delete()
        except discord.HTTPException:
            pass
    data = _threads()
    data["registratum"] = thread.id
    _save_threads(data)
    await ensure_forum_link(client, thread)
    return thread


async def principia(client: discord.Client):
    """Ветка «Принципия» в Сенате — туда падают карточки заявок. Нет Сената — старый канал анкет."""
    thread = await _get_thread(client, "principia")
    if thread is not None:
        return thread
    senate = client.get_channel(config.SENATE_CHANNEL_ID) if config.SENATE_CHANNEL_ID else None
    if senate is None or not hasattr(senate, "create_thread"):
        return client.get_channel(config.FORMS_CHANNEL_ID) or (
            await client.fetch_channel(config.FORMS_CHANNEL_ID) if config.FORMS_CHANNEL_ID else None)
    try:
        thread = await senate.create_thread(name=PRINCIPIA_NAME, auto_archive_duration=10080,
                                            type=discord.ChannelType.public_thread, reason="Принципия")
        await thread.send(f"📜 **Принципия** — сюда приходят анкеты новичков, союзников и варденов. "
                          f"Решение — кнопками под карточкой.\n{reviewer_mentions()}",
                          allowed_mentions=discord.AllowedMentions(roles=True))
    except discord.HTTPException as e:
        log.error("Ветка Принципии не создана: %s", e)
        return client.get_channel(config.FORMS_CHANNEL_ID)
    try:
        async for m in senate.history(limit=5):
            if m.author.id == client.user.id and m.type == discord.MessageType.thread_created:
                await m.delete()
    except discord.HTTPException:
        pass
    data = _threads()
    data["principia"] = thread.id
    _save_threads(data)
    return thread


def reviewer_mentions() -> str:
    """Старшие офицеры, которые выдают роли (проверяющие + Принцепс и Консулы)."""
    ids = []
    for r in list(config.REVIEWER_ROLE_IDS) + [config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID, config.CONSUL_ROLE_ID, config.LEGATE_ROLE_ID]:
        if r and r not in ids:
            ids.append(r)
    return " ".join(f"<@&{r}>" for r in ids)


def is_senior(member) -> bool:
    if not isinstance(member, discord.Member):
        return False
    return member.guild_permissions.administrator or is_reviewer(member) or any(
        r.id in (config.PRINCEPS_ROLE_ID, config.CONSUL_ROLE_ID) for r in member.roles)


def arrivals_embed(guild: discord.Guild) -> discord.Embed:
    data = load_data()
    people = sorted((m for m in guild.members if not m.bot and m.joined_at),
                    key=lambda m: m.joined_at, reverse=True)[:10]
    mark = {"pending": "⏳ ждёт решения", "approved": "✅ принят", "rejected": "❌ отклонён", "left": "🚪 ушёл"}
    lines = []
    for m in people:
        app = data.get(str(m.id))
        status = mark.get(app.get("status"), "—") if app else "📭 без анкеты"
        nick = f" · {app['nickname']}" if app and app.get("nickname") else ""
        lines.append(f"{m.mention}{nick} — <t:{int(m.joined_at.timestamp())}:R> · {status}")
    return discord.Embed(title="📋 Последние новоприбывшие", description="\n".join(lines) or "Пока никого.",
                         color=discord.Color.dark_red())


class ArrivalsView(discord.ui.View):
    """Кнопка в ветке Регистратума: таблицу видит только нажавший офицер."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Новоприбывшие (офицерам)", emoji="📋", style=discord.ButtonStyle.secondary,
                       custom_id="prok:arrivals")
    async def show(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not is_senior(interaction.user):
            await interaction.response.send_message("Список видят только старшие офицеры.", ephemeral=True)
            return
        await interaction.response.send_message(embed=arrivals_embed(interaction.guild), ephemeral=True)


async def setup_registratum_extras(client: discord.Client, thread: discord.Thread) -> None:
    """Один раз: кнопка «Новоприбывшие» под меню и пинг старших (чтобы ветка была у них в списке)."""
    data = _threads()
    if not data.get("arrivals"):
        try:
            msg = await thread.send("🎖️ Для старших офицеров:", view=ArrivalsView())
            data["arrivals"] = msg.id
        except discord.HTTPException as e:
            log.warning("Кнопка новоприбывших: %s", e)
    if not data.get("reg_pinged") and reviewer_mentions():
        try:
            ping = await thread.send(f"🏛️ {reviewer_mentions()} — Регистратум: здесь встречают новичков.",
                                     allowed_mentions=discord.AllowedMentions(roles=True))
            from cogs.janitor import later
            later(ping, 60)
            data["reg_pinged"] = 1
        except discord.HTTPException as e:
            log.warning("Пинг в Регистратуме: %s", e)
    _save_threads(data)


async def move_pending_to_principia(client: discord.Client, thread: discord.Thread) -> None:
    """Ждущие анкеты из старого канала анкет — в ветку Принципии."""
    data = load_data()
    old = client.get_channel(config.FORMS_CHANNEL_ID) if config.FORMS_CHANNEL_ID else None
    changed = False
    for uid, app in data.items():
        if app.get("status") != "pending" or app.get("principia") == thread.id or not app.get("message_id"):
            continue
        try:
            await thread.fetch_message(app["message_id"])
            app["principia"] = thread.id  # уже здесь
            changed = True
            continue
        except discord.HTTPException:
            pass
        embed, old_msg = None, None
        if old is not None:
            try:
                old_msg = await old.fetch_message(app["message_id"])
                embed = old_msg.embeds[0] if old_msg.embeds else None
            except discord.HTTPException:
                pass
        if embed is None:
            embed = discord.Embed(title="📜 Заявка", description=f"<@{uid}>", color=COLOR_PENDING)
            for name, value in (app.get("fields") or {}).items():
                embed.add_field(name=name, value=str(value)[:1024] or "—", inline=True)
            embed.add_field(name=STATUS_FIELD, value=STATUS_PENDING, inline=False)
            embed.set_footer(text=f"ID заявителя: {uid}")
        try:
            msg = await thread.send(embed=embed, view=ReviewView())
        except discord.HTTPException as e:
            log.warning("Перенос анкеты %s: %s", uid, e)
            continue
        if old_msg is not None:
            try:
                await old_msg.delete()
            except discord.HTTPException:
                pass
        app["message_id"] = msg.id
        app["principia"] = thread.id
        changed = True
        log.info("Анкета %s перенесена в Принципию", uid)
    if changed:
        save_data(data)


KIND_ICON = {"member": "📜", "ally": "🤝", "warden": "🛡️"}


async def application_thread(client: discord.Client, user: discord.abc.User, kind: str, nickname: str):
    """Закрытая ветка заявки в Форуме: видят только заявитель и офицеры, выдающие роли."""
    from cogs.forum import forum_channel
    name = f"{KIND_ICON.get(kind, '🏛️')} {nickname or user.display_name}"[:90]
    personal = _threads().get("personal", {}).get(str(user.id))
    if personal:  # личная ветка новичка уже есть — анкета туда же
        thread = client.get_channel(personal)
        if thread is None:
            try:
                thread = await client.fetch_channel(personal)
            except discord.HTTPException:
                thread = None
        if thread is not None:
            try:
                await thread.edit(name=name, archived=False, locked=False)
            except discord.HTTPException:
                pass
            return thread
    forum = forum_channel(client)
    if forum is None:
        return None
    try:
        thread = await forum.create_thread(name=name, type=discord.ChannelType.private_thread, invitable=False,
                                           auto_archive_duration=10080, reason="Заявка")
        await thread.add_user(user)
    except discord.HTTPException as e:
        log.error("Ветка заявки не создана: %s", e)
        return None
    data = _threads()
    data.setdefault("personal", {})[str(user.id)] = thread.id
    _save_threads(data)
    return thread


async def drop_personal_thread(client: discord.Client, user_id: int) -> None:
    data = _threads()
    tid = data.get("personal", {}).pop(str(user_id), None)
    if tid is None:
        return
    _save_threads(data)
    thread = client.get_channel(tid)
    try:
        if thread is None:
            thread = await client.fetch_channel(tid)
        await thread.delete()
    except discord.HTTPException:
        pass


async def close_app_thread(client: discord.Client, thread, embed: discord.Embed, text: str) -> None:
    """После решения: итог в ветку, копия в Инвентариум, ветка закрывается и удаляется через час."""
    if not isinstance(thread, discord.Thread) or thread.type != discord.ChannelType.private_thread:
        return  # только личные ветки заявок
    try:
        await thread.send(f"{text}\n🔒 Ветка закроется через час.", allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        pass
    data = _threads()
    personal = data.get("personal", {})
    for uid in [u for u, t in personal.items() if t == thread.id]:
        personal.pop(uid)
    _save_threads(data)
    try:
        from cogs.janitor import archive_card, later_channel
        await archive_card(client, embed, "Заявка")
        later_channel(thread.id, 3600)
    except Exception:
        log.exception("Архив заявки")
    try:
        await thread.edit(locked=True)
    except discord.HTTPException:
        pass


async def ensure_forum_link(client: discord.Client, thread: discord.Thread) -> None:
    """В Форуме — закреплённое сообщение со ссылкой на ветку Регистратума."""
    from cogs.forum import forum_channel
    forum = forum_channel(client)
    if forum is None:
        return
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Пройти регистрацию", emoji="🏛️", url=thread.jump_url))
    embed = discord.Embed(title="🏛️ Регистратум", color=discord.Color.dark_red(),
                          description="Только прибыл? Пройди регистрацию — вступи в Легион, "
                                      "или назовись союзником либо варденом.")
    data = _threads()
    if data.get("link"):
        try:
            await forum.get_partial_message(data["link"]).edit(embed=embed, view=view)
            return
        except discord.NotFound:
            pass
        except discord.HTTPException:
            return
    try:
        msg = await forum.send(embed=embed, view=view)
        await msg.pin(reason="Ссылка на Регистратум")
        async for m in forum.history(limit=5):
            if m.author.id == client.user.id and m.type == discord.MessageType.pins_add:
                await m.delete()
    except discord.HTTPException as e:
        log.warning("Ссылка на Регистратум: %s", e)
        return
    data = _threads()
    data["link"] = msg.id
    _save_threads(data)


def remember_greeting(user_id: int, message: discord.Message) -> None:
    data = load_greetings()
    data[str(user_id)] = [message.channel.id, message.id]
    save_greetings(data)


async def delete_greeting(client: discord.Client, user_id: int) -> None:
    """Удаляет приветствие человека из Регистратума, если оно ещё висит."""
    data = load_greetings()
    entry = data.pop(str(user_id), None)
    if entry is None:
        return
    save_greetings(data)
    channel = client.get_channel(entry[0])
    if channel is None:
        return
    try:
        await channel.get_partial_message(entry[1]).delete()
        log.info("Удалил приветствие %s из Регистратума", user_id)
    except discord.NotFound:
        pass
    except discord.HTTPException as e:
        log.error("Не удалось удалить приветствие %s: %s", user_id, e)


def find_by_message(data: dict, message_id: int) -> tuple[str, dict] | tuple[None, None]:
    for user_id, app in data.items():
        if app.get("message_id") == message_id:
            return user_id, app
    return None, None


# ---------- проверки ----------

def is_reviewer(member: discord.Member) -> bool:
    if member.guild_permissions.administrator:
        return True
    officers = {config.LEGATE_ROLE_ID, config.CONSUL_ROLE_ID, config.SENATE_ROLE_ID, config.PRINCEPS_ROLE_ID} - {0, None}
    return any(role.id in config.REVIEWER_ROLE_IDS or role.id in officers for role in member.roles)


def set_status(embed: discord.Embed, text: str, color: discord.Color) -> discord.Embed:
    embed.color = color
    for i, field in enumerate(embed.fields):
        if field.name == STATUS_FIELD:
            embed.set_field_at(i, name=STATUS_FIELD, value=text, inline=False)
            return embed
    embed.add_field(name=STATUS_FIELD, value=text, inline=False)
    return embed


async def notify(user: discord.abc.User, text: str) -> bool:
    """Пишет человеку в личку. Возвращает False, если личка закрыта."""
    try:
        await user.send(text)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def notify_with_view(user: discord.abc.User, text: str, view: discord.ui.View) -> bool:
    """Пишет человеку в личку сообщение с кнопками. False — если личка закрыта."""
    try:
        await user.send(text, view=view)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


# ---------- отправка анкеты в канал анкет ----------

async def submit_application(
    interaction: discord.Interaction, kind: str, title: str, fields: list[tuple[str, str, bool]], nickname: str
) -> None:
    """Публикует анкету в канале анкет с кнопками «Принять» / «Отклонить»."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    user = interaction.user
    try:
        channel = await principia(interaction.client)
    except discord.HTTPException:
        channel = None
    if channel is None:
        log.error("Не найдено, куда слать анкеты (Принципия)")
        await interaction.followup.send("Не удалось отправить анкету. Сообщите офицерам.", ephemeral=True)
        return

    current = [label for rid, label in ((config.MEMBER_ROLE_ID, "⚔️ легионер"), (config.ALLY_ROLE_ID, "🤝 союзник"),
                                        (config.WARDEN_ROLE_ID, "🛡️ варден"))
               if rid and rid in {r.id for r in getattr(user, "roles", [])}]
    embed = discord.Embed(
        title=title,
        description=f"{user.mention} — `{user}`" + (f"\n🔄 **Смена роли** — сейчас: {', '.join(current)}" if current else ""),
        color=COLOR_PENDING,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=user.display_avatar.url)
    for name, value, inline in fields:
        embed.add_field(name=name, value=value or "—", inline=inline)
    embed.set_footer(text=f"ID заявителя: {user.id}")

    auto = kind == "warden" and isinstance(user, discord.Member)
    if auto:  # варден — без подтверждения: все роли снимаются, выдаётся роль варденов
        guild = user.guild
        warden = guild.get_role(config.WARDEN_ROLE_ID or 0)
        try:
            top = guild.me.top_role
            old = [r for r in user.roles if not r.is_default() and not r.managed and r < top and r != warden]
            if old:
                await user.remove_roles(*old, reason="Стал варденом")
            if warden is not None:
                await user.add_roles(warden, reason="Стал варденом (без подтверждения)")
            status = "🛡️ Роль варденов выдана автоматически" + (
                f"\nСнято: {', '.join(r.mention for r in old)}" if old else "")
            embed.color = COLOR_APPROVED
        except discord.HTTPException as e:
            status = f"⚠️ Роль не выдана: {e}"[:1000]
        embed.add_field(name=STATUS_FIELD, value=status[:1024], inline=False)
    else:
        embed.add_field(name=STATUS_FIELD, value=STATUS_PENDING, inline=False)

    try:  # пинг старших офицеров, выдающих роли (варден — просто карточка-уведомление)
        message = await channel.send(
            content="🛡️ Новый варден" if auto else f"📜 Новая заявка — {reviewer_mentions()}".strip(),
            embed=embed, view=None if auto else ReviewView(),
            allowed_mentions=discord.AllowedMentions(roles=not auto))
    except discord.Forbidden:
        log.error("Нет прав писать в канал анкет")
        await interaction.followup.send(
            "Не удалось отправить анкету: у бота нет прав в канале анкет. Сообщите офицерам.", ephemeral=True
        )
        return

    data = load_data()
    data[str(user.id)] = {
        "status": "approved" if auto else "pending",
        "kind": kind,
        "message_id": message.id,
        "principia": channel.id,
        "nickname": nickname,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "fields": {name: value for name, value, _ in fields if value},
    }
    save_data(data)
    log.info("Новая заявка (%s) от %s (%s)", kind, user, user.id)
    try:
        from cogs.senate import alert_application
        await alert_application(interaction.client, user, nickname, message)
    except Exception:
        log.exception("Проверка чёрного списка не удалась")
    await delete_greeting(interaction.client, user.id)
    await drop_personal_thread(interaction.client, user.id)  # приветственная ветка больше не нужна

    await interaction.followup.send(
        "🛡️ Готово — тебе выдана роль варденов." if auto else
        "✅ Анкета отправлена! Офицеры Легиона рассмотрят её и ответят в личные сообщения. "
        "Не закрывайте личку от участников сервера.",
        ephemeral=True,
    )


# ---------- анкета новичка ----------

class ApplicationModal(discord.ui.Modal, title="Заявка в Легион"):
    nickname = discord.ui.TextInput(label="Ник в Foxhole", max_length=64)
    online = discord.ui.TextInput(
        label="Часовой пояс и время онлайна",
        placeholder="Например: МСК, по вечерам 19:00–23:00",
        max_length=100,
    )
    experience = discord.ui.TextInput(
        label="Опыт в Foxhole",
        style=discord.TextStyle.paragraph,
        placeholder="Сколько часов, в каких полках/кланах были, кем любите играть",
        max_length=500,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await submit_application(
            interaction,
            kind="member",
            title="📜 Новая заявка в Легион",
            fields=[
                ("Ник в Foxhole", self.nickname.value, True),
                ("Онлайн", self.online.value, True),
                ("Опыт", self.experience.value, False),
            ],
            nickname=self.nickname.value,
        )


class AllyModal(discord.ui.Modal, title="Заявка союзника"):
    nickname = discord.ui.TextInput(label="Ник в Foxhole", max_length=64)
    unit = discord.ui.TextInput(
        label="Ваш полк / клан",
        placeholder="Название и тег",
        max_length=100,
    )
    position = discord.ui.TextInput(
        label="Ваша должность в нём",
        placeholder="Например: офицер, логист, рядовой",
        max_length=100,
        required=False,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await submit_application(
            interaction,
            kind="ally",
            title="🤝 Заявка союзника",
            fields=[
                ("Ник в Foxhole", self.nickname.value, True),
                ("Полк / клан", self.unit.value, True),
                ("Должность", self.position.value, True),
            ],
            nickname=self.nickname.value,
        )


class WardenModal(discord.ui.Modal, title="Заявка вардена"):
    nickname = discord.ui.TextInput(label="Ник в Foxhole", max_length=64)
    unit = discord.ui.TextInput(
        label="Ваш полк / клан",
        placeholder="Название и тег",
        max_length=100,
        required=False,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await submit_application(
            interaction,
            kind="warden",
            title="🛡️ Заявка вардена",
            fields=[
                ("Ник в Foxhole", self.nickname.value, True),
                ("Полк / клан", self.unit.value, True),
            ],
            nickname=self.nickname.value,
        )


# Тип заявки → (ID роли, название ключа в .env, сообщение принятому)
def role_for(kind: str) -> tuple[int, str]:
    if kind == "ally":
        return config.ALLY_ROLE_ID, "ALLY_ROLE_ID"
    if kind == "warden":
        return config.WARDEN_ROLE_ID, "WARDEN_ROLE_ID"
    return config.MEMBER_ROLE_ID, "MEMBER_ROLE_ID"


WELCOME_TEXT = {
    "member": "🦅 Ave! Ваша заявка в Легион принята. Добро пожаловать в ряды, {name}!",
    "ally": "🤝 Ave, {name}! Легион признаёт вас союзником. Рады видеть вас на нашем сервере.",
    "warden": "🛡️ {name}, ваша заявка принята. Вам открыт канал для варденов на сервере Легиона.",
}


class RegistrationView(discord.ui.View):
    """Кнопка на панели в «Регистратуме». Работает и после перезапуска бота."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @staticmethod
    async def _can_apply(interaction: discord.Interaction, kind: str = "member") -> bool:
        """Можно сменить роль (союзник → варден и т.д.); нельзя только подать на ту, что уже есть."""
        member = interaction.user
        role_ids = {r.id for r in getattr(member, "roles", [])}
        have = {"member": (config.MEMBER_ROLE_ID, "Вы уже состоите в Легионе. 🦅"),
                "ally": (config.ALLY_ROLE_ID, "Вы уже союзник Легиона. 🤝"),
                "warden": (config.WARDEN_ROLE_ID, "Вы уже получили роль варденов. 🛡️")}
        rid, text = have[kind]
        if rid and rid in role_ids:
            await interaction.response.send_message(text, ephemeral=True)
            return False

        app = load_data().get(str(member.id))
        if app and app.get("status") == "pending":
            await interaction.response.send_message(
                "Ваша заявка уже на рассмотрении. Дождитесь ответа офицеров.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(
        label="Вступить в Легион", emoji="📝", style=discord.ButtonStyle.primary, custom_id="prok:apply"
    )
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await self._can_apply(interaction):
            await interaction.response.send_modal(ApplicationModal())

    @discord.ui.button(
        label="Я союзник", emoji="🤝", style=discord.ButtonStyle.secondary, custom_id="prok:ally"
    )
    async def ally(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not config.ALLY_ROLE_ID:
            await interaction.response.send_message(
                "Приём союзников пока не настроен. Обратитесь к офицерам.", ephemeral=True
            )
            return
        if await self._can_apply(interaction, "ally"):
            await interaction.response.send_modal(AllyModal())

    @discord.ui.button(
        label="Я варден", emoji="🛡️", style=discord.ButtonStyle.secondary, custom_id="prok:warden"
    )
    async def warden(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not config.WARDEN_ROLE_ID:
            await interaction.response.send_message(
                "Приём варденов пока не настроен. Обратитесь к офицерам.", ephemeral=True
            )
            return
        if await self._can_apply(interaction, "warden"):
            await interaction.response.send_modal(WardenModal())


# ---------- рассмотрение заявки ----------

class RejectModal(discord.ui.Modal, title="Отклонение заявки"):
    reason = discord.ui.TextInput(
        label="Причина (её увидит заявитель)",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )

    def __init__(self, message: discord.Message, applicant_id: int) -> None:
        super().__init__()
        self.message = message
        self.applicant_id = applicant_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = load_data()
        app = data.get(str(self.applicant_id))
        if not app or app.get("status") != "pending":
            await interaction.followup.send("Эта заявка уже рассмотрена.", ephemeral=True)
            return

        reason = self.reason.value.strip() or "не указана"
        app["status"] = "rejected"
        app["reviewed_by"] = interaction.user.id
        app["reason"] = reason
        save_data(data)

        embed = set_status(
            self.message.embeds[0],
            f"❌ Отклонена — {interaction.user.mention}\nПричина: {reason}",
            COLOR_REJECTED,
        )
        await self.message.edit(embed=embed, view=None)
        await close_app_thread(interaction.client, self.message.channel, embed,
                               f"❌ Заявка отклонена — {interaction.user.mention}. Причина: {reason}")

        delivered = False
        try:
            user = await interaction.client.fetch_user(self.applicant_id)
            delivered = await notify(
                user,
                f"К сожалению, ваша заявка отклонена.\nПричина: {reason}",
            )
        except discord.HTTPException:
            pass

        note = "" if delivered else " Заявитель не получил уведомление: личка закрыта."
        await interaction.followup.send(f"Заявка отклонена.{note}", ephemeral=True)
        log.info("Заявка %s отклонена (%s)", self.applicant_id, interaction.user)


class ReviewView(discord.ui.View):
    """Кнопки под анкетой в канале анкет. Работают и после перезапуска бота."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _get_pending(self, interaction: discord.Interaction) -> int | None:
        if not isinstance(interaction.user, discord.Member) or not is_reviewer(interaction.user):
            await interaction.response.send_message(
                "Рассматривать заявки могут только офицеры Легиона.", ephemeral=True
            )
            return None

        user_id, app = find_by_message(load_data(), interaction.message.id)
        if user_id is None:
            await interaction.response.send_message("Заявка не найдена в базе бота.", ephemeral=True)
            return None
        if app.get("status") != "pending":
            await interaction.response.send_message("Эта заявка уже рассмотрена.", ephemeral=True)
            return None
        return int(user_id)

    @discord.ui.button(label="Принять", emoji="✅", style=discord.ButtonStyle.success, custom_id="prok:approve")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        applicant_id = await self._get_pending(interaction)
        if applicant_id is None:
            return
        await interaction.response.defer()

        guild = interaction.guild
        data = load_data()
        app = data[str(applicant_id)]

        try:
            member = await guild.fetch_member(applicant_id)
        except discord.NotFound:
            app["status"] = "left"
            save_data(data)
            embed = set_status(interaction.message.embeds[0], "🚪 Заявитель покинул сервер", COLOR_REJECTED)
            await interaction.edit_original_response(embed=embed, view=None)
            await close_app_thread(interaction.client, interaction.channel, embed, "🚪 Заявитель покинул сервер.")
            return

        kind = app.get("kind", "member")
        role_id, key = role_for(kind)
        member_role = guild.get_role(role_id) if role_id else None
        if member_role is None:
            await interaction.followup.send(f"Роль не найдена. Проверьте {key} в .env.", ephemeral=True)
            return

        try:
            await member.add_roles(member_role, reason=f"Заявка принята: {interaction.user}")
            if kind in ("warden", "ally"):  # союзник или варден — без других ролей (звания тоже снимаются)
                top = guild.me.top_role
                old_roles = [r for r in member.roles if not r.is_default() and not r.managed
                             and r.id != role_id and r < top]
            else:
                old_roles = [guild.get_role(r) for r in (config.MEMBER_ROLE_ID, config.ALLY_ROLE_ID,
                                                         config.WARDEN_ROLE_ID) if r and r != role_id]
                old_roles = [r for r in old_roles if r is not None and r in member.roles]
            if old_roles:  # смена роли: союзник → варден и т.п.
                await member.remove_roles(*old_roles, reason="Смена роли по заявке")
            if config.NEWCOMER_ROLE_ID:
                newcomer = guild.get_role(config.NEWCOMER_ROLE_ID)
                if newcomer and newcomer in member.roles:
                    await member.remove_roles(newcomer, reason="Заявка принята")
        except discord.Forbidden:
            await interaction.followup.send(
                "У бота не хватает прав выдать роль. В настройках сервера роль бота должна стоять "
                "выше выдаваемых ролей, и у бота должно быть право «Управлять ролями».",
                ephemeral=True,
            )
            return

        app["status"] = "approved"
        app["reviewed_by"] = interaction.user.id
        app["reviewed_at"] = datetime.now(timezone.utc).isoformat()
        save_data(data)

        welcome = WELCOME_TEXT.get(kind, WELCOME_TEXT["member"]).format(name=member.display_name)
        delivered = await notify(member, welcome)
        status = f"✅ Принята — {interaction.user.mention}"
        if not delivered:
            status += "\n(личка заявителя закрыта, уведомление не доставлено)"

        embed = set_status(interaction.message.embeds[0], status, COLOR_APPROVED)
        await interaction.edit_original_response(embed=embed, view=None)
        await close_app_thread(interaction.client, interaction.channel, embed,
                               f"✅ Заявка принята — {interaction.user.mention}. Ave, {member.mention}!")
        log.info("Заявка %s принята (%s)", applicant_id, interaction.user)

        if kind == "member":
            await announce_new_legionary(interaction.client, member)

    @discord.ui.button(label="Отклонить", emoji="❌", style=discord.ButtonStyle.danger, custom_id="prok:reject")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        applicant_id = await self._get_pending(interaction)
        if applicant_id is None:
            return
        await interaction.response.send_modal(RejectModal(interaction.message, applicant_id))


async def announce_new_legionary(client: discord.Client, member: discord.Member) -> None:
    """Объявление в чате Легиона о новом легионере."""
    if not config.LEGION_CHAT_CHANNEL_ID:
        return
    try:
        channel = client.get_channel(config.LEGION_CHAT_CHANNEL_ID) or await client.fetch_channel(
            config.LEGION_CHAT_CHANNEL_ID
        )
        await channel.send(
            "🏛️ **ПОПОЛНЕНИЕ РЯДОВ ЛЕГИОНА!**\n\n"
            f"{member.mention} принят в ряды легионеров.\n\n"
            "Добро пожаловать в Легион!",
            allowed_mentions=discord.AllowedMentions(users=True),
        )
    except discord.HTTPException as e:
        log.error("Не удалось объявить о новом легионере %s: %s", member, e)


# ---------- команды ----------

class Registration(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Плебей + личка со ссылкой + короткое приветствие в Форуме с кнопкой в Регистратум."""
        if member.bot or member.guild.id != config.GUILD_ID:
            return
        if config.NEWCOMER_ROLE_ID:
            pleb = member.guild.get_role(config.NEWCOMER_ROLE_ID)
            if pleb is None:
                log.error("Роль «Плебей» %s не найдена", config.NEWCOMER_ROLE_ID)
            else:
                try:
                    await member.add_roles(pleb, reason="Новоприбывший")
                except discord.HTTPException as e:
                    log.error("Не удалось выдать «Плебея» %s: %s", member, e)

        channel = await registratum(self.bot)
        if channel is None:
            log.error("Регистратум не найден")
            return
        # Личное сообщение со ссылкой на Регистратум
        dm_view = discord.ui.View()
        dm_view.add_item(discord.ui.Button(label="Перейти в Регистратум", emoji="🏛️", url=channel.jump_url))
        if not await notify_with_view(
            member,
            "**AVE!** До прохождения регистрации тебе присвоен статус **Плебей**.\n\n"
            f"Зайди в {channel.mention}, чтобы подать заявку и получить свой статус.\n\n"
            "*Senatus Populusque Legionis*",
            dm_view,
        ):
            log.info("Не удалось написать в личку %s: личка закрыта", member)
        from cogs.forum import forum_channel
        where = forum_channel(self.bot) or channel
        go = discord.ui.View()
        go.add_item(discord.ui.Button(label="Пройти регистрацию", emoji="🏛️", url=channel.jump_url))
        try:  # коротко — в Форуме, с кнопкой в Регистратум; уберётся после анкеты (или через сутки)
            greeting = await where.send(
                f"🏛️ Ave, {member.mention}! Приветствуем тебя, воин. Назови себя — "
                "пройди Регистратум, чтобы получить роль на сервере.",
                view=go, allowed_mentions=discord.AllowedMentions(users=True),
            )
            from cogs.janitor import later
            later(greeting, 24 * 3600)
            remember_greeting(member.id, greeting)
            log.info("Поприветствовал новичка %s (%s)", member, member.id)
        except discord.HTTPException as e:
            log.error("Не удалось поприветствовать %s: %s", member, e)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Человек ушёл с сервера — убираем его приветствие."""
        if member.guild.id == config.GUILD_ID:
            await delete_greeting(self.bot, member.id)
            app = load_data().get(str(member.id))
            if not app or app.get("status") != "pending":
                await drop_personal_thread(self.bot, member.id)  # ушёл, не подав анкету — ветку убрать

    @app_commands.command(name="регистратум", description="Опубликовать панель подачи заявок в Регистратуме")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def post_panel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = _threads()
        data.pop("registratum", None)
        _save_threads(data)
        channel = await registratum(interaction.client)
        if channel is None or not isinstance(channel, discord.Thread):
            await interaction.followup.send("Не нашёл канал «Форум» — ветку Регистратума создать негде.",
                                            ephemeral=True)
            return
        await interaction.followup.send(f"✅ Регистратум — ветка {channel.mention} в Форуме, меню закреплено.",
                                        ephemeral=True)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if getattr(self, "_started", False):
            return
        self._started = True
        try:
            thread = await registratum(self.bot)
            if isinstance(thread, discord.Thread):
                await ensure_forum_link(self.bot, thread)
                await setup_registratum_extras(self.bot, thread)
            pr = await principia(self.bot)
            if isinstance(pr, discord.Thread):
                await move_pending_to_principia(self.bot, pr)
        except Exception:
            log.exception("Ветки Регистратума / Принципии")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """В ветке Регистратума пишут только старшие офицеры; остальное удаляется с подсказкой."""
        if message.author.bot or not isinstance(message.channel, discord.Thread):
            return
        if message.channel.id != _threads().get("registratum"):
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if is_senior(message.author):
            return
        try:
            await message.delete()
            hint = await message.channel.send(
                f"⛔ {message.author.mention}, здесь пишут только старшие офицеры. "
                "Для регистрации нажми кнопку в закреплённом меню.",
                allowed_mentions=discord.AllowedMentions(users=True))
            from cogs.janitor import later
            later(hint, 15)
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        if after.id in _threads().values() and after.archived and not after.locked:
            try:
                await after.edit(archived=False)
            except discord.HTTPException:
                pass


async def setup(bot: commands.Bot) -> None:
    bot.add_view(RegistrationView())
    bot.add_view(ArrivalsView())
    bot.add_view(ReviewView())
    await bot.add_cog(Registration(bot))
