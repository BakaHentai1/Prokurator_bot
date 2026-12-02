"""Префектура: производственные заказы.

Создавать и брать заказы могут Фабрумы и офицеры (и администраторы).
Заказ: что нужно, куда доставить (можно номер склада из Секретариума), срок, приоритет.
Статусы: 🆕 Новый → 🙋 Взят → 🏭 В производстве → 🚚 Отправлен → ✅ Доставлен (или 🚫 Отменён).
Срочные заказы упоминают роль Фабрумов. Выполненные заказы идут в профиль исполнителей.
Очередь MPF: «Поставил в MPF» — что, где, когда готово (можно привязать к заказу).
Бот пишет в личку, когда готово, и напоминает в канале, если не забрали за 2 часа.
/префектура — закреплённая панель. Данные — в отдельном файле data/prefecture.db.
"""
import asyncio
import logging
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from cogs.consulate import has_any, is_admin, officer_roles

log = logging.getLogger("prefecture")

DB_PATH: Path = config.DATA_DIR / "prefecture.db"

STATUSES = {
    "new": ("🆕 Новый", discord.Color.blurple()),
    "taken": ("🙋 Взят", discord.Color.gold()),
    "production": ("🏭 В производстве", discord.Color.orange()),
    "shipped": ("🚚 Отправлен", discord.Color.teal()),
    "delivered": ("✅ Выполнено", discord.Color.green()),
    "cancelled": ("🔒 Закрыт", discord.Color.dark_grey()),
}
PRIORITIES = {
    "urgent": "🔴 Срочно",
    "normal": "🟡 Обычный",
    "low": "🟢 Не горит",
}
OPEN = ("new", "taken", "production", "shipped")


# ---------- база ----------

