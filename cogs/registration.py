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
import asyncio
import re
import time
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

import config
from cogs.util import get_thread, ping_briefly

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
    return await get_thread(client, _threads().get(key), unarchive=True)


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


REG_PING_TAIL = "— Регистратум: вступить в Легион, стать союзником или варденом."


def reg_ping_ids() -> list[int]:
    """Все роли Регистратума: Плебеи, Легионеры, Союзники, Вардены и старшие офицеры."""
    ids = [config.NEWCOMER_ROLE_ID, config.MEMBER_ROLE_ID, config.ALLY_ROLE_ID, config.WARDEN_ROLE_ID]
    ids += [int(x) for x in re.findall(r"<@&(\d+)>", reviewer_mentions())]
    return [i for i in dict.fromkeys(ids) if i]


def reg_ping_text() -> str:
    return "🏛️ @everyone " + " ".join(f"<@&{i}>" for i in reg_ping_ids()) + " " + REG_PING_TAIL


async def build_registratum_top(thread) -> None:
    """Пинг всех ролей Регистратума — первым сообщением, под ним меню и кнопка для офицеров.
    Пинг висит всегда: люди держатся в ветке за счёт своей роли."""
    data = _threads()
    me = getattr(getattr(thread, "guild", None), "me", None)
    if me is not None and hasattr(thread, "history"):
        try:  # старые сообщения бота (меню, пинги, приветствия) — убрать, чтобы пинг встал наверх
            async for m in thread.history(limit=200):
                if m.author.id == me.id:
                    try:
                        await m.delete()
                    except discord.HTTPException:
                        pass
        except discord.HTTPException as e:
            log.warning("Регистратум: старые сообщения: %s", e)
    try:
        ping = await thread.send(reg_ping_text(), allowed_mentions=discord.AllowedMentions(roles=True, everyone=True))
        panel = await thread.send(embed=registratum_embed(), view=RegistrationView())
        arrivals = await thread.send("🎖️ Для старших офицеров:", view=ArrivalsView())
    except discord.HTTPException as e:
        log.error("Регистратум: верх ветки не собран: %s", e)
        return
    try:
        await panel.pin(reason="Меню Регистратума")
    except discord.HTTPException:
        pass
    data.update({"reg_ping": ping.id, "arrivals": arrivals.id, "reg_pinged": 1, "top_v1": 1, "top_v2": 1})
    _save_threads(data)
    save_greetings({})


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
    except discord.HTTPException as e:
        log.error("Ветка Регистратума не создана: %s", e)
        return client.get_channel(config.REGISTRATUM_CHANNEL_ID)
    data = _threads()
    data["registratum"] = thread.id
    _save_threads(data)
    await build_registratum_top(thread)
    await drop_forum_link(client, thread)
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
    data = _threads()
    data["principia"] = thread.id
    _save_threads(data)
    return thread


def reviewer_mentions() -> str:
    """Старшие офицеры, которые выдают роли (проверяющие + Принцепс и Консулы)."""
    ids = []
    for r in list(config.REVIEWER_ROLE_IDS) + [config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID, config.CONSUL_ROLE_ID, config.LEGATE_ROLE_ID]:
        if r and r not in ids and r != config.CENTURION_ROLE_ID:  # Центурионы заявки не принимают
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
    """Один раз: наверху — пинг всех ролей, под ним меню и кнопка «Новоприбывшие»."""
    data = _threads()
    if not data.get("top_v2"):   # v2: в пинге наверху — ещё и @everyone
        await build_registratum_top(thread)
        return
    if not data.get("arrivals"):
        try:
            msg = await thread.send("🎖️ Для старших офицеров:", view=ArrivalsView())
            data["arrivals"] = msg.id
        except discord.HTTPException as e:
            log.warning("Кнопка новоприбывших: %s", e)
    if not data.get("reg_pinged") and reviewer_mentions():
        if await ping_briefly(thread, f"🏛️ {reviewer_mentions()} — Регистратум: здесь встречают новичков."):
            data["reg_pinged"] = 1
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



