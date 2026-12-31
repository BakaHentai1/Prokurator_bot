"""Операции Легиона.

/операция (или кнопка на панели Консулата) — форма: название, начало, место, задача,
картинка. Бот публикует пост в текущем канале с кнопками «Приду», «Опоздаю», «Не приду»
и списками ответивших.

- Время вводится в часовом поясе TZ_OFFSET (по умолчанию МСК), а показывается
  каждому в его собственном часовом поясе.
- За 30 минут до начала бот упоминает тех, кто придёт или опоздает, в чате Легиона
  (LEGION_CHAT_CHANNEL_ID).
- Через 3 часа после начала запись закрывается, итоговый список уходит в «Архивариум».
- После начала командир отмечает реальную явку кнопкой «Явка» — она идёт в профиль.
- Служебное — в меню «Управление операцией…»: редактировать, явка, итог, отменить (с подтверждением).
  Отменённую можно вернуть кнопкой под карточкой.
- Данные хранятся в отдельном файле data/operations.db; итог и мини-карта — в data/extras.json (база не менялась).
"""
import io
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from cogs import store
from cogs.util import connect_db
from cogs.consulate import archive, is_admin, out_channel

log = logging.getLogger("operations")

DB_PATH: Path = config.DATA_DIR / "operations.db"
REMIND_BEFORE = 30 * 60      # напоминание за 30 минут
CLOSE_AFTER = 3 * 3600       # запись закрывается через 3 часа после начала

ANSWERS = {
    "going": ("✅", "Приду", "Придут", discord.ButtonStyle.success),
    "late": ("⏰", "Опоздаю", "Опоздают", discord.ButtonStyle.primary),
    "no": ("❌", "Не приду", "Не придут", discord.ButtonStyle.secondary),
}
STATUS_TITLES = {"open": "", "cancelled": " · ОТМЕНЕНА", "done": " · ЗАВЕРШЕНА"}


# ---------- база ----------

def extra(oid: int) -> dict:
    """{"result": "success" | "fail" | "", "map": 0 | 1} — чего нет в базе."""
    return {"result": "", "map": 0, **store.get("op_extra", {}).get(str(oid), {})}


def set_extra(oid: int, **fields) -> None:
    data = store.get("op_extra", {})
    data[str(oid)] = {**data.get(str(oid), {}), **fields}
    store.put("op_extra", data)