class DB:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id    INTEGER NOT NULL,
                message_id    INTEGER,
                items         TEXT    NOT NULL,
                destination   TEXT    NOT NULL DEFAULT '',
                warehouse_id  INTEGER,
                comment       TEXT    NOT NULL DEFAULT '',
                priority      TEXT    NOT NULL DEFAULT 'normal',
                deadline      INTEGER,
                author_id     INTEGER NOT NULL,
                created_at    INTEGER NOT NULL,
                status        TEXT    NOT NULL DEFAULT 'new',
                updated_at    INTEGER NOT NULL,
                overdue_noted INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS order_takers (
                order_id INTEGER NOT NULL,
                user_id  INTEGER NOT NULL,
                ts       INTEGER NOT NULL,
                PRIMARY KEY (order_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS order_log (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                user_id  INTEGER NOT NULL,
                status   TEXT    NOT NULL,
                ts       INTEGER NOT NULL
            );
            """
        )
        self.conn.commit()

    def create(self, o: dict) -> int:
        now = int(time.time())
        cur = self.conn.execute(
            "INSERT INTO orders (channel_id, items, destination, warehouse_id, comment, priority, deadline, author_id,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (o["channel_id"], o["items"], o["destination"], o["warehouse_id"], o["comment"], o["priority"],
             o["deadline"], o["author_id"], now, now))
        self.conn.commit()
        return cur.lastrowid

    def get(self, oid: int) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
        return dict(row) if row else None

    def set(self, oid: int, **fields) -> None:
        fields.setdefault("updated_at", int(time.time()))
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE orders SET {cols} WHERE id = ?", (*fields.values(), oid))
        self.conn.commit()

    def log(self, oid: int, user_id: int, status: str) -> None:
        self.conn.execute("INSERT INTO order_log (order_id, user_id, status, ts) VALUES (?, ?, ?, ?)",
                          (oid, user_id, status, int(time.time())))
        self.conn.commit()

    def take(self, oid: int, user_id: int) -> bool:
        cur = self.conn.execute("INSERT OR IGNORE INTO order_takers VALUES (?, ?, ?)", (oid, user_id, int(time.time())))
        self.conn.commit()
        return cur.rowcount > 0

    def drop(self, oid: int, user_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM order_takers WHERE order_id = ? AND user_id = ?", (oid, user_id))
        self.conn.commit()
        return cur.rowcount > 0

    def takers(self, oid: int) -> list[int]:
        return [r["user_id"] for r in self.conn.execute(
            "SELECT user_id FROM order_takers WHERE order_id = ? ORDER BY ts", (oid,))]

    def open_orders(self) -> list[dict]:
        marks = ",".join("?" * len(OPEN))
        return [dict(r) for r in self.conn.execute(
            f"SELECT * FROM orders WHERE status IN ({marks}) "
            "ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, "
            "deadline IS NULL, deadline, id", OPEN)]

    def my_orders(self, user_id: int) -> list[dict]:
        marks = ",".join("?" * len(OPEN))
        return [dict(r) for r in self.conn.execute(
            f"SELECT o.* FROM orders o JOIN order_takers t ON t.order_id = o.id "
            f"WHERE t.user_id = ? AND o.status IN ({marks}) ORDER BY o.deadline IS NULL, o.deadline", (user_id, *OPEN))]

    def delivered_count(self, user_id: int, since: int = 0) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM orders o JOIN order_takers t ON t.order_id = o.id "
            "WHERE t.user_id = ? AND o.status = 'delivered' AND o.updated_at >= ?", (user_id, since)).fetchone()[0]


db: Optional[DB] = None


def prefecture_channel_id() -> Optional[int]:
    """Канал Префектуры: где опубликована панель, иначе — где последний раз создавали заказ/MPF/объект."""
    row = db.conn.execute("SELECT value FROM meta WHERE key = 'channel_id'").fetchone()
    if row:
        return int(row[0])
    for table in ("orders", "mpf_jobs", "facilities", "gatherings"):
        try:
            r = db.conn.execute(f"SELECT channel_id FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.Error:
            continue
        if r:
            return int(r[0])
    return None


# ---------- права ----------

def is_prefect(member: discord.abc.User) -> bool:
    """Префект — глава Префектуры: здесь у него права офицера. Роль ищется по названию «Префект»."""
    return any("префект" in r.name.casefold() for r in getattr(member, "roles", []))


def is_worker(member: discord.abc.User) -> bool:
    """Фабрумы, Префект и офицеры (и администраторы)."""
    roles = set(officer_roles())
    for r in (config.FABRUM_ROLE_ID, config.PRINCEPS_ROLE_ID):
        if r:
            roles.add(r)
    return is_admin(member) or has_any(member, roles) or is_prefect(member)


def is_officer(member: discord.abc.User) -> bool:
    """Офицеры (Центурион и выше), Префект и администраторы."""
    return is_admin(member) or has_any(member, officer_roles()) or is_prefect(member)


def can_cancel(member: discord.abc.User, o: dict) -> bool:
    return member.id == o["author_id"] or is_officer(member)


async def no_rights(interaction: discord.Interaction, text: str = "⛔ Это доступно Фабрумам и офицерам.") -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


# ---------- оформление ----------

def order_link(o: dict) -> str:
    return (f"https://discord.com/channels/{config.GUILD_ID}/{o['channel_id']}"
            + (f"/{o['message_id']}" if o['message_id'] else ""))


def overdue(o: dict) -> bool:
    return o["status"] in OPEN and o["deadline"] is not None and o["deadline"] < time.time()


def short_dest(o: dict) -> str:
    """Куда — коротко, не разрывая ссылку."""
    text = destination_text(o)
    if len(text) <= 60 or text.startswith("["):
        if text.startswith("[") and "](" in text:
            label, url = text[1:].split("](", 1)
            if len(label) > 45:
                label = label[:44] + "…"
            return f"[{label}]({url}"
        return text
    return text[:59] + "…"


def destination_text(o: dict) -> str:
    text = o["destination"] or "—"
    if o["warehouse_id"]:
        try:
            from cogs import warehouses
            wh = warehouses.db.get(o["warehouse_id"]) if warehouses.db else None
            if wh:
                link = warehouses.jump_url(wh)
                place = f"№{wh['id']} · {wh['name']} — {wh['region']}" + (f" / {wh['coords']}" if wh["coords"] else "")
                text = f"[{place}]({link})" if link else place
        except Exception:
            pass
    return text


NEXT_STEP = {
    "new": ("prod", "В производство", "🏭"),
    "taken": ("prod", "В производство", "🏭"),
    "production": ("ship", "Отправлено", "🚚"),
    "shipped": ("done", "Доставлено", "✅"),
}


def order_embed(o: dict) -> discord.Embed:
    """Карточка заказа: по строчке на поле."""
    label, color = STATUSES[o["status"]]
    if overdue(o):
        color = discord.Color.red()
    takers = db.takers(o["id"])
    lines = [
        f"📦 **Что:** {o['items'][:1000]}",
        f"📍 **Куда:** {destination_text(o)}",
        f"⚡ **Приоритет:** {PRIORITIES[o['priority']]}",
        f"🧾 **Заказчик:** <@{o['author_id']}>",
        f"🙋 **Исполнители:** " + (" ".join(f"<@{u}>" for u in takers)[:600] if takers else "пока никто"),
        f"📊 **Этап:** {label}",
    ]
    if o["deadline"]:
        lines.append(f"🔴 **Просрочен:** <t:{o['deadline']}:R>" if overdue(o)
                     else f"⏳ **Срок:** <t:{o['deadline']}:R>")
    if o["comment"]:
        lines.append(f"💬 {o['comment'][:300]}")
    prio = PRIORITIES[o["priority"]].split()[0]
    return discord.Embed(title=f"{prio} Заказ №{o['id']}", description="\n".join(lines)[:4000], color=color)


def order_thread_name(o: dict) -> str:
    """«значок приоритета · куда — что»."""
    prio = PRIORITIES[o["priority"]].split()[0]
    first = o["items"].splitlines()[0] if o["items"] else ""
    return f"{prio} {o['destination'] or '—'} — {first}"[:100]


STAGE_CHOICES = ["taken", "production", "delivered"]


def card_content(o: dict) -> str:
    head = "🔴 Срочный заказ" if o["priority"] == "urgent" else "📦 Заказ"
    return f"{head} · заказчик <@{o['author_id']}>"


class OrderStage(discord.ui.DynamicItem[discord.ui.Select], template=r"ords:(?P<oid>[0-9]+)"):
    """Всплывающее меню выбора этапа заказа."""

    def __init__(self, oid: int, current: str = "new") -> None:
        options = [discord.SelectOption(label=STATUSES[st][0], value=st, default=(st == current or
                                                                               (current == "new" and st == "taken")))
                   for st in STAGE_CHOICES]
        super().__init__(discord.ui.Select(placeholder="📊 Этап заказа", options=options, row=1,
                                           custom_id=f"ords:{oid}"))
        self.oid = oid

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match, /):
        return cls(int(match["oid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await on_order_button(interaction, self.oid, "to" + interaction.data["values"][0])


class OrderButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ord:(?P<oid>[0-9]+):(?P<act>[a-z]+)"):
    def __init__(self, oid: int, act: str, label: Optional[str] = "…", emoji: Optional[str] = None,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary, row: Optional[int] = None) -> None:
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, row=row,
                                           custom_id=f"ord:{oid}:{act}"))
        self.oid = oid
        self.act = act

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(int(match["oid"]), match["act"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await on_order_button(interaction, self.oid, self.act)


FWD = {"new": "production", "taken": "production", "production": "delivered", "shipped": "delivered"}
BACK = {"production": "taken", "shipped": "production"}


def order_view(o: dict) -> Optional[discord.ui.View]:
    """Принять · Отказаться · Закрыть заказ, ниже — меню этапа."""
    if o["status"] not in OPEN:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(OrderButton(o["id"], "take", "Принять", "🙋", discord.ButtonStyle.success, 0))
    view.add_item(OrderButton(o["id"], "drop", "Отказаться", "↩️", discord.ButtonStyle.secondary, 0))
    view.add_item(OrderButton(o["id"], "cancel", "Закрыть заказ", "🔒", discord.ButtonStyle.danger, 0))
    view.add_item(OrderStage(o["id"], o["status"]))
    return view


async def on_order_button(interaction: discord.Interaction, oid: int, act: str) -> None:
    o = db.get(oid)
    if o is None or o["status"] not in OPEN:
        await interaction.response.send_message("Заказ уже закрыт.", ephemeral=True)
        return
    user = interaction.user

    if act == "cancel":
        if not can_cancel(user, o):
            await no_rights(interaction, "⛔ Закрыть заказ может заказчик или офицер.")
            return
        db.set(oid, status="cancelled")
        db.log(oid, user.id, "cancelled")
    else:
        if not is_worker(user):
            await no_rights(interaction)
            return
        takers = db.takers(oid)
        if act == "take":
            if not db.take(oid, user.id):
                await interaction.response.send_message("Вы уже взяли этот заказ.", ephemeral=True)
                return
            if o["status"] == "new":
                db.set(oid, status="taken")
            db.log(oid, user.id, "taken")
            await order_thread(interaction.client, o, user)
            if user.id != o["author_id"]:
                await dm(interaction.client, o["author_id"],
                         f"🙋 {user.display_name} взял ваш заказ №{oid}. {order_link(o)}")
        elif act == "drop":
            if not db.drop(oid, user.id):
                await interaction.response.send_message("Вы не брали этот заказ.", ephemeral=True)
                return
            if not db.takers(oid):
                db.set(oid, status="new")
            db.log(oid, user.id, "dropped")
        elif act == "stat":
            await interaction.response.defer()
            return
        else:
            if act.startswith("to"):  # выбор из меню
                new = act[2:]
                if new == "taken" and not takers and user.id == o["author_id"]:
                    new = "new"
                if new == o["status"] or (new == "taken" and o["status"] == "new"):
                    await interaction.response.defer()
                    return
            elif act == "back":
                new = BACK.get(o["status"])
                if new == "taken" and not takers:
                    new = "new"
            else:  # fwd и старые prod/ship/done
                new = FWD.get(o["status"])
            if new is None:
                await interaction.response.send_message("Дальше этапа нет.", ephemeral=True)
                return
            if user.id not in takers and user.id != o["author_id"] and not has_any(user, officer_roles()) \
                    and not is_admin(user):
                await no_rights(interaction, "⛔ Этап меняют исполнители, заказчик или офицеры. Сначала «Принять».")
                return
            if user.id not in takers and (new != "delivered" or not takers) and user.id != o["author_id"]:
                db.take(oid, user.id)  # кто двигает производство — тот исполнитель (и попадает в статистику)
            db.set(oid, status=new)
            db.log(oid, user.id, new)
            if new in ("shipped", "delivered") and user.id != o["author_id"]:
                what = "отправлен" if new == "shipped" else "доставлен"
                await dm(interaction.client, o["author_id"], f"🚚 Ваш заказ №{oid} {what}. {order_link(o)}")

    o = db.get(oid)
    schedule_orders_list(interaction.client)
    await interaction.response.edit_message(embed=order_embed(o), view=order_view(o))
    await refresh_order_card(interaction.client, o, skip_message_id=getattr(interaction.message, "id", None))
    if o["status"] in ("delivered", "cancelled"):
        await close_order_thread(interaction.client, oid, o["status"])


# ---------- приватная ветка заказа ----------

def fabrum_plus_mentions(guild: Optional[discord.Guild]) -> str:
    """Пинг всех от Фабрума и выше (и Префекта) — при новой ветке в Префектуре."""
    ids = [config.FABRUM_ROLE_ID, config.CENTURION_ROLE_ID, config.LEGATE_ROLE_ID, config.SENATE_ROLE_ID,
           config.CONSUL_ROLE_ID, config.PRINCEPS_ROLE_ID]
    if guild is not None:
        ids += [r.id for r in guild.roles if "префект" in r.name.casefold()]
    seen = []
    for i in ids:
        if i and i not in seen:
            seen.append(i)
    return " ".join(f"<@&{i}>" for i in seen)


def senior_role_ids() -> list[int]:
    return [r for r in (config.PRINCEPS_ROLE_ID, config.CONSUL_ROLE_ID) if r]


def order_thread_id(oid: int) -> Optional[int]:
    row = db.conn.execute("SELECT value FROM meta WHERE key = ?", (f"order_thread:{oid}",)).fetchone()
    return int(row[0]) if row else None


async def create_order_thread(client: discord.Client, o: dict, channel) -> None:
    """Сразу после создания заказа: приватная ветка с карточкой и кнопками.
    В ветке — заказчик, Принцепс, Консулы, Префект; исполнители добавляются, когда берут заказ."""
    if isinstance(channel, discord.Thread):
        channel = channel.parent  # заказ из ветки-панели — ветка заказа всё равно в канале Префектуры
    if channel is None or not hasattr(channel, "create_thread"):
        return
    try:
        thread = await channel.create_thread(name=order_thread_name(o), auto_archive_duration=10080,
                                             type=discord.ChannelType.public_thread, reason=f"Заказ №{o['id']}")
    except discord.HTTPException as e:
        log.warning("Ветка заказа %s не создана: %s", o["id"], e)
        return
    db.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"order_thread:{o['id']}", str(thread.id)))
    db.conn.commit()
    try:  # убрать из канала служебное «бот начал ветку»
        async for m in channel.history(limit=5):
            if m.type == discord.MessageType.thread_created and m.author.id == client.user.id:
                await m.delete()
    except discord.HTTPException:
        pass
    try:
        card = await thread.send(
            content=card_content(o),
            embed=order_embed(o), view=order_view(o),
            allowed_mentions=discord.AllowedMentions.none())
        try:  # заказчика — в ветку без пинга
            await thread.add_user(discord.Object(id=o["author_id"]))
            from cogs.warehouses import drop_added_later
            drop_added_later(thread)
        except discord.HTTPException:
            pass
        db.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"order_card:{o['id']}", str(card.id)))
        db.conn.commit()
    except discord.HTTPException:
        pass


async def order_thread(client: discord.Client, o: dict, taker: discord.abc.User) -> None:
    """Исполнитель взял заказ — добавить его в ветку."""
    tid = order_thread_id(o["id"])
    thread = client.get_channel(tid) if tid else None
    if thread is None:
        channel = client.get_channel(prefecture_channel_id() or 0)
        await create_order_thread(client, o, channel)  # старый заказ без ветки
        tid = order_thread_id(o["id"])
        thread = client.get_channel(tid) if tid else None
        if thread is None:
            return
    try:
        if thread.archived:
            await thread.edit(archived=False)
        await thread.add_user(taker)
        await thread.send(f"🙋 {taker.mention} взял заказ.", allowed_mentions=discord.AllowedMentions.none())
        from cogs.warehouses import drop_added_later
        drop_added_later(thread)
    except discord.HTTPException:
        pass


async def refresh_order_card(client: discord.Client, o: dict, skip_message_id: Optional[int] = None) -> None:
    """Обновить карточку заказа в его ветке."""
    tid = order_thread_id(o["id"])
    row = db.conn.execute("SELECT value FROM meta WHERE key = ?", (f"order_card:{o['id']}",)).fetchone()
    thread = client.get_channel(tid) if tid else None
    if thread is None or not row or int(row[0]) == skip_message_id:
        return
    try:
        await thread.get_partial_message(int(row[0])).edit(content=card_content(o), embed=order_embed(o),
                                                           view=order_view(o),
                                                           allowed_mentions=discord.AllowedMentions.none())
        if thread.name != order_thread_name(o):
            await thread.edit(name=order_thread_name(o))
    except discord.HTTPException:
        pass


async def close_order_thread(client: discord.Client, oid: int, status: str) -> None:
    tid = order_thread_id(oid)
    thread = client.get_channel(tid) if tid else None
    if thread is None:
        return
    from cogs.janitor import archive_card, later_channel
    o = db.get(oid)
    if o is not None:
        await archive_card(client, order_embed(o), "Заказ закрыт")
        if status == "delivered":  # выполненный заказ — карточка и в Префектуру
            channel = client.get_channel(prefecture_channel_id() or 0)
            if channel is not None:
                done = order_embed(o)
                done.title = f"✅ Заказ выполнен · {done.title}"
                try:
                    m = await channel.send(embed=done, allowed_mentions=discord.AllowedMentions.none())
                    db.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"order_done:{oid}", str(m.id)))
                    db.conn.commit()
                except discord.HTTPException:
                    pass
    try:
        view = discord.ui.View(timeout=None)
        view.add_item(OrderRestore(oid))
        await thread.send(f"🔒 Заказ закрыт: {STATUSES[status][0]}. Ветка удалится <t:{int(time.time()) + 15 * 60}:R> "
                          "(копия карточки — в «Инвентариуме»). Нажали случайно — жмите «↩️ Вернуть».", view=view)
        await thread.edit(locked=True)
    except discord.HTTPException:
        pass
    later_channel(thread.id, 15 * 60)


class OrderRestore(discord.ui.DynamicItem[discord.ui.Button], template=r"ordr:(?P<oid>[0-9]+)"):
    """«↩️ Вернуть» — отменить случайное закрытие заказа (пока ветка не удалена)."""

    def __init__(self, oid: int) -> None:
        super().__init__(discord.ui.Button(label="Вернуть", emoji="↩️", style=discord.ButtonStyle.primary,
                                           custom_id=f"ordr:{oid}"))
        self.oid = oid

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(int(match["oid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await restore_order(interaction, self.oid)


async def restore_order(interaction: discord.Interaction, oid: int) -> None:
    o = db.get(oid)
    if o is None or o["status"] in OPEN:
        await interaction.response.send_message("Заказ уже открыт.", ephemeral=True)
        return
    user = interaction.user
    if not (user.id == o["author_id"] or user.id in db.takers(oid) or is_officer(user)):
        await no_rights(interaction, "⛔ Вернуть заказ может заказчик, исполнитель или офицер.")
        return
    db.set(oid, status="production")  # заказ пересоздаётся заново — сразу «В производстве»
    db.log(oid, user.id, "restored")
    from cogs.janitor import cancel_later_channel
    thread = interaction.channel
    done = db.conn.execute("SELECT value FROM meta WHERE key = ?", (f"order_done:{oid}",)).fetchone()
    if done:  # убрать «Заказ выполнен» из Префектуры
        channel = interaction.client.get_channel(prefecture_channel_id() or 0)
        if channel is not None:
            try:
                await channel.get_partial_message(int(done[0])).delete()
            except discord.HTTPException:
                pass
        db.conn.execute("DELETE FROM meta WHERE key = ?", (f"order_done:{oid}",))
        db.conn.commit()
    await interaction.response.defer()
    o = db.get(oid)
    if isinstance(thread, discord.Thread):
        cancel_later_channel(thread.id)
        try:
            await thread.edit(archived=False, locked=False)
        except discord.HTTPException:
            pass
        old = db.conn.execute("SELECT value FROM meta WHERE key = ?", (f"order_card:{oid}",)).fetchone()
        for mid in ([int(old[0])] if old else []) + ([interaction.message.id] if interaction.message else []):
            try:  # старую карточку и уведомление о закрытии — убрать
                await thread.get_partial_message(mid).delete()
            except discord.HTTPException:
                pass
        try:
            card = await thread.send(
                content=f"↩️ Заказ возвращён ({user.mention}) · заказчик <@{o['author_id']}>",
                embed=order_embed(o), view=order_view(o), allowed_mentions=discord.AllowedMentions.none())
            db.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"order_card:{oid}", str(card.id)))
            db.conn.commit()
        except discord.HTTPException:
            pass
    schedule_orders_list(interaction.client)


async def dm(client: discord.Client, user_id: int, text: str) -> None:
    user = client.get_user(user_id)
    if user is None:
        return
    try:
        await user.send(text)
    except discord.HTTPException:
        pass


# ---------- создание ----------

def parse_deadline(text: str) -> Optional[int]:
    from cogs.operations import parse_start
    from cogs.profiles import parse_until
    return parse_start(text) or parse_until(text)


def find_warehouse(text: str) -> Optional[int]:
    """«№3», «склад 3», «3» → номер склада, если такой есть."""
    m = re.fullmatch(r"\s*(?:склад\s*)?[№#]?\s*(\d{1,5})\s*", text.lower())
    if not m:
        return None
    try:
        from cogs import warehouses
        wid = int(m.group(1))
        return wid if warehouses.db and warehouses.db.get(wid) else None
    except Exception:
        return None


class OrderForm(discord.ui.Modal, title="Новый производственный заказ"):
    """Что нужно · склад из списка (или место текстом) · комментарий."""

    def __init__(self, member: Optional[discord.abc.User] = None) -> None:
        super().__init__()
        self.items = discord.ui.TextInput(label="Что нужно", style=discord.TextStyle.paragraph, max_length=1000,
                                          placeholder="Например:\n100 ящиков 7.62\n20 ящиков бинтов")
        self.add_item(self.items)
        self.warehouse = None
        options = []
        try:
            from cogs import warehouses
            if warehouses.db is not None:
                ws = [w for w in warehouses.db.all() if w["status"] != "closed" and w["category"] != "vehicle"
                      and (member is None or warehouses.can_see(member, w))]
                ws.sort(key=lambda w: (w["region"].casefold(), w["name"].casefold()))
                for w in ws[:25]:
                    place = w["region"] + (f" / {w['coords']}" if w["coords"] else "")
                    cat = warehouses.CATEGORIES.get(w["category"], "")
                    icon, kind = (cat.split(" ", 1) + [""])[:2] if cat else ("📦", "")
                    options.append(discord.SelectOption(label=f"№{w['id']} {w['name']}"[:100], value=str(w["id"]),
                                                        emoji=icon, description=f"{kind} · {place}"[:100]))
        except Exception:
            options = []
        if options:
            self.warehouse = discord.ui.Select(placeholder="Выберите склад", options=options, required=False)
            self.add_item(discord.ui.Label(text="Куда доставить — склад", component=self.warehouse,
                                           description="Или впишите место ниже, если склада нет в списке"))
        self.destination = discord.ui.TextInput(
            label="…или место текстом" if options else "Куда доставить", max_length=150, required=not options,
            placeholder="Например: Deadlands / Abandoned Ward")
        self.add_item(self.destination)
        self.priority = discord.ui.Select(options=[
            discord.SelectOption(label=label, value=key, default=key == "normal") for key, label in PRIORITIES.items()])
        self.add_item(discord.ui.Label(text="Приоритет", component=self.priority))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        deadline = None
        if not is_officer(interaction.user):
            await no_rights(interaction, "⛔ Заказы создают офицеры.")
            return
        wid = int(self.warehouse.values[0]) if self.warehouse is not None and self.warehouse.values else None
        destination = self.destination.value.strip()
        if wid:
            from cogs import warehouses
            w = warehouses.db.get(wid)
            if w is not None:
                destination = f"№{w['id']} {w['name']}"
        elif not destination:
            await interaction.response.send_message("Выберите склад или впишите место доставки.", ephemeral=True)
            return
        draft = {
            "channel_id": prefecture_channel_id() or interaction.channel.id,
            "items": self.items.value.strip(),
            "destination": destination,
            "warehouse_id": wid or find_warehouse(destination),
            "comment": "",
            "priority": (self.priority.values or ["normal"])[0],
            "deadline": deadline,
            "author_id": interaction.user.id,
        }
        await interaction.response.send_message("⏳ Публикую…", ephemeral=True)
        await publish_order(interaction, draft)


async def publish_order(interaction: discord.Interaction, draft: dict) -> None:
    """Сохранить заказ, создать его ветку и обновить список (ответ уже начат)."""
    oid = db.create(draft)
    o = db.get(oid)
    db.log(oid, interaction.user.id, "new")
    await create_order_thread(interaction.client, o, interaction.channel)
    schedule_orders_list(interaction.client)
    tid = order_thread_id(oid)
    link = f" Ветка заказа: <#{tid}>" if tid else ""
    await interaction.edit_original_response(content=f"✅ Заказ №{oid} добавлен в список заказов.{link}")
    log.info("Заказ %s создан (%s)", oid, interaction.user)


class OrderSetupView(discord.ui.View):
    def __init__(self, draft: dict) -> None:
        super().__init__(timeout=900)
        from cogs.timepick import add_when
        self.draft = draft
        self.done = False
        add_when(self, "deadline", 1, 2)

    def summary(self) -> str:
        from cogs.timepick import when_text
        d = self.draft
        where = d["destination"] + (" (склад найден ✅)" if d["warehouse_id"] else "")
        return (f"🏭 **Заказ:** {d['items'][:300]}\n**Куда:** {where}\n**Приоритет:** {PRIORITIES[d['priority']]}\n"
                f"**Срок:** {when_text(self)}\n\n"
                "Выберите приоритет и срок и нажмите «Опубликовать». Срочные заказы упоминают Фабрумов.")[:2000]

    async def on_when(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.select(placeholder="Приоритет: обычный", options=[
        discord.SelectOption(label="Срочно", value="urgent", emoji="🔴"),
        discord.SelectOption(label="Обычный", value="normal", emoji="🟡"),
        discord.SelectOption(label="Не горит", value="low", emoji="🟢"),
    ], row=0)
    async def priority(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.draft["priority"] = select.values[0]
        for o in select.options:
            o.default = o.value == self.draft["priority"]
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Опубликовать", emoji="🏭", style=discord.ButtonStyle.success, row=3)
    async def publish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from cogs.timepick import when_ok, when_ts
        if self.done:
            return
        err = when_ok(self)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        self.draft["deadline"] = when_ts(self)
        if not is_officer(interaction.user):
            await no_rights(interaction, "⛔ Заказы создают офицеры.")
            return
        self.done = True
        self.stop()
        await interaction.response.edit_message(content="⏳ Публикую…", view=None)
        oid = db.create(self.draft)
        o = db.get(oid)
        db.log(oid, interaction.user.id, "new")
        await create_order_thread(interaction.client, o, interaction.channel)
        tid = order_thread_id(oid)
        if False:  # срочный пинг теперь в первом сообщении ветки
            # срочный — зовём Фабрумов в ветку (в общий чат ничего не пишем)
            thread = interaction.client.get_channel(tid)
            if thread is not None:
                try:
                    await thread.send(f"🔴 Срочный заказ! <@&{config.FABRUM_ROLE_ID}>",
                                      allowed_mentions=discord.AllowedMentions(roles=True))
                except discord.HTTPException:
                    pass
        schedule_orders_list(interaction.client)
        tid = order_thread_id(oid)
        link = f" Ветка заказа: <#{tid}>" if tid else ""
        await interaction.edit_original_response(content=f"✅ Заказ №{oid} добавлен в список заказов.{link}")
        log.info("Заказ %s создан (%s)", oid, interaction.user)


# ---------- общий список заказов (одно сообщение под панелью) ----------

_orders_task: Optional[asyncio.Task] = None
_orders_dirty = False


def schedule_orders_list(client: discord.Client, delay: float = 3) -> None:
    global _orders_task, _orders_dirty
    _orders_dirty = True
    if _orders_task and not _orders_task.done():
        return
    async def run() -> None:
        global _orders_dirty
        while _orders_dirty:
            await asyncio.sleep(delay)
            _orders_dirty = False
            try:
                await update_orders_list(client)
            except Exception:
                log.exception("Список заказов")
    try:
        _orders_task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        pass


PRIORITY_ORDER = {"urgent": 0, "normal": 1, "low": 2}


def done_stats() -> str:
    week = int(time.time()) - 7 * 86400
    total = db.conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'delivered'").fetchone()[0]
    recent = db.conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'delivered' AND updated_at >= ?",
                             (week,)).fetchone()[0]
    top = db.conn.execute("SELECT t.user_id, COUNT(*) FROM orders o JOIN order_takers t ON t.order_id = o.id "
                          "WHERE o.status = 'delivered' AND o.updated_at >= ? GROUP BY t.user_id "
                          "ORDER BY COUNT(*) DESC LIMIT 3", (week,)).fetchall()
    text = f"✅ Выполнено: {recent} за неделю · {total} всего"
    if top:
        text += "\n🏅 Лучшие за неделю: " + ", ".join(f"<@{u}> ({n})" for u, n in top)
    return text


def orders_embeds() -> list[discord.Embed]:
    items = sorted(db.open_orders(), key=lambda o: (PRIORITY_ORDER.get(o["priority"], 1), o["id"]))
    if not items:
        return [discord.Embed(title="📋 Заказы", description="Открытых заказов нет.",
                              color=discord.Color.orange())]
    blocks = []
    for o in items:  # срочность · заказ (ссылка на ветку) · этап · кто взял
        first = o["items"].splitlines()[0][:60]
        tid = order_thread_id(o["id"])
        if tid:
            first = f"[{first}](https://discord.com/channels/{config.GUILD_ID}/{tid})"
        takers = " ".join(f"<@{u}>" for u in db.takers(o["id"])) or "не взят"
        blocks.append(f"{PRIORITIES[o['priority']].split()[0]} **№{o['id']}** {first} · "
                      f"{STATUSES[o['status']][0]} · 🙋 {takers}")
    embeds, chunk = [], ""
    for b in blocks:
        if len(chunk) + len(b) + 2 > 3900:
            embeds.append(chunk)
            chunk = ""
        chunk += b + "\n"
    embeds.append(chunk)
    out = [discord.Embed(description=t.strip(), color=discord.Color.orange()) for t in embeds[:10]]
    out[0].title = f"📋 Заказы: {len(items)}"
    out[-1].set_footer(text="Список обновляется сам · нажмите на заказ — откроется его ветка")
    return out


async def lists_target(client: discord.Client):
    """Списки заказов и техники живут в ветке панели; нет ветки — в канале Префектуры."""
    thread = await panel_thread(client)
    if thread is not None:
        if getattr(thread, "archived", False):
            try:
                await thread.edit(archived=False)
            except discord.HTTPException:
                pass
        return thread
    cid = prefecture_channel_id()
    return client.get_channel(cid) if cid else None


def _orders_key(channel) -> str:
    return f"orders_list:{channel.id}" if isinstance(channel, discord.Thread) else "orders_list"


async def update_orders_list(client: discord.Client) -> None:
    channel = await lists_target(client)
    if channel is None:
        return
    embeds = orders_embeds()
    key = _orders_key(channel)
    row = db.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row:
        try:
            await channel.get_partial_message(int(row[0])).edit(embeds=embeds)
            return
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            log.warning("Список заказов не обновился: %s", e)
            return
    try:
        msg = await channel.send(embeds=embeds, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as e:
        log.warning("Список заказов не опубликован: %s", e)
        return
    db.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(msg.id)))
    db.conn.commit()


async def repost_orders_list(client: discord.Client) -> None:
    channel = await lists_target(client)
    if channel is None:
        return
    key = _orders_key(channel)
    row = db.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row:
        try:
            await channel.get_partial_message(int(row[0])).delete()
        except discord.HTTPException:
            pass
    db.conn.execute("DELETE FROM meta WHERE key = ?", (key,))
    db.conn.commit()
    await update_orders_list(client)


async def move_lists_to_thread(client: discord.Client, channel: discord.TextChannel) -> None:
    """Убрать старые таблицы заказов и техники из канала — теперь они в ветке панели."""
    try:
        from cogs import warehouses
        wdb = warehouses.db
    except Exception:
        wdb = None
    for base, key in ((db, "orders_list"), (wdb, f"list:{channel.id}")):
        if base is None:
            continue
        row = base.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if not row:
            continue
        try:
            await channel.get_partial_message(int(row[0])).delete()
        except discord.HTTPException:
            pass
        base.conn.execute("DELETE FROM meta WHERE key = ?", (key,))
        base.conn.commit()
    await update_orders_list(client)
    try:
        from cogs.warehouses import update_lists
        await update_lists(client)
    except Exception:
        log.exception("Список техники")


ORDER_ACTIONS = {
    "join": "📋 Списки",
    "open": "📋 Заказы",
    "take": "🙋 Взять заказ",
    "next": "⏩ Следующий этап",
    "drop": "↩️ Отказаться от заказа",
    "cancel": "🚫 Отменить заказ",
}


def pick_orders(member: discord.abc.User, act: str) -> list[dict]:
    items = db.open_orders()
    officer = has_any(member, officer_roles()) or is_admin(member) or is_prefect(member)
    if act == "take":
        items = [o for o in items if member.id not in db.takers(o["id"])] if is_worker(member) else []
    elif act == "next":
        items = [o for o in items if member.id in db.takers(o["id"]) or member.id == o["author_id"] or officer]
    elif act == "drop":
        items = [o for o in items if member.id in db.takers(o["id"])]
    elif act == "cancel":
        items = [o for o in items if can_cancel(member, o)]
    # "open" — все открытые
    return sorted(items, key=lambda o: (PRIORITY_ORDER.get(o["priority"], 1), o["id"]))[:25]


class OrderPickView(discord.ui.View):
    def __init__(self, act: str, items: list[dict], vehicles: Optional[list[dict]] = None) -> None:
        super().__init__(timeout=600)
        self.act = act
        options = []
        for w in (vehicles or [])[:12]:  # техника — для «Получить доступ»
            options.append(discord.SelectOption(label=f"🚜 {w['name']}"[:100], value=f"v{w['id']}",
                                                description=f"Техника · {w['region']}"[:100]))
        for o in items:
            step = f" → {NEXT_STEP[o['status']][1]}" if act == "next" else ""
            options.append(discord.SelectOption(
                label=f"№{o['id']} {o['items'].splitlines()[0]}"[:100], value=str(o["id"]),
                description=f"{STATUSES[o['status']][0]}{step} · {destination_text(o)}"[:100],
                emoji=PRIORITIES[o["priority"]].split()[0]))
        options = options[:25]
        many = act == "join"
        sel = discord.ui.Select(placeholder="Выберите (можно несколько)" if many else "Выберите заказ",
                                options=options, max_values=len(options) if many else 1)
        sel.callback = self.pick
        self.add_item(sel)

    async def pick(self, interaction: discord.Interaction) -> None:
        if self.act == "join":
            values = interaction.data["values"]
            await join_order_threads(interaction, [int(v) for v in values if not v.startswith("v")],
                                     [int(v[1:]) for v in values if v.startswith("v")])
            return
        oid = int(interaction.data["values"][0])
        o = db.get(oid)
        if o is None or o["status"] not in OPEN:
            await interaction.response.edit_message(content="Заказ уже закрыт.", view=None)
            return
        if self.act == "join":
            await join_order_threads(interaction, [int(v) for v in interaction.data["values"]])
            return
        if self.act == "open":  # карточка заказа с кнопками — видна только нажавшему
            await interaction.response.edit_message(content=None, embed=order_embed(o), view=order_view(o))
            return
        act = NEXT_STEP[o["status"]][0] if self.act == "next" else self.act
        await on_order_button(interaction, oid, act)


class OrdersResetModal(discord.ui.Modal, title="⚠️ Сброс заказов и техники"):
    confirm = discord.ui.TextInput(label="Для подтверждения напишите: СБРОС", max_length=10)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        from cogs.warehouses import can_reset
        if not can_reset(interaction.user):
            await no_rights(interaction)
            return
        if self.confirm.value.strip().upper() != "СБРОС":
            await interaction.response.send_message("Сброс отменён: подтверждение не совпало.", ephemeral=True)
            return
        await interaction.response.send_message("⏳ Сбрасываю заказы…", ephemeral=True)
        text = await reset_orders(interaction.client, interaction.user)
        await interaction.edit_original_response(content=text)


async def reset_orders(client: discord.Client, user: discord.abc.User) -> str:
    """Закрыть все открытые заказы и удалить их ветки, удалить всю технику (перед этим — резервная копия)."""
    note = ""
    try:
        from cogs.backup import send_backup
        if config.AUDIT_CHANNEL_ID:
            result = await send_backup(client, f"перед сбросом заказов ({user})")
            note = "💾 резервная копия — в «Инвентариуме»" if result.startswith("✅") else f"⚠️ {result}"
    except Exception as e:
        log.error("Копия перед сбросом заказов: %s", e)
        note = "⚠️ резервную копию сделать не удалось"
    closed = 0
    for o in db.open_orders():
        db.set(o["id"], status="cancelled")
        db.log(o["id"], user.id, "cancelled")
        closed += 1
    threads = 0
    for (key, value) in db.conn.execute("SELECT key, value FROM meta WHERE key LIKE 'order_thread:%'").fetchall():
        thread = client.get_channel(int(value))
        if thread is None:
            try:
                thread = await client.fetch_channel(int(value))
            except discord.HTTPException:
                thread = None
        if thread is not None:
            try:
                await thread.delete()
                threads += 1
            except discord.HTTPException:
                pass
            await asyncio.sleep(0.5)
        oid = key.split(":", 1)[1]
        db.conn.execute("DELETE FROM meta WHERE key IN (?, ?)", (key, f"order_card:{oid}"))
    db.conn.commit()
    schedule_orders_list(client)
    vehicles, veh_errors = 0, []
    from cogs import warehouses
    for wh in [w for w in warehouses.db.all() if w["category"] == "vehicle"]:  # техника — тоже сбрасывается
        try:
            await warehouses.delete_warehouse(client, user, wh)
        except Exception as e:
            log.exception("Сброс техники №%s", wh["id"])
            veh_errors.append(f"№{wh['id']}: {e}"[:80])
            try:  # хотя бы убрать ветку и запись
                await warehouses.delete_thread(client, wh["id"])
            except Exception:
                pass
            warehouses.db.conn.execute("DELETE FROM warehouses WHERE id = ?", (wh["id"],))
            warehouses.db.conn.commit()
        vehicles += 1
        await asyncio.sleep(0.5)
    warehouses.schedule_list(client)
    try:
        from cogs.consulate import archive
        await archive(client, f"⚠️ <t:{int(time.time())}:f> · {user.mention} выполнил **сброс Префектуры**: "
                              f"заказов закрыто — {closed}, техники удалено — {vehicles}, веток удалено — {threads}.")
    except Exception:
        pass
    return (f"✅ Префектура сброшена: заказов закрыто — **{closed}**, техники удалено — **{vehicles}**, "
            f"веток заказов удалено — **{threads}**.") + (f"\n{note}" if note else "") + (
        "\n⚠️ " + "; ".join(veh_errors) if veh_errors else "")


async def join_order_threads(interaction: discord.Interaction, oids: list[int],
                             vehicle_ids: Optional[list[int]] = None) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)
    done = []
    if vehicle_ids:
        from cogs import warehouses
        for wid in vehicle_ids:
            thread = await warehouses._get_thread(interaction.client, warehouses.thread_id(wid))
            if thread is None:
                await warehouses.publish_card(interaction.client, wid)
                thread = await warehouses._get_thread(interaction.client, warehouses.thread_id(wid))
            if thread is None:
                continue
            try:
                if thread.archived:
                    await thread.edit(archived=False)
                await thread.add_user(interaction.user)
                warehouses.drop_added_later(thread)
                done.append(f"<#{thread.id}>")
            except discord.HTTPException:
                pass
    for oid in oids:
        o = db.get(oid)
        if o is None or o["status"] not in OPEN:
            continue
        tid = order_thread_id(oid)
        thread = interaction.client.get_channel(tid) if tid else None
        if thread is None:
            await create_order_thread(interaction.client, o, interaction.client.get_channel(prefecture_channel_id() or 0))
            tid = order_thread_id(oid)
            thread = interaction.client.get_channel(tid) if tid else None
        if thread is None:
            continue
        try:
            if thread.archived:
                await thread.edit(archived=False)
            await thread.add_user(interaction.user)
            from cogs.warehouses import drop_added_later
            drop_added_later(thread)
            done.append(f"<#{thread.id}>")
        except discord.HTTPException:
            pass
    await interaction.followup.send(("🔓 Доступ открыт: " + " ".join(done)) if done else "Не удалось открыть доступ.",
                                    ephemeral=True)


async def ask_order(interaction: discord.Interaction, act: str) -> None:
    items = pick_orders(interaction.user, act)
    vehicles = []
    if act == "join":
        try:
            from cogs import warehouses
            vehicles = [w for w in warehouses.db.all() if w["category"] == "vehicle" and w["status"] != "closed"]
        except Exception:
            vehicles = []
        if items or vehicles:
            await interaction.response.send_message("**📋 Списки** — выберите заказы и технику, бот добавит вас в их ветки:",
                                                    view=OrderPickView(act, items[:13], vehicles), ephemeral=True)
            return
    if not items:
        text = {"open": "Открытых заказов нет.", "join": "Нет открытых заказов и техники.",
                "take": "Нет заказов, которые можно взять.", "drop": "Вы не взяли ни одного заказа.",
                "next": "Нет заказов, которые вы ведёте.", "cancel": "Нет заказов, которые вы можете отменить."}[act]
        await interaction.response.send_message(text, ephemeral=True)
        return
    await interaction.response.send_message(f"**{ORDER_ACTIONS[act]}** — выберите заказ:",
                                            view=OrderPickView(act, items), ephemeral=True)


def list_embed(items: list[dict], title: str) -> discord.Embed:
    lines = []
    for o in items[:20]:
        first = o["items"].splitlines()[0][:80]
        when = f" · до <t:{o['deadline']}:R>" if o["deadline"] else ""
        mark = "🔴 " if overdue(o) else ""
        lines.append(f"{mark}**№{o['id']}** {PRIORITIES[o['priority']].split()[0]} {first} — "
                     f"{STATUSES[o['status']][0]}{when} · [открыть]({order_link(o)})")
    text = "\n".join(lines) or "Открытых заказов нет."
    if len(items) > 20:
        text += f"\n…и ещё {len(items) - 20}"
    return discord.Embed(title=f"{title}: {len(items)}", description=text[:4000], color=discord.Color.orange())


# ---------- MPF: очередь массового производства ----------

class MpfDB:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS mpf_jobs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id  INTEGER NOT NULL,
                message_id  INTEGER,
                user_id     INTEGER NOT NULL,
                items       TEXT    NOT NULL,
                place       TEXT    NOT NULL DEFAULT '',
                order_id    INTEGER,
                created_at  INTEGER NOT NULL,
                ready_at    INTEGER NOT NULL,
                status      TEXT    NOT NULL DEFAULT 'queued',   -- queued / collected / cancelled
                stage       INTEGER NOT NULL DEFAULT 0,          -- 1: готово, 2: лежит 2+ ч
                closed_at   INTEGER
            );
            """
        )
        self.conn.commit()

    def create(self, j: dict) -> int:
        cur = self.conn.execute(
            "INSERT INTO mpf_jobs (channel_id, user_id, items, place, order_id, created_at, ready_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (j["channel_id"], j["user_id"], j["items"], j["place"], j["order_id"], int(time.time()), j["ready_at"]))
        self.conn.commit()
        return cur.lastrowid

    def get(self, jid: int) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM mpf_jobs WHERE id = ?", (jid,)).fetchone()
        return dict(row) if row else None

    def set(self, jid: int, **fields) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE mpf_jobs SET {cols} WHERE id = ?", (*fields.values(), jid))
        self.conn.commit()

    def queued(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM mpf_jobs WHERE status = 'queued' AND message_id IS NOT NULL ORDER BY ready_at")]


mpf: Optional[MpfDB] = None
MPF_LATE = 2 * 3600  # через столько после готовности — повторное напоминание


def mpf_link(j: dict) -> str:
    return (f"https://discord.com/channels/{config.GUILD_ID}/{j['channel_id']}"
            + (f"/{j['message_id']}" if j['message_id'] else ""))


def mpf_embed(j: dict) -> discord.Embed:
    now = time.time()
    if j["status"] == "collected":
        state, color = "📦 Забрано", discord.Color.green()
    elif j["status"] == "cancelled":
        state, color = "🚫 Отменено", discord.Color.dark_grey()
    elif j["ready_at"] <= now:
        state, color = "✅ Готово — пора забирать!", discord.Color.gold()
    else:
        state, color = "⏳ Производится", discord.Color.orange()
    e = discord.Embed(title=f"🏗️ MPF №{j['id']}", color=color)
    e.add_field(name="Что", value=j["items"][:1024], inline=False)
    if j["place"]:
        e.add_field(name="Где MPF", value=j["place"][:1024], inline=True)
    e.add_field(name="Поставил", value=f"<@{j['user_id']}>", inline=True)
    if j["status"] == "queued":
        e.add_field(name="Готово", value=f"<t:{j['ready_at']}:t> · <t:{j['ready_at']}:R>", inline=True)
    elif j["closed_at"]:
        e.add_field(name="Закрыто", value=f"<t:{j['closed_at']}:f>", inline=True)
    e.add_field(name="Статус", value=state, inline=False)
    if j["order_id"]:
        o = db.get(j["order_id"])
        if o and o["message_id"]:
            e.add_field(name="Для заказа", value=f"[№{o['id']}]({order_link(o)})", inline=True)
    return e


class MpfButton(discord.ui.DynamicItem[discord.ui.Button], template=r"mpf:(?P<jid>[0-9]+):(?P<act>[a-z]+)"):
    def __init__(self, jid: int, act: str, label: str = "…", emoji: Optional[str] = None,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary) -> None:
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"mpf:{jid}:{act}"))
        self.jid = jid
        self.act = act

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(int(match["jid"]), match["act"])

    async def callback(self, interaction: discord.Interaction) -> None:
        j = mpf.get(self.jid)
        if j is None or j["status"] != "queued":
            await interaction.response.send_message("Эта запись уже закрыта.", ephemeral=True)
            return
        if interaction.user.id != j["user_id"] and not has_any(interaction.user, officer_roles()) \
                and not is_admin(interaction.user):
            await no_rights(interaction, "⛔ Это может тот, кто поставил, или офицер.")
            return
        status = "collected" if self.act == "got" else "cancelled"
        mpf.set(j["id"], status=status, closed_at=int(time.time()))
        await interaction.response.edit_message(embed=mpf_embed(mpf.get(j["id"])), view=None)
        if status == "collected" and j["order_id"]:
            await interaction.followup.send(
                f"📦 Отмечено. Не забудьте нажать «🚚 Отправлено» на заказе №{j['order_id']}, когда повезёте.",
                ephemeral=True)


def mpf_view(j: dict) -> Optional[discord.ui.View]:
    if j["status"] != "queued":
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(MpfButton(j["id"], "got", "Забрал", "📦", discord.ButtonStyle.success))
    view.add_item(MpfButton(j["id"], "cancel", "Отменить", "🚫", discord.ButtonStyle.secondary))
    return view


class MpfForm(discord.ui.Modal, title="Поставил в MPF"):
    items = discord.ui.TextInput(label="Что поставил", style=discord.TextStyle.paragraph, max_length=500,
                                 placeholder="Например: 9 ящиков 7.62")
    place = discord.ui.TextInput(label="Где MPF (гекс / город)", max_length=100, required=False,
                                 placeholder="Например: Deadlands / Abandoned Ward")
    ready = discord.ui.TextInput(label="Готово через", max_length=20, placeholder="Например: 3ч, 2ч 30м, 45м")
    order = discord.ui.TextInput(label="Для заказа № (необязательно)", max_length=10, required=False,
                                 placeholder="Например: 12")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        from cogs.consulate import parse_duration
        if not is_worker(interaction.user):
            await no_rights(interaction)
            return
        seconds = parse_duration(self.ready.value)
        if seconds is None:
            await interaction.response.send_message("Не понял время. Примеры: `3ч`, `2ч 30м`, `45м`.", ephemeral=True)
            return
        order_id = None
        raw = re.sub(r"\D", "", self.order.value)
        if raw:
            o = db.get(int(raw))
            if o is None or o["status"] not in OPEN:
                await interaction.response.send_message(f"Открытого заказа №{raw} нет.", ephemeral=True)
                return
            order_id = o["id"]
        await interaction.response.defer(ephemeral=True, thinking=True)
        jid = mpf.create({"channel_id": interaction.channel.id, "user_id": interaction.user.id,
                          "items": self.items.value.strip(), "place": self.place.value.strip(),
                          "order_id": order_id, "ready_at": int(time.time()) + seconds})
        j = mpf.get(jid)
        try:
            message = await interaction.channel.send(embed=mpf_embed(j), view=mpf_view(j),
                                                     allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            mpf.set(jid, status="cancelled")
            await interaction.followup.send(f"Не удалось опубликовать: {e.text or e}", ephemeral=True)
            return
        mpf.set(jid, message_id=message.id)
        if order_id:  # заказ переходит в производство, поставивший — исполнитель
            db.take(order_id, interaction.user.id)
            o = db.get(order_id)
            if o["status"] in ("new", "taken"):
                db.set(order_id, status="production")
                db.log(order_id, interaction.user.id, "production")
            schedule_orders_list(interaction.client)
        await interaction.followup.send(
            f"🏗️ Записано: MPF №{jid}, готово <t:{j['ready_at']}:t> (<t:{j['ready_at']}:R>). Напомню в личку.",
            ephemeral=True)


def mpf_list_embed() -> discord.Embed:
    items = mpf.queued()
    now = time.time()
    lines = []
    for j in items[:25]:
        first = j["items"].splitlines()[0][:70]
        mark = "✅" if j["ready_at"] <= now else "⏳"
        place = f" · {j['place'][:40]}" if j["place"] else ""
        lines.append(f"{mark} **№{j['id']}** {first}{place} — <@{j['user_id']}> · <t:{j['ready_at']}:R> · "
                     f"[открыть]({mpf_link(j)})")
    text = "\n".join(lines) or "В MPF сейчас ничего не стоит."
    return discord.Embed(title=f"🏗️ Очередь MPF: {len(items)}", description=text[:4000], color=discord.Color.orange())


async def mpf_tick(client: discord.Client) -> None:
    now = time.time()
    for j in mpf.queued():
        try:
            if j["stage"] < 1 and now >= j["ready_at"]:
                mpf.set(j["id"], stage=1)
                await dm(client, j["user_id"], f"✅ MPF №{j['id']} готово — пора забирать: {j['items'][:200]}\n"
                                               f"{mpf_link(j)}")
                channel = client.get_channel(j["channel_id"])
                if channel:
                    await channel.get_partial_message(j["message_id"]).edit(embed=mpf_embed(mpf.get(j["id"])))
            elif j["stage"] < 2 and now >= j["ready_at"] + MPF_LATE:
                mpf.set(j["id"], stage=2)
                channel = client.get_channel(j["channel_id"])
                if channel:
                    from cogs.janitor import later
                    later(await channel.send(
                        f"<@{j['user_id']}> 📦 MPF №{j['id']} готово уже больше 2 часов — заберите, пожалуйста. "
                        f"{mpf_link(j)}",
                        allowed_mentions=discord.AllowedMentions(users=True)), 6 * 3600)
        except Exception:
            log.exception("Ошибка MPF %s", j["id"])


# ---------- панель ----------

class PrefecturePanel(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def add_vehicle(self, interaction: discord.Interaction) -> None:
        from cogs import warehouses
        if warehouses.db is None or not warehouses.has(interaction.user, "create"):
            await no_rights(interaction, "⛔ Добавлять технику могут Фабрумы и выше.")
            return
        await interaction.response.send_modal(warehouses.WarehouseForm(interaction.user, vehicle=True))

    async def reset_orders(self, interaction: discord.Interaction) -> None:
        from cogs.warehouses import can_reset
        if not can_reset(interaction.user):
            await no_rights(interaction, "Я же сказал не нажимай! 😤")
            return
        await interaction.response.send_modal(OrdersResetModal())

    async def join_orders(self, interaction: discord.Interaction) -> None:
        await ask_order(interaction, "join")

    async def open_orders(self, interaction: discord.Interaction) -> None:
        await ask_order(interaction, "open")

    async def take_order(self, interaction: discord.Interaction) -> None:
        await ask_order(interaction, "take")

    async def next_order(self, interaction: discord.Interaction) -> None:
        await ask_order(interaction, "next")

    async def drop_order(self, interaction: discord.Interaction) -> None:
        await ask_order(interaction, "drop")

    async def cancel_order(self, interaction: discord.Interaction) -> None:
        await ask_order(interaction, "cancel")

    @discord.ui.button(label="Новый заказ", emoji="➕", style=discord.ButtonStyle.success, custom_id="pref:new")
    async def new(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not is_officer(interaction.user):
            await no_rights(interaction, "⛔ Заказы создают офицеры. Фабрумы берут их кнопкой «Принять».")
            return
        await interaction.response.send_modal(OrderForm(interaction.user))

    @discord.ui.button(label="Открытые заказы", emoji="📋", style=discord.ButtonStyle.primary, custom_id="pref:list")
    async def open_list(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(embed=list_embed(db.open_orders(), "📋 Открытые заказы"),
                                                ephemeral=True)

    @discord.ui.button(label="Поставил в MPF", emoji="🏗️", style=discord.ButtonStyle.success, custom_id="pref:mpf",
                       row=1)
    async def mpf_add(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not is_worker(interaction.user):
            await no_rights(interaction)
            return
        await interaction.response.send_modal(MpfForm())

    @discord.ui.button(label="Очередь MPF", emoji="⏳", style=discord.ButtonStyle.primary, custom_id="pref:mpflist",
                       row=1)
    async def mpf_list(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(embed=mpf_list_embed(), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Мои заказы", emoji="🙋", style=discord.ButtonStyle.secondary, custom_id="pref:mine")
    async def mine(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(embed=list_embed(db.my_orders(interaction.user.id), "🙋 Ваши заказы"),
                                                ephemeral=True)

    @discord.ui.button(label="Объекты", emoji="🏭", style=discord.ButtonStyle.primary, custom_id="pref:fac", row=2)
    async def facilities(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from cogs.industry import fac_list_embed
        await interaction.response.send_message(embed=fac_list_embed(), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Новый объект", emoji="➕", style=discord.ButtonStyle.secondary, custom_id="pref:facnew",
                       row=2)
    async def facility_new(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from cogs.industry import FacilityForm
        if not is_officer(interaction.user):
            await no_rights(interaction, "⛔ Объекты добавляют офицеры.")
            return
        await interaction.response.send_modal(FacilityForm())

    @discord.ui.button(label="Сбор на добычу", emoji="⛏️", style=discord.ButtonStyle.success, custom_id="pref:gather",
                       row=3)
    async def gathering(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from cogs.industry import GatheringForm
        if not is_officer(interaction.user):
            await no_rights(interaction, "⛔ Сборы объявляют офицеры.")
            return
        await interaction.response.send_modal(GatheringForm())

    @discord.ui.button(label="Ресурсы", emoji="📦", style=discord.ButtonStyle.primary, custom_id="pref:res", row=3)
    async def resources(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from cogs.industry import ResourceView, res_embed
        view = ResourceView(interaction.user)
        await interaction.response.send_message(embed=res_embed(), view=view if view.children else None,
                                                ephemeral=True)


def panel_embed() -> discord.Embed:
    return discord.Embed(
        title="🏭 ПРЕФЕКТУРА",
        description="Заказы и техника (суперфтанки, эсминцы…): у каждого своя ветка, списки — ниже.",
        color=discord.Color.orange(),
    )


PANEL_THREAD_NAME = "🏛️ Панель Префектуры"
STARTER_TEXT = ("Кнопки Префектуры и списки заказов и техники — в ветке панели.\n"
                "Здесь, в канале — только оповещения о производстве.")


def _is_pref_panel(m: discord.Message, bot_id: int) -> bool:
    return m.author.id == bot_id and any(getattr(ch, "custom_id", None) == "pref:menu"
                                         for row in m.components for ch in getattr(row, "children", []))


async def _drop_pin_notices(where, bot_id: int) -> None:
    try:
        async for m in where.history(limit=10):
            if m.type in (discord.MessageType.pins_add, discord.MessageType.thread_created) and m.author.id == bot_id:
                await m.delete()
    except (discord.HTTPException, AttributeError):
        pass


async def ping_panel_thread(client: discord.Client, thread: discord.Thread) -> None:
    """Пинг ролей Префектуры в ветке панели: все, кто видит канал, попадают в ветку (пинг удаляется через минуту)."""
    mentions = fabrum_plus_mentions(thread.guild)
    if not mentions:
        return
    try:
        msg = await thread.send(f"🏛️ {mentions} — здесь панель Префектуры: заказы и техника.",
                                allowed_mentions=discord.AllowedMentions(roles=True))
        from cogs.janitor import later
        later(msg, 60)
        db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('panel_pinged', '1')")
        db.conn.commit()
    except discord.HTTPException as e:
        log.warning("Пинг в ветке панели: %s", e)


def has_fabrum_plus(member: discord.Member) -> bool:
    ids = {config.FABRUM_ROLE_ID, config.CENTURION_ROLE_ID, config.LEGATE_ROLE_ID, config.SENATE_ROLE_ID,
           config.CONSUL_ROLE_ID, config.PRINCEPS_ROLE_ID} - {0, None}
    return any(r.id in ids or "префект" in r.name.casefold() for r in member.roles)


async def panel_thread(client: discord.Client) -> Optional[discord.Thread]:
    row = db.conn.execute("SELECT value FROM meta WHERE key = 'panel_thread'").fetchone()
    if not row:
        return None
    thread = client.get_channel(int(row[0]))
    if thread is None:
        try:
            thread = await client.fetch_channel(int(row[0]))
        except discord.HTTPException:
            return None
    return thread


async def ensure_panel_link(client: discord.Client, channel: discord.TextChannel, thread: discord.Thread) -> None:
    """Закреп со ссылкой на панель больше не нужен — убрать (в ветку можно перейти и так)."""
    row = db.conn.execute("SELECT value FROM meta WHERE key = 'panel_link'").fetchone()
    if row and row[0] != "0":
        try:
            await channel.get_partial_message(int(row[0])).delete()
        except discord.HTTPException:
            pass
    db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('panel_link', '0')")
    db.conn.commit()


async def ensure_panel_thread(client: discord.Client, channel: discord.TextChannel) -> Optional[discord.Thread]:
    """Панель Префектуры живёт в отдельной ветке (первое сообщение — сама панель, ниже таблицы);
    в канале — закреплённая ссылка на ветку и оповещения."""
    from cogs.compact import prefecture_panel
    thread = await panel_thread(client)
    if thread is not None and not db.conn.execute("SELECT 1 FROM meta WHERE key = 'panel_v3'").fetchone():
        # старая ветка была открыта от сообщения — его не убрать из шапки. Пересоздаём ветку начисто.
        starter = None
        try:
            starter = await channel.fetch_message(thread.id)
        except discord.HTTPException:
            pass
        if starter is not None:
            log.info("Префектура: пересоздаю ветку панели без стартового сообщения")
            link = db.conn.execute("SELECT value FROM meta WHERE key = 'panel_link'").fetchone()
            if link and link[0] != "0":
                try:
                    await channel.get_partial_message(int(link[0])).delete()
                except discord.HTTPException:
                    pass
            for obj in (thread, starter):
                try:
                    await obj.delete()
                except discord.HTTPException as e:
                    log.warning("Префектура: не удалил %s: %s", obj, e)
            try:
                from cogs import warehouses
                warehouses.db.conn.execute("DELETE FROM meta WHERE key = ?", (f"list:{thread.id}",))
                warehouses.db.conn.commit()
            except Exception:
                pass
            db.conn.execute("DELETE FROM meta WHERE key IN ('panel_thread', 'panel_msg', 'panel_pinged', ?)",
                            (f"orders_list:{thread.id}",))
            thread = None
        db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('panel_v3', '1')")
        db.conn.commit()
    if thread is not None:
        try:
            if thread.archived:
                await thread.edit(archived=False)
            prow = db.conn.execute("SELECT value FROM meta WHERE key = 'panel_msg'").fetchone()
            if prow:
                await thread.get_partial_message(int(prow[0])).edit(embed=panel_embed(), view=prefecture_panel()())
        except discord.HTTPException as e:
            log.warning("Ветка панели Префектуры: %s", e)
        if not db.conn.execute("SELECT 1 FROM meta WHERE key = 'panel_link'").fetchone():
            try:  # старое стартовое сообщение (id = id ветки) — убрать, ветка начнётся с панели
                await channel.get_partial_message(thread.id).delete()
            except discord.HTTPException:
                pass
        await ensure_panel_link(client, channel, thread)
        if not db.conn.execute("SELECT 1 FROM meta WHERE key = 'panel_pinged'").fetchone():
            await ping_panel_thread(client, thread)  # один раз — для уже созданной ветки
        await move_lists_to_thread(client, channel)
        return thread
    try:
        thread = await channel.create_thread(name=PANEL_THREAD_NAME, auto_archive_duration=10080,
                                             type=discord.ChannelType.public_thread, reason="Панель Префектуры")
        panel = await thread.send(embed=panel_embed(), view=prefecture_panel()())
    except discord.HTTPException as e:
        log.warning("Ветка панели Префектуры не создана: %s", e)
        return None
    try:
        await panel.pin(reason="Панель Префектуры")
    except discord.HTTPException:
        pass
    try:  # старая панель прямо в канале больше не нужна
        for m in await channel.pins():
            if _is_pref_panel(m, client.user.id):
                await m.delete()
    except discord.HTTPException:
        pass
    await _drop_pin_notices(channel, client.user.id)
    await _drop_pin_notices(thread, client.user.id)
    db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('panel_thread', ?)", (str(thread.id),))
    db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('panel_msg', ?)", (str(panel.id),))
    db.conn.execute("DELETE FROM meta WHERE key = 'panel_link'")
    db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('panel_v3', '1')")
    db.conn.commit()
    log.info("Префектура: ветка панели создана (%s)", thread.id)
    await ensure_panel_link(client, channel, thread)
    await ping_panel_thread(client, thread)
    await move_lists_to_thread(client, channel)  # таблицы — в ветку, под панель
    return thread


class Prefecture(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Обновляет меню закреплённой панели (чтобы появлялись новые пункты)."""
        if getattr(self, "_panel_refreshed", False):
            return
        self._panel_refreshed = True
        cid = prefecture_channel_id()
        channel = self.bot.get_channel(cid) if cid else None
        if channel is None:
            return
        if not db.conn.execute("SELECT 1 FROM meta WHERE key = 'orders_cards_removed2'").fetchone():
            for o in [dict(r) for r in db.conn.execute("SELECT * FROM orders WHERE message_id IS NOT NULL")]:
                if o["message_id"]:
                    ch = self.bot.get_channel(o["channel_id"])
                    if ch is not None:
                        try:
                            await ch.get_partial_message(o["message_id"]).delete()
                        except discord.HTTPException:
                            pass
                        await asyncio.sleep(0.7)
                    db.conn.execute("UPDATE orders SET message_id = NULL WHERE id = ?", (o["id"],))
            db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('orders_cards_removed2', '1')")
            db.conn.commit()
        await ensure_panel_thread(self.bot, channel)
        if not db.conn.execute("SELECT 1 FROM meta WHERE key = 'order_cards_v4'").fetchone():
            db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('order_cards_v4', '1')")
            db.conn.commit()
            for o in db.open_orders():  # новые карточки в ветках заказов
                await refresh_order_card(self.bot, o)
                await asyncio.sleep(1)
        await update_orders_list(self.bot)

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        row = db.conn.execute("SELECT value FROM meta WHERE key = 'panel_thread'").fetchone()
        if row and after.id == int(row[0]) and after.archived and not after.locked:
            try:
                await after.edit(archived=False)
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Новый Фабрум (и выше): тихо добавить в ветку панели + оповещение в Префектуре."""
        if after.guild.id != config.GUILD_ID:
            return
        if has_fabrum_plus(after) and not has_fabrum_plus(before):
            thread = await panel_thread(self.bot)
            if thread is not None:
                try:
                    await thread.add_user(after)
                except discord.HTTPException as e:
                    log.warning("Не добавил %s в ветку панели: %s", after, e)
        if not config.FABRUM_ROLE_ID:
            return
        had = any(r.id == config.FABRUM_ROLE_ID for r in before.roles)
        has = any(r.id == config.FABRUM_ROLE_ID for r in after.roles)
        if had or not has:
            return
        channel_id = prefecture_channel_id()
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        thread = await panel_thread(self.bot)
        view = None
        if thread is not None:
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label="Перейти в Префектуру", emoji="🏛️", url=thread.jump_url))
        try:
            await channel.send(f"🔧 {after.mention} повышен до <@&{config.FABRUM_ROLE_ID}>! "
                               "Добро пожаловать в Префектуру — заказы и техника ждут.",
                               view=view, allowed_mentions=discord.AllowedMentions(users=True))
        except discord.HTTPException as e:
            log.error("Не удалось оповестить о новом Фабруме: %s", e)

    async def cog_load(self) -> None:
        self.ticker.start()
        self.mpf_ticker.start()

    async def cog_unload(self) -> None:
        self.ticker.cancel()
        self.mpf_ticker.cancel()

    @tasks.loop(minutes=5)
    async def ticker(self) -> None:
        """Отмечает просроченные заказы и сообщает исполнителям и заказчику."""
        for o in db.open_orders():
            if not overdue(o) or o["overdue_noted"]:
                continue
            db.set(o["id"], overdue_noted=1, updated_at=o["updated_at"])
            people = set(db.takers(o["id"])) | {o["author_id"]}
            for uid in people:
                await dm(self.bot, uid, f"🔴 Заказ №{o['id']} просрочен. {order_link(o)}")
            schedule_orders_list(self.bot)

    @tasks.loop(minutes=1)
    async def mpf_ticker(self) -> None:
        await mpf_tick(self.bot)

    @ticker.before_loop
    async def before_ticker(self) -> None:
        await self.bot.wait_until_ready()

    @mpf_ticker.before_loop
    async def before_mpf(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(name="mpf", description="Записать, что поставлено в MPF (Фабрумы и офицеры)")
    @app_commands.guild_only()
    async def mpf_cmd(self, interaction: discord.Interaction) -> None:
        if not is_worker(interaction.user):
            await no_rights(interaction)
            return
        await interaction.response.send_modal(MpfForm())

    @app_commands.command(name="заказ", description="Новый производственный заказ (офицеры)")
    @app_commands.guild_only()
    async def new_order(self, interaction: discord.Interaction) -> None:
        if not is_officer(interaction.user):
            await no_rights(interaction, "⛔ Заказы создают офицеры. Фабрумы берут их кнопкой «Принять».")
            return
        await interaction.response.send_modal(OrderForm(interaction.user))

    @app_commands.command(name="префектура", description="Опубликовать и закрепить панель Префектуры в этом канале")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def post_panel(self, interaction: discord.Interaction) -> None:
        if not is_admin(interaction.user) and not has_any(interaction.user, officer_roles()):
            await no_rights(interaction, "⛔ Недостаточно прав.")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = interaction.channel.parent if isinstance(interaction.channel, discord.Thread) else interaction.channel
        db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('channel_id', ?)", (str(channel.id),))
        link = db.conn.execute("SELECT value FROM meta WHERE key = 'panel_link'").fetchone()
        if link and link[0] != "0":
            try:
                await channel.get_partial_message(int(link[0])).delete()
            except discord.HTTPException:
                pass
        db.conn.execute("DELETE FROM meta WHERE key IN ('panel_thread', 'panel_msg', 'panel_link')")
        db.conn.commit()
        thread = await ensure_panel_thread(interaction.client, channel)
        await interaction.followup.send(f"✅ Панель — в ветке {thread.mention}." if thread
                                        else "Не удалось создать ветку панели — проверьте права бота.", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    global db, mpf
    db = DB(DB_PATH)
    mpf = MpfDB(db.conn)
    bot.add_dynamic_items(OrderButton, OrderStage, MpfButton, OrderRestore)
    bot.add_view(PrefecturePanel())
    await bot.add_cog(Prefecture(bot))