async def drop_forum_link(client: discord.Client, thread=None) -> None:
    """Раньше в Форуме висело закреплённое «🏛️ Регистратум — пройди регистрацию». Больше не нужно: убрать."""
    data = _threads()
    mid = data.pop("link", None)
    from cogs.forum import forum_channel
    forum = forum_channel(client)
    if not mid:
        if forum is None or data.get("link_checked"):
            return
        try:  # id потерян — ищем среди закреплённых
            for m in await forum.pins():
                if m.author.id == client.user.id and m.embeds and m.embeds[0].title == "🏛️ Регистратум":
                    await m.delete()
        except (discord.HTTPException, AttributeError):
            pass
        data["link_checked"] = 1
        _save_threads(data)
        return
    if forum is not None:
        try:
            await forum.get_partial_message(int(mid)).delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            log.warning("Ссылка на Регистратум в Форуме не удалена: %s", e)
            return
    _save_threads(data)


PROTECT: dict[int, float] = {}   # кто только что зашёл: 5 минут чужие роли снимаются (если не выдал Регистратум)
PROTECT_TIME = 5 * 60


def release(uid: int) -> None:
    """Роль выдаёт Регистратум (заявка принята, варден) — защиту новичка снимаем."""
    PROTECT.pop(uid, None)


async def make_pleb(member: discord.Member, delay: float = 0) -> None:
    """Вошёл (или вернулся) на сервер — снять абсолютно все роли, которые бот может снять, и дать «Плебея».
    Когда человек уходит с сервера, Discord сам забирает все его роли; если их возвращает другой бот —
    снимаем снова (сразу, через 10 с, минуту и 4 минуты, и при любой выдаче в первые 5 минут)."""
    if delay:
        await asyncio.sleep(delay)
        if member.id not in PROTECT:   # роль уже выдал Регистратум — не трогаем
            return
        try:
            member = await member.guild.fetch_member(member.id)
        except discord.HTTPException:
            return
    guild = member.guild
    pleb = guild.get_role(config.NEWCOMER_ROLE_ID) if config.NEWCOMER_ROLE_ID else None
    if config.NEWCOMER_ROLE_ID and pleb is None:
        log.error("Роль «Плебей» %s не найдена", config.NEWCOMER_ROLE_ID)
    top = guild.me.top_role
    old = [r for r in member.roles if not r.is_default() and not r.managed and r < top and r != pleb]
    stuck = [r.name for r in member.roles if not r.is_default() and not r.managed and not r < top]
    if stuck:
        log.error("У %s не снять роли выше роли бота: %s — поднимите роль бота выше в настройках сервера",
                  member, ", ".join(stuck))
    try:
        if old:
            await member.remove_roles(*old, reason="Вернулся на сервер — заново через Регистратум")
            log.info("Снял роли у вернувшегося %s: %s", member, ", ".join(r.name for r in old))
        if pleb is not None and pleb not in member.roles:
            await member.add_roles(pleb, reason="Новоприбывший")
    except discord.HTTPException as e:
        log.error("Роли новичка %s: %s (роль бота должна стоять выше всех званий)", member, e)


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


async def drop_forum_greetings(client: discord.Client, registratum_channel) -> None:
    """Старые приветствия, висящие не в Регистратуме (раньше шли в Форум), — убрать."""
    keep = getattr(registratum_channel, "id", None)
    for uid, (cid, _mid) in list(load_greetings().items()):
        if cid != keep:
            await delete_greeting(client, int(uid))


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
    reviewers = set(config.REVIEWER_ROLE_IDS) - {config.CENTURION_ROLE_ID}  # Центурионы заявки не принимают
    return any(role.id in reviewers or role.id in officers for role in member.roles)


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
    interaction: discord.Interaction, kind: str, title: str, fields: list[tuple[str, str, bool]], nickname: str,
    tag: str = "",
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
                release(user.id)
                await user.add_roles(warden, reason="Стал варденом (без подтверждения)")
            await apply_tag(user, nickname, tag)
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
        "tag": clean_tag(tag),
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

    await interaction.followup.send(
        "🛡️ Готово — тебе выдана роль варденов." if auto else
        "✅ Анкета отправлена! Офицеры Легиона рассмотрят её и ответят в личные сообщения. "
        "Не закрывайте личку от участников сервера.",
        ephemeral=True,
    )