class DB:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(exist_ok=True)
        self.conn = connect_db(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS operations (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id  INTEGER,
                message_id  INTEGER,
                title       TEXT    NOT NULL,
                task        TEXT    NOT NULL DEFAULT '',
                place       TEXT    NOT NULL DEFAULT '',
                image       TEXT    NOT NULL DEFAULT '',
                starts_at   INTEGER NOT NULL,
                creator_id  INTEGER NOT NULL,
                created_at  INTEGER NOT NULL,
                status      TEXT    NOT NULL DEFAULT 'open',
                reminded    INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS attendance (
                op_id     INTEGER NOT NULL,
                user_id   INTEGER NOT NULL,
                marked_by INTEGER NOT NULL,
                ts        INTEGER NOT NULL,
                PRIMARY KEY (op_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS responses (
                op_id   INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                answer  TEXT    NOT NULL,
                ts      INTEGER NOT NULL,
                PRIMARY KEY (op_id, user_id)
            );
            """
        )
        self.conn.commit()

    def create(self, o: dict) -> int:
        cur = self.conn.execute(
            "INSERT INTO operations (title, task, place, image, starts_at, creator_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (o["title"], o["task"], o["place"], o["image"], o["starts_at"], o["creator_id"], int(time.time())),
        )
        self.conn.commit()
        return cur.lastrowid

    def get(self, oid: int) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM operations WHERE id = ?", (oid,)).fetchone()
        return {**dict(row), **extra(oid)} if row else None

    def set(self, oid: int, **fields) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE operations SET {cols} WHERE id = ?", (*fields.values(), oid))
        self.conn.commit()

    def open_ops(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM operations WHERE status = 'open' AND message_id IS NOT NULL ORDER BY starts_at"
        )
        return [{**dict(r), **extra(r["id"])} for r in rows]

    def recent_cancelled(self, since: float) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM operations WHERE status = 'cancelled' AND message_id IS NOT NULL AND starts_at >= ?",
            (since,))
        return [{**dict(r), **extra(r["id"])} for r in rows]

    def answer(self, oid: int, user_id: int, answer: str) -> Optional[str]:
        row = self.conn.execute("SELECT answer FROM responses WHERE op_id = ? AND user_id = ?", (oid, user_id)).fetchone()
        self.conn.execute(
            "INSERT OR REPLACE INTO responses (op_id, user_id, answer, ts) VALUES (?, ?, ?, ?)",
            (oid, user_id, answer, int(time.time())),
        )
        self.conn.commit()
        return row["answer"] if row else None

    def set_attendance(self, oid: int, user_ids: list[int], marked_by: int) -> None:
        self.conn.execute("DELETE FROM attendance WHERE op_id = ?", (oid,))
        now = int(time.time())
        for uid in user_ids:
            self.conn.execute("INSERT OR IGNORE INTO attendance VALUES (?, ?, ?, ?)", (oid, uid, marked_by, now))
        self.conn.commit()

    def attended(self, oid: int) -> list[int]:
        return [r["user_id"] for r in self.conn.execute("SELECT user_id FROM attendance WHERE op_id = ? ORDER BY ts",
                                                         (oid,))]

    def roster(self, oid: int) -> dict[str, list[int]]:
        result: dict[str, list[int]] = {key: [] for key in ANSWERS}
        for r in self.conn.execute("SELECT * FROM responses WHERE op_id = ? ORDER BY ts", (oid,)):
            result.setdefault(r["answer"], []).append(r["user_id"])
        return result


db: Optional[DB] = None


# ---------- время ----------

def local_tz() -> timezone:
    return timezone(timedelta(hours=config.TZ_OFFSET))


def tz_name() -> str:
    names = {3: "МСК", 0: "UTC"}
    off = config.TZ_OFFSET
    if off in names:
        return names[off]
    return f"UTC{'+' if off >= 0 else ''}{off:g}"



# ---------- права ----------

def can_create_op(member: discord.abc.User) -> bool:
    """Операции объявляют Принцепс, Консулы, Сенат и Легаты (и администраторы)."""
    from cogs.consulate import can_announce
    return can_announce(member)


# ---------- оформление ----------

def op_link(o: dict) -> str:
    return (f"https://discord.com/channels/{config.GUILD_ID}/{o['channel_id']}"
            + (f"/{o['message_id']}" if o['message_id'] else ""))


def _mentions(ids: list[int], limit: int = 700) -> str:
    text = " ".join(f"<@{u}>" for u in ids)
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + " …"
    return text or "—"


def op_embed(o: dict) -> discord.Embed:
    status = o["status"]
    color = {"open": discord.Color.dark_red(), "cancelled": discord.Color.dark_grey(),
             "done": discord.Color.dark_gold()}[status]
    lines = []
    if o["task"]:
        lines.append(o["task"][:1500])
        lines.append("")
    head = f"🕒 <t:{o['starts_at']}:f> · <t:{o['starts_at']}:R>"
    if o["place"]:
        head += f"\n📍 {o['place']}"
    head += f" · 🎺 <@{o['creator_id']}>"
    lines.append(head)
    roster = db.roster(o["id"])
    for key, (emoji, _, plural, _) in ANSWERS.items():
        ids = roster.get(key, [])
        if ids or key != "no":
            lines.append(f"{emoji} **{len(ids)}** {_mentions(ids) if ids else ''}".rstrip())
    came = db.attended(o["id"])
    if came:
        lines.append(f"🎖️ Пришли **{len(came)}** {_mentions(came)}")
    result = o.get("result") or ""
    title = f"⚔️ {o['title']}" + ({"success": " · УСПЕХ", "fail": " · ПРОВАЛ"}.get(result) or STATUS_TITLES[status])
    if result == "success":
        color = discord.Color.dark_green()
    e = discord.Embed(title=title, description="\n".join(lines)[:4000], color=color)
    shot = o["image"] if (o["image"] or "").startswith(("http://", "https://", "attachment://")) else ""
    if shot:                  # свой скрин — крупно, мини-карта места (если галочка) — маленькой справа
        e.set_image(url=shot)
        if o.get("map"):
            e.set_thumbnail(url="attachment://op.jpg")
    elif o.get("map"):
        e.set_image(url="attachment://op.jpg")
    return e


class OpButton(discord.ui.DynamicItem[discord.ui.Button], template=r"op:(?P<oid>[0-9]+):(?P<act>[a-z]+)"):
    def __init__(self, oid: int, act: str, label: str = "…", emoji: Optional[str] = None,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary, row: Optional[int] = None) -> None:
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, row=row,
                                           custom_id=f"op:{oid}:{act}"))
        self.oid = oid
        self.act = act

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(int(match["oid"]), match["act"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.act == "att":
            await open_attendance(interaction, self.oid)
        elif self.act == "cancel":
            await ask_cancel(interaction, self.oid)
        elif self.act == "restore":
            await restore_op(interaction, self.oid)
        elif self.act == "result":
            await ask_result(interaction, self.oid)
        elif self.act in ANSWERS:
            await respond(interaction, self.oid, self.act)


MENU = {   # служебное — под катом, в меню «Управление операцией…»
    "edit": ("Редактировать", "✏️"),
    "att": ("Явка", "📋"),
    "result": ("Итог операции", "🏁"),
    "cancel": ("Отменить операцию", "🚫"),
}


class OpMenu(discord.ui.DynamicItem[discord.ui.Select], template=r"opm:(?P<oid>[0-9]+)"):
    def __init__(self, oid: int, acts=tuple(MENU)) -> None:
        self.oid = oid
        options = [discord.SelectOption(label=MENU[a][0], value=a, emoji=MENU[a][1]) for a in acts]
        super().__init__(discord.ui.Select(custom_id=f"opm:{oid}", placeholder="Управление операцией…",
                                           options=options, row=1))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match, /):
        return cls(int(match["oid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        act = self.item.values[0] if self.item.values else ""
        if act == "edit":
            await open_edit(interaction, self.oid)
        elif act == "att":
            await open_attendance(interaction, self.oid)
        elif act == "result":
            await ask_result(interaction, self.oid)
        elif act == "cancel":
            await ask_cancel(interaction, self.oid)


def op_view(o: dict) -> discord.ui.View:
    """Видны только ответы (приду / опоздаю / не приду); остальное — в меню под ними."""
    view = discord.ui.View(timeout=None)
    for key, (emoji, label, _, style) in ANSWERS.items():
        view.add_item(OpButton(o["id"], key, label, emoji, style, row=0))
    view.add_item(OpMenu(o["id"]))
    return view


def cancelled_view(o: dict) -> discord.ui.View:
    """Отменённая операция: можно вернуть (если отменили по ошибке)."""
    view = discord.ui.View(timeout=None)
    view.add_item(OpButton(o["id"], "restore", "Вернуть операцию", "↩️", discord.ButtonStyle.secondary))
    return view


def done_view(o: dict) -> discord.ui.View:
    """После закрытия записи остаётся только кнопка явки."""
    view = discord.ui.View(timeout=None)
    view.add_item(OpMenu(o["id"], ("edit", "att") + (() if o.get("result") else ("result",))))
    return view


# ---------- явка ----------

def can_mark(member: discord.abc.User, o: dict) -> bool:
    return member.id == o["creator_id"] or can_create_op(member)


class AttendanceView(discord.ui.View):
    """Командир отмечает, кто реально пришёл."""

    def __init__(self, o: dict, message: discord.Message) -> None:
        super().__init__(timeout=900)
        self.oid = o["id"]
        self.message = message
        roster = db.roster(o["id"])
        signed = roster["going"] + roster["late"]
        already = set(db.attended(o["id"]))
        self.chosen: set[int] = set(already) if already else set(signed)
        self.extra: set[int] = {u for u in already if u not in signed}
        if signed:
            names = {}
            guild = message.guild
            for uid in signed[:25]:
                m = guild.get_member(uid) if guild else None
                names[uid] = m.display_name if m else str(uid)
            self.signed_select.options = [
                discord.SelectOption(label=names[uid][:100], value=str(uid), default=uid in self.chosen,
                                     emoji="✅" if uid in roster["going"] else "⏰")
                for uid in signed[:25]
            ]
            self.signed_select.max_values = len(self.signed_select.options)
        else:
            self.remove_item(self.signed_select)

    def summary(self) -> str:
        people = sorted(self.chosen | self.extra)
        listed = " ".join(f"<@{u}>" for u in people) or "никто"
        return (
            "📋 **Явка на операцию.** Отметьте записавшихся, кто реально пришёл; "
            "пришедших без записи добавьте во втором списке. Затем «Сохранить».\n"
            f"Сейчас отмечено ({len(people)}): {listed}"
        )[:2000]

    @discord.ui.select(placeholder="Пришли из записавшихся", min_values=0, options=[discord.SelectOption(label="—")],
                       row=0)
    async def signed_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.chosen = {int(v) for v in select.values}
        for opt in select.options:
            opt.default = opt.value in select.values
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Пришли без записи (необязательно)", min_values=0,
                       max_values=25, row=1)
    async def extra_select(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        self.extra = {u.id for u in select.values if not u.bot}
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Сохранить явку", emoji="💾", style=discord.ButtonStyle.success, row=2)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        o = db.get(self.oid)
        if o is None or not can_mark(interaction.user, o):
            await interaction.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
            return
        people = sorted(self.chosen | self.extra)
        db.set_attendance(self.oid, people, interaction.user.id)
        self.stop()
        await interaction.response.edit_message(content=f"✅ Явка сохранена: {len(people)} чел.", view=None)
        o = db.get(self.oid)
        try:
            await self.message.edit(embed=op_embed(o))
        except discord.HTTPException:
            pass
        await archive(interaction.client,
                      f"📋 <t:{int(time.time())}:f> · {interaction.user.mention} отметил явку на операции №{o['id']} "
                      f"«{o['title']}»: {len(people)} чел. · {op_link(o)}")


async def open_attendance(interaction: discord.Interaction, oid: int) -> None:
    o = db.get(oid)
    if o is None or o["status"] == "cancelled":
        await interaction.response.send_message("Операция отменена.", ephemeral=True)
        return
    if not can_mark(interaction.user, o):
        await interaction.response.send_message("⛔ Явку отмечает командир операции.", ephemeral=True)
        return
    if time.time() < o["starts_at"] - 15 * 60:
        await interaction.response.send_message("Явку можно отметить ближе к началу операции.", ephemeral=True)
        return
    view = AttendanceView(o, interaction.message)
    await interaction.response.send_message(view.summary(), view=view, ephemeral=True)


# ---------- действия ----------

async def respond(interaction: discord.Interaction, oid: int, answer: str) -> None:
    o = db.get(oid)
    if o is None or o["status"] != "open":
        await interaction.response.send_message("Запись на эту операцию закрыта.", ephemeral=True)
        return
    previous = db.answer(oid, interaction.user.id, answer)
    emoji, label, _, _ = ANSWERS[answer]
    text = f"{emoji} Записано: **{label}**." if previous != answer else f"Вы уже отметили: {emoji} **{label}**."
    if answer in ("going", "late"):
        text += "\nЗа 30 минут до начала напомню в чате Легиона."
    await interaction.response.edit_message(embed=op_embed(o))
    await interaction.followup.send(text, ephemeral=True)


async def legion_chat(client: discord.Client, fallback_id: int) -> Optional[discord.abc.Messageable]:
    channel_id = config.LEGION_CHAT_CHANNEL_ID or fallback_id
    try:
        return client.get_channel(channel_id) or await client.fetch_channel(channel_id)
    except discord.HTTPException:
        log.error("Канал %s недоступен", channel_id)
        return None


class ResultView(discord.ui.View):
    """Итог операции: успех или провал — меняется только карточка, отдельных сообщений нет."""

    def __init__(self, oid: int, card: discord.Message) -> None:
        super().__init__(timeout=180)
        self.oid, self.card = oid, card

    async def _set(self, interaction: discord.Interaction, result: str) -> None:
        self.stop()
        o = db.get(self.oid)
        if o is None or o["status"] == "cancelled":
            return await interaction.response.edit_message(content="Операция отменена.", view=None)
        db.set(self.oid, status="done")
        set_extra(self.oid, result=result)
        o = db.get(self.oid)
        await interaction.response.edit_message(content="Итог записан.", view=None)
        try:
            await self.card.edit(embed=op_embed(o), view=done_view(o))
        except discord.HTTPException:
            pass
        await archive(interaction.client, f"🏁 <t:{int(time.time())}:f> · {interaction.user.mention}: итог операции "
                      f"№{o['id']} «{o['title']}» — {'успех' if result == 'success' else 'провал'} · {op_link(o)}")

    @discord.ui.button(label="Успех", emoji="🏆", style=discord.ButtonStyle.success)
    async def success(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set(interaction, "success")

    @discord.ui.button(label="Провал", emoji="✖️", style=discord.ButtonStyle.danger)
    async def fail(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set(interaction, "fail")


async def ask_result(interaction: discord.Interaction, oid: int) -> None:
    o = db.get(oid)
    if o is None or o["status"] == "cancelled":
        await interaction.response.send_message("Операция отменена.", ephemeral=True)
        return
    if not can_mark(interaction.user, o):
        await interaction.response.send_message("⛔ Итог ставит командир операции.", ephemeral=True)
        return
    if time.time() < o["starts_at"]:
        await interaction.response.send_message("Итог можно записать после начала операции.", ephemeral=True)
        return
    if o.get("result"):
        await interaction.response.send_message("Итог уже записан.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"Как прошла операция **{o['title']}**? Итог появится в карточке.",
        view=ResultView(oid, interaction.message), ephemeral=True)


class ConfirmCancel(discord.ui.View):
    """Отмена — только после подтверждения: случайное нажатие ничего не ломает."""

    def __init__(self, oid: int, card: discord.Message) -> None:
        super().__init__(timeout=120)
        self.oid, self.card = oid, card

    @discord.ui.button(label="Да, отменить", emoji="🚫", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await cancel_op(interaction, self.oid, self.card)

    @discord.ui.button(label="Нет, оставить", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Операция остаётся.", view=None)


def may_cancel(member, o: dict) -> bool:
    return member.id == o["creator_id"] or is_admin(member)


async def ask_cancel(interaction: discord.Interaction, oid: int) -> None:
    o = db.get(oid)
    if o is None or o["status"] != "open":
        await interaction.response.send_message("Операция уже закрыта.", ephemeral=True)
        return
    if not may_cancel(interaction.user, o):
        await interaction.response.send_message(
            "⛔ Отменить операцию может только её командир или администратор.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"Точно отменить операцию **{o['title']}**?",
        view=ConfirmCancel(oid, interaction.message), ephemeral=True)


async def restore_op(interaction: discord.Interaction, oid: int) -> None:
    """Вернуть отменённую операцию: до начала — снова открыта запись, после — «завершена» (явка сохраняется)."""
    o = db.get(oid)
    if o is None or o["status"] != "cancelled":
        await interaction.response.send_message("Операция не отменена.", ephemeral=True)
        return
    if not may_cancel(interaction.user, o):
        await interaction.response.send_message(
            "⛔ Вернуть операцию может только её командир или администратор.", ephemeral=True)
        return
    status = "open" if time.time() < o["starts_at"] + 3600 else "done"
    db.set(oid, status=status)
    o = db.get(oid)
    await interaction.response.edit_message(embed=op_embed(o), view=op_view(o) if status == "open" else done_view(o))
    await interaction.followup.send("↩️ Операция возвращена." + ("" if status == "open" else
                                    " Она уже прошла — отмечена завершённой, явка сохранена."), ephemeral=True)
    await archive(interaction.client,
                  f"↩️ <t:{int(time.time())}:f> · {interaction.user.mention} вернул операцию №{oid} "
                  f"«{o['title']}» · {op_link(o)}")


async def cancel_op(interaction: discord.Interaction, oid: int, card: discord.Message) -> None:
    o = db.get(oid)
    if o is None or o["status"] != "open":
        await interaction.response.edit_message(content="Операция уже закрыта.", view=None)
        return
    if not may_cancel(interaction.user, o):
        await interaction.response.edit_message(content="⛔ Нет прав.", view=None)
        return
    db.set(oid, status="cancelled")
    o = db.get(oid)
    await interaction.response.edit_message(content="🚫 Операция отменена. Если по ошибке — «Вернуть операцию» "
                                                    "под карточкой.", view=None)
    try:
        await card.edit(embed=op_embed(o), view=cancelled_view(o))
    except discord.HTTPException:
        pass

    roster = db.roster(oid)
    notify = roster["going"] + roster["late"]
    if notify:
        channel = await legion_chat(interaction.client, o["channel_id"])
        if channel:
            from cogs.janitor import later
            later(await channel.send(
                " ".join(f"<@{u}>" for u in notify)
                + f"\n🚫 Операция **{o['title']}** (<t:{o['starts_at']}:f>) **отменена**. {op_link(o)}",
                allowed_mentions=discord.AllowedMentions(users=True),
            ), 6 * 3600)
    await archive(interaction.client,
                  f"🚫 <t:{int(time.time())}:f> · {interaction.user.mention} отменил операцию №{oid} "
                  f"«{o['title']}» · {op_link(o)}")
    log.info("Операция %s отменена (%s)", oid, interaction.user)


async def remind(client: discord.Client, o: dict) -> None:
    roster = db.roster(o["id"])
    people = roster["going"] + roster["late"]
    channel = await legion_chat(client, o["channel_id"])
    if channel is None:
        return
    mentions = " ".join(f"<@{u}>" for u in people)
    text = (
        f"⚔️ **Операция «{o['title']}» начинается <t:{o['starts_at']}:R>** (<t:{o['starts_at']}:t>)"
        + (f" · {o['place']}" if o["place"] else "")
        + f"\n{op_link(o)}"
    )
    if mentions:
        text = mentions + "\n" + text
    else:
        text += "\nПока никто не записался."
    from cogs.janitor import later
    later(await channel.send(text[:2000], allowed_mentions=discord.AllowedMentions(users=True)),
          max(int(o["starts_at"] - time.time()), 0) + 2 * 3600)  # уберём через 2 ч после начала
    log.info("Напоминание об операции %s отправлено", o["id"])


async def finish(client: discord.Client, o: dict) -> None:
    db.set(o["id"], status="done")
    o = db.get(o["id"])
    try:
        channel = client.get_channel(o["channel_id"]) or await client.fetch_channel(o["channel_id"])
        await channel.get_partial_message(o["message_id"]).edit(embed=op_embed(o), view=done_view(o))
    except discord.HTTPException as e:
        log.error("Не удалось закрыть пост операции %s: %s", o["id"], e)
    await archive(client, f"📜 Итоги записи на операцию №{o['id']} · {op_link(o)}", op_embed(o))
    log.info("Операция %s завершена", o["id"])


# ---------- создание ----------

class OperationForm(discord.ui.Modal, title="Новая операция"):
    """Шаг 1: текст. Шаг 2 (OpSetupView): день и время из меню."""

    def __init__(self) -> None:
        super().__init__()
        self.op_title = discord.ui.TextInput(label="Название", max_length=100,
                                             placeholder="Например: Штурм Abandoned Ward")
        self.place = discord.ui.TextInput(label="Место (гекс / регион)", max_length=100, required=False,
                                          placeholder="Например: Deadlands / Abandoned Ward")
        self.task = discord.ui.TextInput(label="Цели и задачи", style=discord.TextStyle.paragraph, max_length=1500,
                                         required=False, placeholder="Что делаем, где сбор, что взять с собой")
        self.shot = discord.ui.FileUpload(required=False, max_values=1)
        self.show_map = discord.ui.Checkbox(default=False)
        for item in (self.op_title, self.place, self.task):
            self.add_item(item)
        self.add_item(discord.ui.Label(text="Скрин карты (необязательно)", description="Картинка с телефона",
                                       component=self.shot))
        self.add_item(discord.ui.Label(text="Показать место на карте",
                                       description="В «Месте» — гекс и город или квадрат: Deadlands G5k3",
                                       component=self.show_map))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not can_create_op(interaction.user):
            await interaction.response.send_message("⛔ Операции объявляют Принцепс, Консулы, Сенат и Легаты.",
                                                    ephemeral=True)
            return
        draft = {"title": self.op_title.value.strip(), "task": self.task.value.strip(),
                 "place": self.place.value.strip(), "image": "", "map": 1 if self.show_map.value else 0}
        shot = await read_shot(self.shot.values or [])
        if shot:
            draft["shot"] = shot
        view = OpSetupView(draft)
        await interaction.response.send_message(view.summary(), view=view, ephemeral=True)


def when_ts(text: str, near: int) -> int:
    """«12.12 18:00» → время; год — тот, при котором дата ближе всего к прежнему началу (31.12 ↔ 01.01)."""
    year, found = datetime.fromtimestamp(near, local_tz()).year, []
    for y in (year - 1, year, year + 1):
        try:
            found.append(datetime.strptime(f"{text.strip()} {y}", "%d.%m %H:%M %Y").replace(tzinfo=local_tz()))
        except ValueError:   # 29.02 бывает не каждый год
            pass
    if not found:
        raise ValueError(text)
    return int(min(found, key=lambda d: abs(d.timestamp() - near)).timestamp())


class EditOpModal(discord.ui.Modal, title="Редактировать операцию"):
    def __init__(self, o: dict) -> None:
        super().__init__()
        self.oid = o["id"]
        self.op_title = discord.ui.TextInput(label="Название", max_length=100, default=o["title"])
        self.place = discord.ui.TextInput(label="Место (гекс / регион)", max_length=100, required=False,
                                          default=o["place"] or None)
        self.task = discord.ui.TextInput(label="Цели и задачи", style=discord.TextStyle.paragraph, max_length=1500,
                                         required=False, default=o["task"] or None)
        start = datetime.fromtimestamp(o["starts_at"], local_tz()).strftime("%d.%m %H:%M")
        self.when = discord.ui.TextInput(label="Начало (ДД.ММ ЧЧ:ММ)", max_length=11, default=start,
                                         placeholder="12.12 18:00")
        self.shot = discord.ui.FileUpload(required=False, max_values=1)
        for item in (self.op_title, self.place, self.task, self.when):
            self.add_item(item)
        self.add_item(discord.ui.Label(text="Новый скрин карты (необязательно)",
                                       description="Не трогай — останется прежний", component=self.shot))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        o = db.get(self.oid)
        if o is None:
            return await interaction.response.send_message("Операция не найдена.", ephemeral=True)
        fields = {"title": self.op_title.value.strip() or o["title"], "place": self.place.value.strip(),
                  "task": self.task.value.strip()}
        shot = await read_shot(self.shot.values or [])
        if shot:
            fields["image"] = f"attachment://{shot[1]}"
        try:
            new = when_ts(self.when.value, o["starts_at"])
            if new // 60 != o["starts_at"] // 60:
                fields.update(starts_at=new, reminded=0)
        except ValueError:
            return await interaction.response.send_message("Время не понял. Пиши так: 12.12 18:00", ephemeral=True)
        place_changed = fields["place"] != (o["place"] or "")
        db.set(self.oid, **fields)
        o = db.get(self.oid)
        view = op_view(o) if o["status"] == "open" else done_view(o) if o["status"] == "done" else cancelled_view(o)
        kwargs = {"embed": op_embed(o), "view": view}
        if shot or (o.get("map") and place_changed):
            keep = [a for a in (interaction.message.attachments if interaction.message else [])]
            files = []
            if o.get("map") and place_changed:
                mapfile = await op_map_file(o)
                if mapfile is None:
                    set_extra(self.oid, map=0)
                    o = db.get(self.oid)
                else:
                    files.append(mapfile)
                keep = [a for a in keep if a.filename != "op.jpg"]
            if shot:
                files.append(discord.File(io.BytesIO(shot[0]), shot[1]))
                keep = [a for a in keep if not a.filename.startswith("shot")]
            kwargs["embed"] = op_embed(o)
            kwargs["attachments"] = keep + files
        await interaction.response.edit_message(**kwargs)


async def open_edit(interaction: discord.Interaction, oid: int) -> None:
    o = db.get(oid)
    if o is None:
        return await interaction.response.send_message("Операция не найдена.", ephemeral=True)
    if not may_cancel(interaction.user, o):
        return await interaction.response.send_message("⛔ Редактировать операцию может только её командир или администратор.",
                                                       ephemeral=True)
    await interaction.response.send_modal(EditOpModal(o))


class OpSetupView(discord.ui.View):
    def __init__(self, draft: dict) -> None:
        super().__init__(timeout=900)
        from cogs.timepick import add_when
        self.draft = draft
        self.done = False
        add_when(self, "start", 0, 1)

    def summary(self) -> str:
        from cogs.timepick import when_text
        return (f"⚔️ **{self.draft['title']}**\nНачало: {when_text(self)}\n\n"
                "Выберите день и время и нажмите «Объявить».")

    async def on_when(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Объявить", emoji="⚔️", style=discord.ButtonStyle.success, row=2)
    async def publish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from cogs.timepick import when_ok, when_ts
        if self.done:
            return
        err = when_ok(self)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        if not can_create_op(interaction.user):
            await interaction.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
            return
        self.done = True
        self.stop()
        await interaction.response.edit_message(content="⏳ Публикую…", view=None)
        result = await publish_op(interaction, dict(self.draft, starts_at=when_ts(self)))
        await interaction.edit_original_response(content=result)


IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")


async def read_shot(attachments) -> Optional[tuple]:
    """Загруженный скрин → (байты, имя файла shot.*) или None."""
    for a in attachments[:1]:
        ext = next((x for x in IMAGE_EXT if a.filename.lower().endswith(x)), None)
        if ext is None and (a.content_type or "").startswith("image/"):
            ext = ".png"
        if ext:
            try:
                return await a.read(), f"shot{ext}"
            except discord.HTTPException:
                return None
    return None


async def op_map_file(o: dict) -> Optional[discord.File]:
    """Мини-карта места операции (если галочка стояла и в «Месте» есть гекс)."""
    if not o.get("map") or not o.get("place"):
        return None
    try:
        from cogs.warmap import place_map
        img = await place_map(o["place"], o["title"][:30])
        return discord.File(img, "op.jpg") if img else None
    except Exception:
        log.warning("Мини-карта операции %s", o.get("id"), exc_info=True)
        return None


async def publish_op(interaction: discord.Interaction, d: dict) -> str:
    shot = d.pop("shot", None)
    target = out_channel(interaction.channel)
    oid = db.create({**d, "creator_id": interaction.user.id})
    if d.get("map"):
        set_extra(oid, map=1)
    if shot:
        db.set(oid, image=f"attachment://{shot[1]}")
    o = db.get(oid)
    ping = f"<@&{config.MEMBER_ROLE_ID}>" if config.MEMBER_ROLE_ID else None
    message = None
    for attempt in range(2):
        try:
            mapfile = await op_map_file(o)
            if mapfile is None and o.get("map"):
                set_extra(oid, map=0)   # гекс не распознан — карточка без карты
                o = db.get(oid)
            files = [mapfile] if mapfile else []
            if shot and o["image"]:
                files.append(discord.File(io.BytesIO(shot[0]), shot[1]))
            message = await target.send(
                content=ping, embed=op_embed(o), view=op_view(o), files=files,
                allowed_mentions=discord.AllowedMentions(roles=True))
            break
        except discord.HTTPException as e:
            if attempt == 0 and o["image"]:  # чаще всего ломается плохая ссылка на картинку
                db.set(oid, image="")
                o = db.get(oid)
                continue
            db.set(oid, status="cancelled")
            return f"Не удалось опубликовать: {e.text or e}"
    db.set(oid, channel_id=message.channel.id, message_id=message.id)
    o = db.get(oid)
    await archive(
        interaction.client,
        f"⚔️ <t:{int(time.time())}:f> · {interaction.user.mention} объявил операцию №{oid} "
        f"«{o['title']}» на <t:{o['starts_at']}:f>" + (f" · {o['place']}" if o["place"] else "")
        + f" · {message.jump_url}",
    )
    log.info("Операция %s объявлена (%s)", oid, interaction.user)
    return f"✅ Операция №{oid} объявлена: {message.jump_url}"


class Operations(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.ticker.start()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Отменённым за последние 3 дня — кнопку «Вернуть операцию» (раньше её не было)."""
        if getattr(self, "_restored_buttons", False):
            return
        self._restored_buttons = True
        for o in db.open_ops():   # открытые операции — новое меню «Управление операцией…»
            try:
                channel = self.bot.get_channel(o["channel_id"]) or await self.bot.fetch_channel(o["channel_id"])
                await channel.get_partial_message(o["message_id"]).edit(view=op_view(o))
            except (discord.HTTPException, TypeError):
                pass
        for o in db.recent_cancelled(time.time() - 3 * 86400):
            try:
                channel = self.bot.get_channel(o["channel_id"]) or await self.bot.fetch_channel(o["channel_id"])
                await channel.get_partial_message(o["message_id"]).edit(view=cancelled_view(o))
            except discord.HTTPException:
                pass

    async def cog_unload(self) -> None:
        self.ticker.cancel()

    @tasks.loop(minutes=1)
    async def ticker(self) -> None:
        now = time.time()
        for o in db.open_ops():
            try:
                if not o["reminded"] and o["starts_at"] - REMIND_BEFORE <= now < o["starts_at"] + 3600:
                    db.set(o["id"], reminded=1)
                    await remind(self.bot, o)
                if now >= o["starts_at"] + CLOSE_AFTER:
                    await finish(self.bot, o)
            except Exception:
                log.exception("Ошибка при обработке операции %s", o["id"])

    @ticker.before_loop
    async def before_ticker(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(name="операция", description="Объявить операцию в этом канале")
    @app_commands.guild_only()
    async def new_op(self, interaction: discord.Interaction) -> None:
        if not can_create_op(interaction.user):
            await interaction.response.send_message("⛔ Операции объявляют Принцепс, Консулы, Сенат и Легаты.", ephemeral=True)
            return
        await interaction.response.send_modal(OperationForm())


async def setup(bot: commands.Bot) -> None:
    global db
    db = DB(DB_PATH)
    bot.add_dynamic_items(OpButton, OpMenu)
    await bot.add_cog(Operations(bot))