# ---------- анкета новичка ----------

class ApplicationModal(discord.ui.Modal, title="Заявка в Легион"):
    nickname = discord.ui.TextInput(label="Ник в Foxhole (до 32 символов)", min_length=2, max_length=32)
    online = discord.ui.TextInput(
        label="Часовой пояс и время онлайна",
        placeholder="Например: МСК, по вечерам 19:00–23:00",
        min_length=2,
        max_length=60,
    )
    experience = discord.ui.TextInput(
        label="Опыт в Foxhole",
        style=discord.TextStyle.paragraph,
        placeholder="Сколько часов, в каких полках/кланах были, кем любите играть (до 300 символов)",
        min_length=5,
        max_length=300,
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
    nickname = discord.ui.TextInput(label="Ник в Foxhole (до 32 символов)", min_length=2, max_length=32)
    unit = discord.ui.TextInput(
        label="Ваш полк / клан",
        placeholder="Название",
        min_length=2,
        max_length=50,
    )
    tag = discord.ui.TextInput(label="Тег клана (появится перед ником)", placeholder="Например: GA.RU",
                               max_length=8, required=False)
    position = discord.ui.TextInput(
        label="Ваша должность в нём",
        placeholder="Например: офицер, логист, рядовой",
        max_length=40,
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
                ("Тег", self.tag.value or "—", True),
                ("Должность", self.position.value, True),
            ],
            nickname=self.nickname.value,
            tag=self.tag.value,
        )


class WardenModal(discord.ui.Modal, title="Заявка вардена"):
    nickname = discord.ui.TextInput(label="Ник в Foxhole (до 32 символов)", min_length=2, max_length=32)
    unit = discord.ui.TextInput(
        label="Ваш полк / клан",
        placeholder="Название",
        max_length=50,
        required=False,
    )
    tag = discord.ui.TextInput(label="Тег клана (появится перед ником)", placeholder="Например: GA.RU",
                               max_length=8, required=False)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await submit_application(
            interaction,
            kind="warden",
            title="🛡️ Заявка вардена",
            fields=[
                ("Ник в Foxhole", self.nickname.value, True),
                ("Полк / клан", self.unit.value, True),
                ("Тег", self.tag.value or "—", True),
            ],
            nickname=self.nickname.value,
            tag=self.tag.value,
        )


def clean_tag(tag: str) -> str:
    return re.sub(r"[\[\]()<>{}|]", "", (tag or "")).strip()[:8]


async def set_nick(member: discord.Member, nickname: str) -> None:
    """Ник на сервере — как в заявке (до 32 символов)."""
    nick = (nickname or "").strip()[:32]
    if not nick or not isinstance(member, discord.Member) or member.display_name == nick:
        return
    try:
        await member.edit(nick=nick, reason="Ник из заявки в Легион")
    except discord.HTTPException as e:
        log.warning("Ник для %s не поставлен: %s (роль бота должна быть выше, право «Управлять никами»)", member, e)


async def apply_tag(member: discord.Member, nickname: str, tag: str) -> None:
    """Указал тег клана — ник на сервере «[ТЕГ] Ник» (до 32 символов)."""
    tag = clean_tag(tag)
    if not tag or not isinstance(member, discord.Member):
        return
    nick = f"[{tag}] {(nickname or member.display_name).strip()}"[:32]
    try:
        await member.edit(nick=nick, reason="Тег клана из анкеты")
    except discord.HTTPException as e:
        log.warning("Ник с тегом для %s не поставлен: %s (роль бота должна быть выше, право «Управлять никами»)",
                    member, e)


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
        """Можно сменить роль (союзник → варден и т.д.). Союзник/варден могут подать и повторно —
        тогда снимаются все роли и выдаётся союзник/варден заново. В Легион повторно — нельзя."""
        member = interaction.user
        role_ids = {r.id for r in getattr(member, "roles", [])}
        if kind == "member" and config.MEMBER_ROLE_ID and config.MEMBER_ROLE_ID in role_ids:
            await interaction.response.send_message("Вы уже состоите в Легионе. 🦅", ephemeral=True)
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
        max_length=300,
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
            return

        kind = app.get("kind", "member")
        role_id, key = role_for(kind)
        member_role = guild.get_role(role_id) if role_id else None
        if member_role is None:
            await interaction.followup.send(f"Роль не найдена. Проверьте {key} в .env.", ephemeral=True)
            return

        try:
            release(member.id)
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

        if kind in ("ally", "warden"):   # указал тег клана — «[ТЕГ] Ник»
            await apply_tag(member, app.get("nickname", ""), app.get("tag", ""))
        elif kind == "member":           # легионер — ник на сервере как в заявке
            await set_nick(member, app.get("nickname", ""))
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
        """Все роли снимаются, выдаётся Плебей + личка со ссылкой + личный пинг в Регистратуме (сразу удаляется)."""
        if member.bot or member.guild.id != config.GUILD_ID:
            return
        PROTECT[member.id] = time.time() + PROTECT_TIME
        await make_pleb(member)
        for delay in (10, 60, 240):   # вдруг роли вернул другой бот — проверить ещё раз
            asyncio.create_task(make_pleb(member, delay=delay))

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
        # в Регистратуме — личный пинг (сразу удаляется): человек держится в ветке за счёт пинга роли «Плебей»
        from cogs.util import ping_users
        if isinstance(channel, discord.Thread):
            await ping_users(channel, [member.id], "Ave, воин! Подай заявку в меню выше, чтобы получить роль")
            log.info("Позвал новичка %s (%s) в Регистратум", member, member.id)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Получил роль Регистратума — лично позвать туда; стал старшим офицером — и в Принципию.
        Пинг сразу удаляется: человек держится в ветке за счёт постоянного пинга своей роли."""
        if after.guild.id != config.GUILD_ID or {r.id for r in before.roles} == {r.id for r in after.roles}:
            return
        until = PROTECT.get(after.id)
        if until is not None:
            if time.time() > until:
                release(after.id)
            elif {r.id for r in after.roles} - {r.id for r in before.roles} - {config.NEWCOMER_ROLE_ID}:
                log.info("Новичку %s выдали роли не через Регистратум — снимаю", after)
                await make_pleb(after)
                return
        from datetime import datetime, timezone as tz
        joined = getattr(after, "joined_at", None)
        fresh = joined is not None and (datetime.now(tz.utc) - joined).total_seconds() < 60
        from cogs.util import gained, invite
        if not fresh and gained(before, after, reg_ping_ids()):   # только что зашёл — уже позван при входе
            reg = await _get_thread(self.bot, "registratum")
            if isinstance(reg, discord.Thread):
                await invite(reg, after, "здесь Регистратум")
        ids = [int(x) for x in re.findall(r"<@&(\d+)>", reviewer_mentions())]
        if gained(before, after, ids):
            pr = await _get_thread(self.bot, "principia")
            if isinstance(pr, discord.Thread):
                await invite(pr, after, "здесь Принципия: анкеты новичков")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Человек ушёл с сервера — его роли Discord забирает сам; убираем приветствие и защиту."""
        if member.guild.id == config.GUILD_ID:
            release(member.id)
            await delete_greeting(self.bot, member.id)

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
                await drop_forum_link(self.bot, thread)
                await setup_registratum_extras(self.bot, thread)
            pr = await principia(self.bot)
            if isinstance(pr, discord.Thread):
                await move_pending_to_principia(self.bot, pr)
            await drop_forum_greetings(self.bot, thread)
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
