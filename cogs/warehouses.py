"""Секретариум: учёт складов Легиона.

Как это работает:
1. /склад добавить — форма (название, гекс, регион),
   затем выбор владельца и категории, затем пароль.
2. Под панелью «Секретариума» бот ведёт одно сообщение — список складов (офицерские — в своём канале,
   если он задан; личные не показываются — их видят только владелец и высшее командование).
3. Действия — через меню панели «⋯ Ещё» с выбором склада: пароль (в личку), обновил, открыть
   (изменить, место, владелец, смена пароля,
   статус/категория, журнал. Права проверяются перед каждым действием.
4. /склад найти — поиск по названию/номеру, гексу, региону, владельцу, назначению, статусу.
5. Все действия пишутся в журнал (база data/legion.db, таблица audit_log).
6. Склад в Foxhole удаляется, если его не обновлять 50 часов. Бот хранит время
   последнего обновления (кнопка «Обновил») и напоминает за 12 ч и за 1 ч:
   обычные склады — в «Секретариум», личные — владельцу в личку.
"""
import asyncio
import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config

log = logging.getLogger("warehouses")

DB_PATH: Path = config.DATA_DIR / "legion.db"
SCHEMA_VERSION = 2

EXPIRE_HOURS = 50  # через столько часов без обновления склад удаляется игрой
# (часов с последнего обновления, номер напоминания)
REMINDERS = [(EXPIRE_HOURS - 12, 1), (EXPIRE_HOURS - 6, 2), (EXPIRE_HOURS, 3)]  # за 12 ч, за 6 ч, срок вышел

STATUSES = {
    "active": ("🟢 Активен", discord.Color.green()),
    "maintenance": ("🟡 На обслуживании", discord.Color.gold()),
    "moved": ("🔵 Перемещён", discord.Color.blue()),
    "closed": ("⚫ Закрыт", discord.Color.dark_grey()),
}
CATEGORIES = {"general": "📦 Общий", "officer": "🎖️ Офицерский", "personal": "👤 Личный", "vehicle": "🚜 Техника"}

# Права, которые можно выдавать ролям
ACTIONS = {
    "search": "Поиск складов",
    "create": "Добавление складов",
    "password": "Получение паролей",
    "officer": "Офицерские склады (видеть, создавать, пароли)",
    "edit": "Изменение любых складов",
    "set_password": "Смена паролей любых складов",
    "archive": "Закрытие и архивация",
    "audit": "Журнал аудита",
    "perms": "Настройка прав",
}

AUDIT_LABELS = {
    "create": "создал склад",
    "edit": "изменил данные",
    "move": "изменил местоположение",
    "owner": "сменил владельца",
    "password_view": "получил пароль",
    "password_change": "сменил пароль",
    "status": "сменил статус",
    "category": "сменил категорию",
    "archive": "архивировал склад",
    "reopen": "вернул склад из архива",
    "refresh": "отметил обновление склада",
    "war_reset": "закрыл склад при сбросе складов",
    "delete": "удалил склад",
    "screen": "прикрепил скриншот",
}


def default_permissions() -> dict[str, list[int]]:
    """Права по умолчанию для должностей Легиона."""
    all_but_perms = [a for a in ACTIONS if a != "perms"]
    ranks = [
        (config.PRINCEPS_ROLE_ID, list(ACTIONS)),
        (config.SENATE_ROLE_ID, all_but_perms),
        (config.CONSUL_ROLE_ID, all_but_perms),
        (config.LEGATE_ROLE_ID, ["search", "create", "password", "officer", "edit", "set_password", "audit"]),
        (config.CENTURION_ROLE_ID, ["search", "create", "password", "officer"]),
        (config.FABRUM_ROLE_ID, ["search", "create", "password", "edit", "audit"]),  # общие склады
    ]
    result: dict[str, list[int]] = {a: [] for a in ACTIONS}
    for role_id, actions in ranks:
        if role_id:
            for action in actions:
                result[action].append(role_id)
    return result


# ---------- база данных ----------

class DB:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        c = self.conn
        c.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        row = c.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        version = int(row["value"]) if row else 0
        if version < 1:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS warehouses (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    name        TEXT    NOT NULL,
                    owner_id    INTEGER NOT NULL,
                    region      TEXT    NOT NULL,
                    coords      TEXT    NOT NULL DEFAULT '',
                    password    TEXT    NOT NULL,
                    purpose     TEXT    NOT NULL DEFAULT '',
                    comment     TEXT    NOT NULL DEFAULT '',
                    category    TEXT    NOT NULL DEFAULT 'general',
                    status      TEXT    NOT NULL DEFAULT 'active',
                    channel_id  INTEGER,
                    message_id  INTEGER,
                    created_by  INTEGER NOT NULL,
                    created_at  INTEGER NOT NULL,
                    updated_at  INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts           INTEGER NOT NULL,
                    user_id      INTEGER NOT NULL,
                    warehouse_id INTEGER,
                    action       TEXT    NOT NULL,
                    details      TEXT    NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_audit_wh ON audit_log (warehouse_id);
                CREATE TABLE IF NOT EXISTS permissions (
                    action  TEXT    NOT NULL,
                    role_id INTEGER NOT NULL,
                    PRIMARY KEY (action, role_id)
                );
                """
            )
            c.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', '1')")
            c.commit()
            log.info("База складов создана: %s", DB_PATH)
        if version < 2:
            # Миграция 1 → 2: время создания в игре, последнее обновление, этап напоминаний.
            cols = {r["name"] for r in c.execute("PRAGMA table_info(warehouses)")}
            if "game_created_at" not in cols:
                c.execute("ALTER TABLE warehouses ADD COLUMN game_created_at INTEGER")
            if "refreshed_at" not in cols:
                c.execute("ALTER TABLE warehouses ADD COLUMN refreshed_at INTEGER")
            if "reminder_stage" not in cols:
                c.execute("ALTER TABLE warehouses ADD COLUMN reminder_stage INTEGER NOT NULL DEFAULT 0")
            c.execute("UPDATE warehouses SET game_created_at = created_at WHERE game_created_at IS NULL")
            c.execute("UPDATE warehouses SET refreshed_at = created_at WHERE refreshed_at IS NULL")
            c.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            c.commit()
            log.info("База складов обновлена до версии %d", SCHEMA_VERSION)
        # Сообщения-напоминания об обновлении (чтобы удалять их после обновления склада)
        c.execute("CREATE TABLE IF NOT EXISTS reminder_msgs (warehouse_id INTEGER NOT NULL, "
                  "channel_id INTEGER NOT NULL, message_id INTEGER PRIMARY KEY)")
        c.commit()
        if not c.execute("SELECT 1 FROM permissions LIMIT 1").fetchone():
            self.reset_permissions()

    # склады
    def create(self, data: dict, created_by: int) -> int:
        now = int(time.time())
        game_created = data.get("game_created_at") or now
        cur = self.conn.execute(
            "INSERT INTO warehouses (name, owner_id, region, coords, password, purpose, comment, category,"
            " status, created_by, created_at, updated_at, game_created_at, refreshed_at, reminder_stage)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, 0)",
            (
                data["name"], data["owner_id"], data["region"], data["coords"], data["password"],
                data["purpose"], data["comment"], data["category"], created_by, now, now,
                game_created, game_created,
            ),
        )
        self.conn.commit()
        return cur.lastrowid

    def get(self, wid: int) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM warehouses WHERE id = ?", (wid,)).fetchone()
        return dict(row) if row else None

    def all(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM warehouses ORDER BY id")]

    def update(self, wid: int, touch: bool = True, **fields) -> None:
        if touch:
            fields["updated_at"] = int(time.time())
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE warehouses SET {cols} WHERE id = ?", (*fields.values(), wid))
        self.conn.commit()

    # напоминания
    def add_reminder_msg(self, wid: int, channel_id: int, message_id: int) -> None:
        self.conn.execute("INSERT OR REPLACE INTO reminder_msgs VALUES (?, ?, ?)", (wid, channel_id, message_id))
        self.conn.commit()

    def pop_reminder_msgs(self, wid: int) -> list[tuple[int, int]]:
        rows = [(r["channel_id"], r["message_id"]) for r in self.conn.execute(
            "SELECT channel_id, message_id FROM reminder_msgs WHERE warehouse_id = ?", (wid,))]
        self.conn.execute("DELETE FROM reminder_msgs WHERE warehouse_id = ?", (wid,))
        self.conn.commit()
        return rows

    # журнал
    def log(self, user_id: int, wid: Optional[int], action: str, details: str = "") -> int:
        ts = int(time.time())
        self.conn.execute(
            "INSERT INTO audit_log (ts, user_id, warehouse_id, action, details) VALUES (?, ?, ?, ?, ?)",
            (ts, user_id, wid, action, details[:500]),
        )
        self.conn.commit()
        return ts

    def history(self, wid: int, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM audit_log WHERE warehouse_id = ? ORDER BY id DESC LIMIT ?", (wid, limit)
        )
        return [dict(r) for r in rows]

    # права
    def permissions(self) -> dict[str, set[int]]:
        result: dict[str, set[int]] = {a: set() for a in ACTIONS}
        for r in self.conn.execute("SELECT action, role_id FROM permissions"):
            result.setdefault(r["action"], set()).add(r["role_id"])
        return result

    def grant(self, action: str, role_id: int) -> None:
        self.conn.execute("INSERT OR IGNORE INTO permissions VALUES (?, ?)", (action, role_id))
        self.conn.commit()

    def revoke(self, action: str, role_id: int) -> None:
        self.conn.execute("DELETE FROM permissions WHERE action = ? AND role_id = ?", (action, role_id))
        self.conn.commit()

    def reset_permissions(self) -> None:
        self.conn.execute("DELETE FROM permissions")
        for action, roles in default_permissions().items():
            for role_id in roles:
                self.conn.execute("INSERT OR IGNORE INTO permissions VALUES (?, ?)", (action, role_id))
        self.conn.commit()
        log.info("Права на склады выставлены по умолчанию")


db: Optional[DB] = None


# ---------- проверка прав ----------

def has(member: discord.abc.User, action: str) -> bool:
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator or member.guild.owner_id == member.id:
        return True
    allowed = db.permissions().get(action, set())
    return any(role.id in allowed for role in member.roles)


def has_access(member: discord.abc.User) -> bool:
    """Есть хоть какое-то право в Секретариуме (Центурион и выше)."""
    return any(has(member, a) for a in ACTIONS)


def is_owner(member: discord.abc.User, wh: dict) -> bool:
    return wh["owner_id"] == member.id


def is_fabrum_plus(member: discord.abc.User) -> bool:
    """Фабрум и выше (включая Префекта)."""
    roles = {config.FABRUM_ROLE_ID, config.CENTURION_ROLE_ID, config.LEGATE_ROLE_ID, config.SENATE_ROLE_ID,
             config.CONSUL_ROLE_ID, config.PRINCEPS_ROLE_ID, *config.REVIEWER_ROLE_IDS} - {0, None}
    return is_admin(member) or any(r.id in roles or "префект" in r.name.casefold()
                                   for r in getattr(member, "roles", []))


def is_high(member: discord.abc.User) -> bool:
    """Высшее командование: Принцепс, Консулы, администраторы сервера."""
    roles = {config.PRINCEPS_ROLE_ID, config.CONSUL_ROLE_ID} - {0, None}
    return is_admin(member) or any(r.id in roles for r in getattr(member, "roles", []))


def can_see(member: discord.abc.User, wh: dict) -> bool:
    if wh["category"] == "personal":
        return is_owner(member, wh) or is_high(member)
    return wh["category"] != "officer" or is_owner(member, wh) or has(member, "officer")


def is_admin(member: discord.abc.User) -> bool:
    return isinstance(member, discord.Member) and (
        member.guild_permissions.administrator or member.guild.owner_id == member.id
    )


def can(member: discord.abc.User, wh: dict, action: str) -> bool:
    """Можно ли этому человеку сделать action с этим складом."""
    if not can_see(member, wh):
        return False
    if action in ("password", "edit", "set_password", "audit", "refresh") and is_owner(member, wh):
        return True
    # Пароль личного склада — только владельцу (и администраторам)
    if wh["category"] == "personal" and action in ("password", "set_password", "refresh"):
        return is_admin(member)
    if action == "refresh":
        return has(member, "password")
    return has(member, action)


def allowed_categories(member: discord.abc.User, wh: Optional[dict] = None) -> list[str]:
    """Какие категории человек может поставить складу."""
    personal_ok = wh is None or is_owner(member, wh) or is_admin(member)
    if wh is not None and wh["category"] == "personal" and not personal_ok:
        return []  # личный склад может перевести только владелец
    result = ["general"]  # технику создают отдельной кнопкой — склад в технику не превращается
    if has(member, "officer"):
        result.append("officer")
    if personal_ok:
        result.append("personal")
    return result


def officer_mentions(guild: Optional[discord.Guild]) -> str:
    """Офицеры для пинга: офицерские роли + все роли с правом «Офицерские склады» (+ Префекты)."""
    ids = set(thread_roles({"category": "officer"})) | set(db.permissions().get("officer", set()))
    if guild is not None:
        ids |= {r.id for r in guild.roles if "префект" in r.name.casefold()}
    ids -= {0, None, config.FABRUM_ROLE_ID, getattr(getattr(guild, "default_role", None), "id", None)}
    return " ".join(f"<@&{i}>" for i in sorted(ids))


async def category_access(client: discord.Client, old: str, wid: int, old_tid: Optional[int] = None) -> None:
    """После смены категории (ветка осталась закрытой): личный → офицерский — позвать офицеров;
    офицерский → личный — оставить в ветке только владельца."""
    wh = db.get(wid)
    if wh is None or old == wh["category"]:
        return
    thread = await _get_thread(client, thread_id(wid))
    if thread is None or getattr(thread, "type", None) != discord.ChannelType.private_thread:
        return
    try:
        if wh["category"] == "officer" and old != "officer" and thread.id == old_tid:  # ветка та же — позвать
            mentions = officer_mentions(thread.guild)
            if mentions:
                ping = await thread.send(f"🎖️ Склад стал офицерским — {mentions}",
                                         allowed_mentions=discord.AllowedMentions(roles=True))
                from cogs.janitor import later
                later(ping, 60)
        elif wh["category"] == "personal" and old == "officer":
            for m in await thread.fetch_members():
                if m.id not in (wh["owner_id"], client.user.id):
                    await thread.remove_user(discord.Object(id=m.id))
                    await asyncio.sleep(0.3)
    except discord.HTTPException as e:
        log.warning("Доступ к ветке склада №%s после смены категории: %s", wid, e)


async def deny(interaction: discord.Interaction, text: str = "⛔ Недостаточно прав для этого действия.") -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


# ---------- журнал ----------

async def audit(client: discord.Client, user: discord.abc.User, wh: dict, action: str, details: str = "") -> None:
    ts = db.log(user.id, wh["id"], action, details)
    log.info("Склад %s: %s %s %s", wh["id"], user, action, details)
    if not config.AUDIT_CHANNEL_ID:
        return
    channel = client.get_channel(config.AUDIT_CHANNEL_ID)
    if channel is None:
        return
    text = f"📜 <t:{ts}:f> · {user.mention} — {AUDIT_LABELS.get(action, action)}: склад №{wh['id']} «{wh['name']}»"
    if details:
        text += f"\n↳ {details}"
    text += "\n" + snapshot(db.get(wh["id"]) or wh)
    try:
        await channel.send(text[:2000], allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as e:
        log.error("Не удалось написать в канал журнала: %s", e)


def snapshot(w: dict) -> str:
    """Все данные склада одной строкой — копия в журнале «Инвентариума» (пароль под спойлером)."""
    place = w["region"] + (f" / {w['coords']}" if w.get("coords") else "")
    parts = [f"📦 {w['name']}", f"📍 {place}", f"👤 <@{w['owner_id']}>",
             f"🏷️ {CATEGORIES.get(w['category'], w['category'])}",
             STATUSES.get(w["status"], ("?",))[0]]
    if w.get("password"):
        parts.append(f"🔑 ||{w['password']}||")
    if w.get("game_created_at"):
        parts.append(f"🕓 создан <t:{w['game_created_at']}:f>")
    if w.get("refreshed_at"):
        parts.append(f"♻️ обновлён <t:{w['refreshed_at']}:f>")
    return "🗂️ " + " · ".join(parts)


def changes(old: dict, new: dict, labels: dict[str, str]) -> str:
    parts = []
    for key, label in labels.items():
        if (old.get(key) or "") != (new.get(key) or ""):
            parts.append(f"{label}: «{old.get(key) or '—'}» → «{new.get(key) or '—'}»")
    return "; ".join(parts)


# ---------- карточка склада ----------

def expires_at(wh: dict) -> int:
    return int(wh["refreshed_at"]) + EXPIRE_HOURS * 3600


STATUS_DOTS = {"active": "🟢", "maintenance": "🟡", "moved": "🔵", "closed": "⚫"}


def card_embed(wh: dict) -> discord.Embed:
    """Карточка склада: по строчке на каждое поле."""
    status, color = STATUSES.get(wh["status"], STATUSES["active"])
    place = wh["region"] + (f" / {wh['coords']}" if wh["coords"] else "")
    closed = wh["status"] == "closed"
    veh = wh["category"] == "vehicle"
    lines = [f"🚜 **Техника:** {wh['name']}" if veh else f"📦 **Название:** {wh['name']}",
             f"📍 **Гекс / регион:** {place}"]
    if not closed and wh["password"]:
        lines.append(f"🔑 **Пароль:** ||{wh['password']}||")
    lines.append(f"👤 **Владелец:** <@{wh['owner_id']}>")
    if wh["category"] != "vehicle":  # у техники категория очевидна
        lines.append(f"🏷️ **Категория:** {CATEGORIES.get(wh['category'], wh['category'])}")
    if wh["status"] != "active":
        lines.append(f"📊 **Статус:** {status}")
    if not closed:
        expires = expires_at(wh)
        lines.append(f"⚠️ **Срок истёк** <t:{expires}:R>" if expires <= time.time()
                     else f"⏳ **{'Доступ истечёт' if veh else 'Удалится'}:** <t:{expires}:R>")
    if wh["purpose"]:
        lines.append(f"🎯 {wh['purpose']}")
    if wh["comment"]:
        lines.append(f"💬 {wh['comment'][:200]}")
    title = f"{STATUS_DOTS.get(wh['status'], '')} №{wh['id']} · {wh['name']}"
    return discord.Embed(title=title, description="\n".join(lines), color=color)


# Действия в меню «⋯ Ещё»
MENU_OPEN = [
    ("edit", "Изменить (название, место, пароль, владелец, категория)", "✏️"),
    ("log", "Журнал", "📜"),
]
MENU_CLOSED = [
    ("log", "Журнал", "📜"),
]
MENU_VERSION = "3"  # меняется, когда в меню карточки добавляются пункты — старые карточки обновятся при запуске


class CardButton(discord.ui.DynamicItem[discord.ui.Button], template=r"wh:(?P<action>[a-z]+):(?P<wid>[0-9]+)"):
    """Кнопка карточки склада. Работает и после перезапуска бота (в том числе на старых карточках)."""

    def __init__(
        self,
        action: str,
        wid: int,
        label: str = "…",
        emoji: Optional[str] = None,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        row: Optional[int] = None,
    ) -> None:
        super().__init__(
            discord.ui.Button(label=label, emoji=emoji, style=style, row=row, custom_id=f"wh:{action}:{wid}")
        )
        self.action = action
        self.wid = wid

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(match["action"], int(match["wid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await on_card_button(interaction, self.action, self.wid)


class CardMenu(discord.ui.DynamicItem[discord.ui.Select], template=r"whm:(?P<wid>[0-9]+)"):
    """Меню «⋯ Ещё» на карточке склада."""

    def __init__(self, wid: int, closed: bool = False) -> None:
        options = [discord.SelectOption(label=label, value=action, emoji=emoji)
                   for action, label, emoji in (MENU_CLOSED if closed else MENU_OPEN)]
        super().__init__(discord.ui.Select(placeholder="⋯ Ещё", options=options, custom_id=f"whm:{wid}"))
        self.wid = wid

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match, /):
        menu = cls(int(match["wid"]))
        menu.item.options = item.options
        return menu

    async def callback(self, interaction: discord.Interaction) -> None:
        action = interaction.data.get("values", [""])[0]
        await on_card_button(interaction, action, self.wid)


def card_view(wh: dict) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    if wh["status"] != "closed":
        view.add_item(CardButton("refresh", wh["id"], "Обновить", "♻️", discord.ButtonStyle.primary, 0))
        view.add_item(CardButton("edit", wh["id"], "Изменить", "✏️", discord.ButtonStyle.secondary, 0))
    view.add_item(CardButton("log", wh["id"], "Журнал", "📜", discord.ButtonStyle.secondary, 0))
    view.add_item(CardButton("delete", wh["id"], "Удалить", "🗑️", discord.ButtonStyle.danger, 0))
    return view


def vehicle_channel_id() -> int:
    """Техника живёт в Префектуре."""
    try:
        from cogs.prefecture import prefecture_channel_id
        return prefecture_channel_id() or config.SECRETARIUM_CHANNEL_ID
    except Exception:
        return config.SECRETARIUM_CHANNEL_ID


def target_channel_id(wh: dict) -> int:
    if wh["category"] == "vehicle":
        return vehicle_channel_id()
    if wh["category"] == "officer" and config.OFFICER_WAREHOUSE_CHANNEL_ID:
        return config.OFFICER_WAREHOUSE_CHANNEL_ID
    return config.SECRETARIUM_CHANNEL_ID


def jump_url(wh: dict) -> Optional[str]:
    try:
        tid = thread_id(wh["id"])
    except Exception:
        tid = None
    if tid:
        return f"https://discord.com/channels/{config.GUILD_ID}/{tid}"
    if wh.get("channel_id") and wh.get("message_id"):
        return f"https://discord.com/channels/{config.GUILD_ID}/{wh['channel_id']}/{wh['message_id']}"
    return None


# ---------- ветка склада: своя ветка с карточкой и кнопками ----------

def _meta_get(key: str) -> Optional[str]:
    row = db.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _meta_set(key: str, value: Optional[str]) -> None:
    if value is None:
        db.conn.execute("DELETE FROM meta WHERE key = ?", (key,))
    else:
        db.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
    db.conn.commit()


def thread_id(wid: int) -> Optional[int]:
    v = _meta_get(f"wh_thread:{wid}")
    return int(v) if v else None


def thread_name(wh: dict) -> str:
    """«значок категории · место · название», например «🎖️ Deadlands / Pit — Склад 1»."""
    icon = CATEGORIES.get(wh["category"], "📦").split()[0]
    place = wh["region"] + (f" / {wh['coords']}" if wh.get("coords") else "")
    return f"{icon} {place} — {wh['name']}"[:100]


async def _get_thread(client: discord.Client, tid: Optional[int]):
    if not tid:
        return None
    thread = client.get_channel(tid)
    if thread is None:
        try:
            thread = await client.fetch_channel(tid)
        except discord.HTTPException:
            return None
    return thread


async def _drop_system_message(channel) -> None:
    """Убрать из канала служебное «бот начал ветку»."""
    try:
        async for m in channel.history(limit=5):
            if m.type == discord.MessageType.thread_created and m.author.id == channel.guild.me.id:
                await m.delete()
    except (discord.HTTPException, AttributeError):
        pass


def thread_roles(wh: dict) -> set[int]:
    """Кого добавлять в ветку склада."""
    command = {config.PRINCEPS_ROLE_ID, config.CONSUL_ROLE_ID}
    if wh["category"] == "personal":
        return command - {0, None}
    officers = command | {config.SENATE_ROLE_ID, config.LEGATE_ROLE_ID, config.CENTURION_ROLE_ID,
                          *config.REVIEWER_ROLE_IDS}
    if wh["category"] != "officer":
        officers.add(config.FABRUM_ROLE_ID)
    return officers - {0, None}


async def _add_people(thread, wh: dict, mark: str) -> None:
    people = {wh["owner_id"]}  # личный склад: в ветку — только владелец
    for uid in people:
        try:
            await thread.add_user(discord.Object(id=uid))
        except discord.HTTPException:
            pass
        await asyncio.sleep(0.3)
    drop_added_later(thread)
    _meta_set(f"wh_joined:{wh['id']}", mark)


async def add_command(thread, wh: dict) -> None:
    """Добавить в ветку (без пинга) владельца и нужные звания — ветка появится у них слева.
    Личный склад — командование; офицерский — офицеры; общий — офицеры и Фабрумы. Идёт в фоне."""
    if wh["category"] != "personal":
        return  # публичную ветку и так видят все, у кого есть доступ к каналу (🧵 «Ветки»)
    mark = f"{thread.id}:v2:{wh['category']}"
    if _meta_get(f"wh_joined:{wh['id']}") in (mark, mark + ":busy"):
        return
    _meta_set(f"wh_joined:{wh['id']}", mark + ":busy")
    asyncio.get_running_loop().create_task(_add_people(thread, wh, mark))


async def delete_thread(client: discord.Client, wid: int) -> None:
    thread = await _get_thread(client, thread_id(wid))
    if thread is not None:
        try:
            await thread.delete()
        except discord.HTTPException:
            pass
    _meta_set(f"wh_thread:{wid}", None)
    _meta_set(f"wh_card:{wid}", None)


async def publish_card(client: discord.Client, wid: int) -> Optional[str]:
    """Карточка склада живёт в его ветке (личные — в закрытой ветке владельца и командования).
    Обновляет карточку, при необходимости создаёт ветку; обновляет общий список."""
    wh = db.get(wid)
    if wh is None:
        return None
    if wh["message_id"]:  # старая карточка в канале — убрать
        old = client.get_channel(wh["channel_id"]) if wh["channel_id"] else None
        if old is not None:
            try:
                await old.get_partial_message(wh["message_id"]).delete()
            except discord.HTTPException:
                pass
        db.update(wid, touch=False, message_id=None)
    schedule_list(client)

    personal = wh["category"] == "personal"
    private = personal or wh["category"] == "officer"  # офицерский — закрытая ветка: только офицеры
    target = client.get_channel(target_channel_id(wh))
    thread = await _get_thread(client, thread_id(wid))
    if thread is not None and (thread.parent_id != target_channel_id(wh)
                               or (thread.type == discord.ChannelType.private_thread) != private):
        await delete_thread(client, wid)  # сменилась категория — ветка нужна другая
        thread = None

    if wh["status"] == "closed":
        if thread is not None:
            try:
                await thread.edit(archived=True, locked=True)
            except discord.HTTPException:
                pass
        return None

    embed, view = card_embed(wh), card_view(wh)
    try:
        if thread is not None:
            if thread.archived or thread.locked:
                await thread.edit(archived=False, locked=False)
            if thread.name != thread_name(wh):
                await thread.edit(name=thread_name(wh))
                drop_added_later(thread, delay=5)
            await add_command(thread, wh)
            card = _meta_get(f"wh_card:{wid}")
            if card:
                try:
                    await thread.get_partial_message(int(card)).edit(embed=embed, view=view)
                    return None
                except discord.NotFound:
                    pass
            msg = await thread.send(embed=embed, view=view)
            _meta_set(f"wh_card:{wid}", str(msg.id))
            return None

        if target is None:
            return "⚠️ Канал для складов не найден — проверьте настройки бота."
        if private:
            thread = await target.create_thread(name=thread_name(wh), auto_archive_duration=10080,
                                                type=discord.ChannelType.private_thread, invitable=False,
                                                reason=f"Склад №{wid}")
        else:
            thread = await target.create_thread(name=thread_name(wh), auto_archive_duration=10080,
                                                type=discord.ChannelType.public_thread, reason=f"Склад №{wid}")
        _meta_set(f"wh_thread:{wid}", str(thread.id))
        if not private:
            await _drop_system_message(target)
        await add_command(thread, wh)
        intro = f"<@{wh['owner_id']}>"
        roles_ping = False
        if personal:
            intro += "\n🔒 Личный склад — ветку видит только владелец."
        elif private:
            intro += "\n🎖️ Офицерский склад — ветку видят только офицеры."
        elif wh["category"] == "vehicle":  # техника в Префектуре — без пингов, владельца добавляем тихо
            intro = f"🚜 Техника · владелец <@{wh['owner_id']}>"
            try:
                await thread.add_user(discord.Object(id=wh["owner_id"]))
                drop_added_later(thread)
            except discord.HTTPException:
                pass
        msg = await thread.send(content=intro, embed=embed, view=view,
                                allowed_mentions=discord.AllowedMentions(
                                    users=wh["category"] != "vehicle", roles=roles_ping))
        _meta_set(f"wh_card:{wid}", str(msg.id))
        if personal:
            pass  # личный склад: пингуется только владелец (в первом сообщении), больше никого
        elif wh["category"] != "vehicle":
            # новый склад: зовём Фабрумов и выше (офицерский — офицеров); пинг сам удалится через минуту
            from cogs.prefecture import fabrum_plus_mentions
            mentions = officer_mentions(target.guild) if wh["category"] == "officer" \
                else fabrum_plus_mentions(target.guild)
            try:
                ping = await thread.send(f"📦 Новый склад! {mentions}",
                                         allowed_mentions=discord.AllowedMentions(roles=True))
                from cogs.janitor import later
                later(ping, 60)
            except discord.HTTPException:
                pass
        shot = screen_path(wid)
        if shot:
            await thread.send(file=discord.File(shot, filename=f"screen{shot.suffix}"))
        return None
    except discord.HTTPException as e:
        log.error("Ветка склада %s: %s", wid, e)
        return f"⚠️ Данные сохранены, но ветку склада обновить не удалось ({e.text or e}). Нужны права на ветки."


# ---------- общий список складов (одно сообщение под панелью) ----------

_list_task: Optional[asyncio.Task] = None
_list_dirty = False


def schedule_list(client: discord.Client, delay: float = 3) -> None:
    """Обновить список чуть позже (несколько изменений подряд — одно обновление)."""
    global _list_task, _list_dirty
    _list_dirty = True
    if _list_task and not _list_task.done():
        return
    async def run() -> None:
        global _list_dirty
        while _list_dirty:
            await asyncio.sleep(delay)
            _list_dirty = False
            try:
                await update_lists(client)
            except Exception:
                log.exception("Список складов")
    try:
        _list_task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        pass


def left_text(w: dict) -> str:
    """Сколько осталось до удаления склада игрой."""
    exp = int(expires_at(w))
    if exp <= time.time():
        return "⌛ срок истёк"
    return f"⏳ удалится <t:{exp}:R>"


def list_embeds(items: list[dict], title: str) -> list[discord.Embed]:
    if not items:
        empty = "Техники пока нет." if "Техника" in title else "Складов пока нет."
        return [discord.Embed(title=title, description=empty, color=discord.Color.dark_red())]
    blocks = []
    total = len(items)

    def link(w: dict) -> str:
        name = f"**{w['name']}**"
        if thread_id(w["id"]):
            name = f"[**{w['name']}**](https://discord.com/channels/{config.GUILD_ID}/{thread_id(w['id'])})"
        return name

    groups = [("general", "📦 Общие склады"), ("officer", "🎖️ Офицерские склады"),
              ("vehicle", "🚜 Техника"), ("personal", "👤 Личные склады")]
    for cat, header in groups:
        group = [w for w in items if w["category"] == cat]
        if not group:
            continue
        if len({w["category"] for w in items}) > 1:  # заголовок группы — только если групп несколько
            blocks.append(f"\n**{header}**")
        for w in sorted(group, key=sort_key if cat != "personal" else lambda x: x["name"].casefold()):
            mark = STATUS_DOTS.get(w["status"], "")
            if cat == "personal":  # без места: его видят только владелец и командование в ветке
                blocks.append(f"{mark}🔒 №{w['id']} {link(w)} · {left_text(w)} · <@{w['owner_id']}>")
                continue
            place = f"🗺️ {w['region']}" + (f" / {w['coords']}" if w["coords"] else "")
            shot = " 📷" if screen_path(w["id"]) else ""
            blocks.append(f"{mark} №{w['id']} {link(w)}{shot} · {place} · {left_text(w)} · <@{w['owner_id']}>")
    embeds, chunk = [], ""
    for line in blocks:
        if len(chunk) + len(line) + 1 > 3900:
            embeds.append(chunk)
            chunk = ""
        chunk += line + "\n"
    embeds.append(chunk)
    out = []
    for i, text in enumerate(embeds[:10]):
        e = discord.Embed(description=text.strip(), color=discord.Color.dark_red())
        if i == 0:
            e.title = f"{title}: {total}"
        out.append(e)
    out[-1].set_footer(text="Список обновляется сам · нажмите на название — откроется ветка склада")
    return out


async def update_lists(client: discord.Client) -> None:
    """Список складов под панелью (без паролей). Название — ссылка на ветку склада."""
    active = [w for w in db.all() if w["status"] != "closed"]
    officer_ch = config.OFFICER_WAREHOUSE_CHANNEL_ID
    vehicles = [w for w in active if w["category"] == "vehicle"]
    active = [w for w in active if w["category"] != "vehicle"]
    targets = {config.SECRETARIUM_CHANNEL_ID: [w for w in active if not (officer_ch and w["category"] == "officer")]}
    if officer_ch:
        targets[officer_ch] = [w for w in active if w["category"] == "officer"]
    veh_ch = vehicle_channel_id()
    if veh_ch and veh_ch != config.SECRETARIUM_CHANNEL_ID:
        targets[veh_ch] = vehicles
    else:
        targets[config.SECRETARIUM_CHANNEL_ID] += vehicles
    for cid, items in targets.items():
        if not cid:
            continue
        channel = client.get_channel(cid)
        if cid == veh_ch and cid != config.SECRETARIUM_CHANNEL_ID:
            try:  # техника — в ветке панели Префектуры
                from cogs.prefecture import lists_target
                channel = await lists_target(client) or channel
            except Exception:
                pass
        if channel is None:
            continue
        title = "🎖️ Офицерские склады" if cid == officer_ch and cid != config.SECRETARIUM_CHANNEL_ID \
            else "🚜 Техника" if cid == veh_ch and cid != config.SECRETARIUM_CHANNEL_ID else "📋 Склады Легиона"
        embeds = list_embeds(items, title)
        key = f"list:{channel.id}"
        row = db.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row:
            try:
                await channel.get_partial_message(int(row[0])).edit(embeds=embeds)
                continue
            except discord.NotFound:
                pass
            except discord.HTTPException as e:
                log.warning("Список складов не обновился: %s", e)
                continue
        try:
            msg = await channel.send(embeds=embeds, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            log.warning("Список складов не опубликован: %s", e)
            continue
        db.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(msg.id)))
        db.conn.commit()


async def repost_list(client: discord.Client, channel_id: int) -> None:
    """Перевыложить список в самый низ (после новой панели)."""
    key = f"list:{channel_id}"
    row = db.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    channel = client.get_channel(channel_id)
    if row and channel is not None:
        try:
            await channel.get_partial_message(int(row[0])).delete()
        except discord.HTTPException:
            pass
    db.conn.execute("DELETE FROM meta WHERE key = ?", (key,))
    db.conn.commit()
    await update_lists(client)


def history_embed(wh: dict) -> discord.Embed:
    rows = db.history(wh["id"])
    lines = []
    for r in rows:
        line = f"<t:{r['ts']}:f> · <@{r['user_id']}> — {AUDIT_LABELS.get(r['action'], r['action'])}"
        if r["details"]:
            line += f"\n↳ {r['details']}"
        lines.append(line)
    text = "\n".join(lines) or "Записей пока нет."
    if len(text) > 4000:
        text = text[:3990] + "\n…"
    return discord.Embed(
        title=f"📜 Журнал склада №{wh['id']} · {wh['name']}",
        description=text,
        color=discord.Color.dark_gold(),
    ).set_footer(text="Последние 20 действий, новые сверху")


# ---------- создание склада ----------

def split_place(text: str) -> tuple[str, str]:
    """«Deadlands / Abandoned Ward» → гекс и регион (регион необязателен)."""
    for sep in ("/", ",", "—", " - "):
        if sep in text:
            hex_, region = text.split(sep, 1)
            return hex_.strip(), region.strip()
    return text.strip(), ""


class WarehouseForm(discord.ui.Modal):
    """Всё в одном окне: название, место, пароль, возраст, категория. Владелец — создатель
    (сменить можно потом в ветке склада)."""

    def __init__(self, member: Optional[discord.abc.User] = None, vehicle: bool = False) -> None:
        super().__init__(title="Новая техника" if vehicle else "Новый склад")
        self.vehicle = vehicle
        if vehicle:
            self.name = discord.ui.TextInput(label="Что за техника", max_length=80,
                                             placeholder="Например: Суперфтанк, эсминец, линкор")
        else:
            self.name = discord.ui.TextInput(label="Название или номер склада", max_length=80)
        self.place = discord.ui.TextInput(label="Гекс / регион", max_length=120,
                                          placeholder="Например: Deadlands / Abandoned Ward (регион можно не писать)")
        self.password = None if vehicle else discord.ui.TextInput(label="Пароль склада", max_length=64)
        self.created_ago = discord.ui.TextInput(
            label="Доступ обновлён … часов назад" if vehicle else "Создан в игре примерно … часов назад",
            placeholder="Пусто или 0 — только что. Например: 5 или 1,5", max_length=10, required=False)
        for item in (self.name, self.place, self.password, self.created_ago):
            if item is not None:
                self.add_item(item)
        self.category = None
        if not vehicle:
            cats = [c for c in (allowed_categories(member) if member is not None else ["general"]) if c != "vehicle"]
            self.category = discord.ui.Select(options=[
                discord.SelectOption(label=CATEGORIES[k], value=k, default=k == "general") for k in cats])
            self.add_item(discord.ui.Label(text="Категория", component=self.category))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        hours = parse_hours_ago(self.created_ago.value)
        if hours is None:
            await interaction.response.send_message(
                "Не понял, сколько часов назад создан склад. Нажмите «Добавить склад» ещё раз и напишите число, "
                "например 5 или 1,5.", ephemeral=True)
            return
        region, coords = split_place(self.place.value)
        draft = {
            "password": self.password.value.strip() if self.password else "",
            "game_created_at": int(time.time() - hours * 3600),
            "name": self.name.value.strip(),
            "region": region,
            "coords": coords,
            "purpose": "",
            "comment": "",
            "owner_id": interaction.user.id,
            "category": "vehicle" if self.vehicle else (self.category.values or ["general"])[0],
        }
        await save_new_warehouse(interaction, _Draft(draft), from_modal=True)


class _Draft:
    def __init__(self, draft: dict) -> None:
        self.draft, self.done = draft, False

    def stop(self) -> None:
        pass


class CreateView(discord.ui.View):
    def __init__(self, draft: dict, categories: list[str]) -> None:
        super().__init__(timeout=900)
        self.draft = draft
        self.done = False
        self.category.options = [
            discord.SelectOption(label=CATEGORIES[key], value=key) for key in categories
        ]

    def summary(self) -> str:
        return (
            f"**Шаг 2 из 2.** Склад «{self.draft['name']}» ({self.draft['region']})\n"
            f"Владелец: <@{self.draft['owner_id']}> · Категория: {CATEGORIES[self.draft['category']]}\n\n"
            "При необходимости выберите другого владельца и категорию, затем нажмите «Сохранить»."
        )

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Владелец (по умолчанию — вы)", row=0)
    async def owner(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        self.draft["owner_id"] = select.values[0].id
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.select(placeholder="Категория: общий склад", options=[discord.SelectOption(label="—")], row=1)
    async def category(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.draft["category"] = select.values[0]
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Сохранить", emoji="✅", style=discord.ButtonStyle.success, row=2)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await save_new_warehouse(interaction, self)


def parse_hours_ago(text: str) -> Optional[float]:
    """«5», «1,5», «3ч» → часы. Пусто → 0. Ошибка → None."""
    text = text.strip().lower().replace(",", ".").rstrip("чh").strip()
    if not text:
        return 0.0
    try:
        hours = float(text)
    except ValueError:
        return None
    return hours if 0 <= hours <= 24 * 30 else None


class PasswordModal(discord.ui.Modal):
    password = discord.ui.TextInput(label="Пароль склада", max_length=64)
    created_ago = discord.ui.TextInput(
        label="Создан в игре примерно … часов назад",
        placeholder="Пусто или 0 — только что. Например: 5 или 1,5",
        max_length=10,
        required=False,
    )

    def __init__(self, *, create_view: Optional[CreateView] = None, wid: Optional[int] = None) -> None:
        super().__init__(title="Новый склад · шаг 3 из 3" if create_view else "Смена пароля склада")
        self.create_view = create_view
        self.wid = wid
        if create_view is None:
            self.remove_item(self.created_ago)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if self.create_view is not None:
            await self._create(interaction)
        else:
            await self._change(interaction)

    async def _create(self, interaction: discord.Interaction) -> None:
        view = self.create_view
        view.draft["password"] = self.password.value.strip()
        hours = parse_hours_ago(self.created_ago.value) or 0
        view.draft["game_created_at"] = int(time.time() - hours * 3600)
        await save_new_warehouse(interaction, view)

    async def _change(self, interaction: discord.Interaction) -> None:
        await change_password(self, interaction)


async def save_new_warehouse(interaction: discord.Interaction, view, from_modal: bool = False) -> None:
    if view.done:
        await interaction.response.send_message("Этот склад уже сохранён.", ephemeral=True)
        return
    user = interaction.user
    if not has(user, "create"):
        await deny(interaction)
        return
    draft = dict(view.draft)
    if draft["category"] not in allowed_categories(user):
        draft["category"] = "general"

    view.done = True
    view.stop()
    if from_modal:
        await interaction.response.send_message("⏳ Сохраняю склад…", ephemeral=True)
    else:
        await interaction.response.edit_message(content="⏳ Сохраняю склад…", view=None)

    wid = db.create(draft, created_by=user.id)
    wh = db.get(wid)
    await audit(
        interaction.client, user, wh, "create",
        f"{CATEGORIES[wh['category']]}, {wh['region']}" + (f" / {wh['coords']}" if wh["coords"] else "")
        + f", создан в игре <t:{wh['game_created_at']}:f>",
    )
    error = await publish_card(interaction.client, wid)
    wh = db.get(wid)
    text = f"✅ {'Техника' if wh['category'] == 'vehicle' else 'Склад'} №{wid} «{wh['name']}» зарегистрирован" + (
        " — он виден только вам и высшему командованию." if wh["category"] == "personal"
        else " — у него своя ветка в канале.")
    if thread_id(wid):
        text += f"\nВетка склада: <#{thread_id(wid)}>"
    if error:
        text += f"\n{error}"
    await interaction.edit_original_response(content=text)


async def change_password(self, interaction: discord.Interaction) -> None:
    wh = db.get(self.wid)
    if wh is None:
        await deny(interaction, "Склад не найден.")
        return
    if not can(interaction.user, wh, "set_password"):
        await deny(interaction)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    db.update(wh["id"], password=self.password.value.strip())
    await audit(interaction.client, interaction.user, wh, "password_change")
    error = await publish_card(interaction.client, wh["id"])
    await interaction.followup.send(error or "✅ Пароль изменён.", ephemeral=True)


# ---------- изменение склада ----------

class EditModal(discord.ui.Modal, title="Изменить склад"):
    """Всё в одном окне: название, место, пароль, владелец, категория."""

    def __init__(self, wh: dict, member: Optional[discord.abc.User] = None) -> None:
        super().__init__()
        self.wid = wh["id"]
        place = wh["region"] + (f" / {wh['coords']}" if wh["coords"] else "")
        self.name = discord.ui.TextInput(label="Что за техника" if wh["category"] == "vehicle"
                                         else "Название или номер склада", max_length=80, default=wh["name"])
        self.place = discord.ui.TextInput(label="Гекс / регион", max_length=120, default=place,
                                          placeholder="Например: Deadlands / Abandoned Ward")
        self.add_item(self.name)
        self.add_item(self.place)
        self.password = None
        if wh["category"] != "vehicle" and (member is None or can(member, wh, "set_password")):
            self.password = discord.ui.TextInput(label="Пароль склада", max_length=64, default=wh["password"] or "")
            self.add_item(self.password)
        self.owner = discord.ui.UserSelect(default_values=[discord.Object(id=wh["owner_id"])], required=True)
        self.add_item(discord.ui.Label(text="Владелец", component=self.owner))
        self.category = None
        if wh["category"] != "vehicle":  # у техники категорию не меняют
            cats = allowed_categories(member, wh) if member is not None else [wh["category"]]
            if wh["category"] not in cats:
                cats = [wh["category"]] + cats
            self.category = discord.ui.Select(options=[
                discord.SelectOption(label=CATEGORIES[k], value=k, default=k == wh["category"]) for k in cats])
            self.add_item(discord.ui.Label(text="Категория", component=self.category))
        if wh["category"] == "vehicle":
            self.title = "Изменить технику"

    async def on_submit(self, interaction: discord.Interaction) -> None:
        wh = db.get(self.wid)
        user = interaction.user
        if wh is None or not can(user, wh, "edit"):
            await deny(interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        region, coords = split_place(self.place.value)
        new = {"name": self.name.value.strip(), "region": region, "coords": coords}
        notes = []
        diff = changes(wh, new, {"name": "Название", "region": "Гекс", "coords": "Регион"})
        if diff:
            db.update(wh["id"], **new)
            await audit(interaction.client, user, wh, "edit", diff)
            notes.append("данные")
        if self.password is not None and self.password.value.strip() and self.password.value.strip() != wh["password"]:
            if can(user, wh, "set_password"):
                db.update(wh["id"], password=self.password.value.strip())
                await audit(interaction.client, user, wh, "password_change")
                notes.append("пароль")
        category = ((self.category.values if self.category else None) or [wh["category"]])[0]
        if category != wh["category"] and category in allowed_categories(user, wh):
            db.update(wh["id"], category=category)
            await audit(interaction.client, user, wh, "category",
                        f"{CATEGORIES[wh['category']]} → {CATEGORIES[category]}")
            notes.append("категория")
        new_owner = self.owner.values[0] if self.owner.values else None
        owner_changed = new_owner is not None and new_owner.id != wh["owner_id"]
        if owner_changed:
            db.update(wh["id"], owner_id=new_owner.id)
            await audit(interaction.client, user, wh, "owner", f"<@{wh['owner_id']}> → {new_owner.mention}")
            notes.append("владелец")
        if not notes:
            await interaction.followup.send("Ничего не изменилось.", ephemeral=True)
            return
        old_tid = thread_id(wh["id"])
        error = await publish_card(interaction.client, wh["id"])
        await category_access(interaction.client, wh["category"], wh["id"], old_tid)
        if owner_changed:
            await hand_over_thread(interaction.client, db.get(wh["id"]), wh["owner_id"], new_owner)
        await interaction.followup.send(error or f"✅ Изменено: {', '.join(notes)}.", ephemeral=True)


class MoveModal(discord.ui.Modal, title="Местоположение склада"):
    region = discord.ui.TextInput(label="Гекс", placeholder="Например: Deadlands", max_length=60)
    coords = discord.ui.TextInput(label="Регион", placeholder="Например: Abandoned Ward", max_length=60, required=False)

    def __init__(self, wh: dict) -> None:
        super().__init__()
        self.wid = wh["id"]
        self.region.default = wh["region"]
        self.coords.default = wh["coords"]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        wh = db.get(self.wid)
        if wh is None or not can(interaction.user, wh, "edit"):
            await deny(interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        new = {"region": self.region.value.strip(), "coords": self.coords.value.strip()}
        diff = changes(wh, new, {"region": "Гекс", "coords": "Регион"})
        if not diff:
            await interaction.followup.send("Ничего не изменилось.", ephemeral=True)
            return
        db.update(wh["id"], **new)
        await audit(interaction.client, interaction.user, wh, "move", diff)
        error = await publish_card(interaction.client, wh["id"])
        await interaction.followup.send(error or "✅ Местоположение обновлено.", ephemeral=True)


class OwnerView(discord.ui.View):
    def __init__(self, wid: int) -> None:
        super().__init__(timeout=300)
        self.wid = wid

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Новый владелец склада")
    async def owner(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        wh = db.get(self.wid)
        if wh is None or not can(interaction.user, wh, "edit"):
            await deny(interaction)
            return
        new_owner = select.values[0]
        if new_owner.id == wh["owner_id"]:
            await interaction.response.edit_message(content="Этот человек уже владелец склада.", view=None)
            return
        db.update(wh["id"], owner_id=new_owner.id)
        await interaction.response.edit_message(content=f"✅ Новый владелец: {new_owner.mention}", view=None)
        await audit(interaction.client, interaction.user, wh, "owner", f"<@{wh['owner_id']}> → {new_owner.mention}")
        error = await publish_card(interaction.client, wh["id"])
        if error:
            await interaction.followup.send(error, ephemeral=True)
        await hand_over_thread(interaction.client, db.get(wh["id"]), wh["owner_id"], new_owner)


async def hand_over_thread(client: discord.Client, wh: dict, old_owner_id: int, new_owner) -> None:
    """Новый владелец — в ветку склада; из закрытой ветки личного склада прежний владелец уходит."""
    thread = await _get_thread(client, thread_id(wh["id"]))
    if thread is None:
        return
    try:
        if thread.archived:
            await thread.edit(archived=False)
        await thread.add_user(new_owner)
        await thread.send(f"👤 Склад передан: новый владелец — {new_owner.mention}.",
                          allowed_mentions=discord.AllowedMentions(users=True))
        drop_added_later(thread)
    except discord.HTTPException as e:
        log.warning("Не удалось добавить нового владельца в ветку склада %s: %s", wh["id"], e)
    if wh["category"] == "personal" and thread.type == discord.ChannelType.private_thread:
        old = thread.guild.get_member(old_owner_id) if thread.guild else None
        if old is not None and not is_high(old):
            try:
                await thread.remove_user(old)
            except discord.HTTPException:
                pass


class StatusView(discord.ui.View):
    def __init__(self, member: discord.Member, wh: dict) -> None:
        super().__init__(timeout=300)
        self.wid = wh["id"]
        can_archive = has(member, "archive")
        can_edit = can(member, wh, "edit")

        options = []
        for key, (label, _) in STATUSES.items():
            if key == wh["status"]:
                continue
            if key == "closed" or wh["status"] == "closed":
                if not can_archive:
                    continue
            elif not can_edit:
                continue
            options.append(discord.SelectOption(label=label, value=key))
        self.remove_item(self.status_select)  # статус больше не меняется вручную — только категория

        categories = [c for c in allowed_categories(member, wh) if c != wh["category"]]
        if can_edit and categories and wh["status"] != "closed":
            self.category_select.options = [
                discord.SelectOption(label=CATEGORIES[key], value=key) for key in categories
            ]
        else:
            self.remove_item(self.category_select)

    @property
    def empty(self) -> bool:
        return not self.children

    @discord.ui.select(placeholder="Новый статус", options=[discord.SelectOption(label="—")])
    async def status_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        wh = db.get(self.wid)
        new = select.values[0]
        if wh is None:
            await deny(interaction, "Склад не найден.")
            return
        archiving = new == "closed" or wh["status"] == "closed"
        allowed = can_see(interaction.user, wh) and (
            has(interaction.user, "archive") if archiving else can(interaction.user, wh, "edit")
        )
        if not allowed:
            await deny(interaction)
            return
        db.update(wh["id"], status=new)
        await interaction.response.edit_message(content=f"✅ Статус: {STATUSES[new][0]}", view=None)
        if new == "closed":
            action = "archive"
            await clear_reminders(interaction.client, wh["id"])
        elif wh["status"] == "closed":
            action = "reopen"
        else:
            action = "status"
        await audit(
            interaction.client, interaction.user, wh, action, f"{STATUSES[wh['status']][0]} → {STATUSES[new][0]}"
        )
        error = await publish_card(interaction.client, wh["id"])
        if error:
            await interaction.followup.send(error, ephemeral=True)

    @discord.ui.select(placeholder="Сменить категорию", options=[discord.SelectOption(label="—")])
    async def category_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        wh = db.get(self.wid)
        new = select.values[0]
        if wh is None or not can(interaction.user, wh, "edit") or new not in allowed_categories(interaction.user, wh):
            await deny(interaction)
            return
        db.update(wh["id"], category=new)
        await interaction.response.edit_message(content=f"✅ Категория: {CATEGORIES[new]}", view=None)
        await audit(interaction.client, interaction.user, wh, "category", f"{CATEGORIES[wh['category']]} → {CATEGORIES[new]}")
        old_tid = thread_id(wh["id"])
        error = await publish_card(interaction.client, wh["id"])
        await category_access(interaction.client, wh["category"], wh["id"], old_tid)
        if error:
            await interaction.followup.send(error, ephemeral=True)


# ---------- кнопки карточки ----------

async def on_card_button(interaction: discord.Interaction, action: str, wid: int) -> None:
    member = interaction.user
    wh = db.get(wid)
    if wh is None:
        await deny(interaction, "Склад не найден в базе.")
        return
    if not can_see(member, wh):
        await deny(interaction)
        return

    if action == "pw":
        if wh["status"] == "closed" or not can(member, wh, "password"):
            await deny(interaction)
            return
        await interaction.response.send_message(
            f"🔑 **Склад №{wh['id']} · {wh['name']}** — пароль: ||{wh['password']}||", ephemeral=True)
        await audit(interaction.client, member, wh, "password_view")

    elif action == "edit":
        if not can(member, wh, "edit"):
            await deny(interaction)
            return
        await interaction.response.send_modal(EditModal(wh, member))

    elif action == "move":
        if not can(member, wh, "edit"):
            await deny(interaction)
            return
        await interaction.response.send_modal(MoveModal(wh))

    elif action == "owner":
        if not can(member, wh, "edit"):
            await deny(interaction)
            return
        await interaction.response.send_message(
            f"Выберите нового владельца склада №{wh['id']}:", view=OwnerView(wh["id"]), ephemeral=True
        )

    elif action == "setpw":
        if not can(member, wh, "set_password"):
            await deny(interaction)
            return
        await interaction.response.send_modal(PasswordModal(wid=wh["id"]))

    elif action == "status":
        view = StatusView(member, wh)
        if view.empty:
            await deny(interaction)
            return
        await interaction.response.send_message(
            f"Склад №{wh['id']} · категория сейчас: {CATEGORIES[wh['category']]}",
            view=view,
            ephemeral=True,
        )

    elif action == "refresh":
        if wh["status"] == "closed" or not can(member, wh, "refresh"):
            await deny(interaction)
            return
        now = int(time.time())
        db.update(wh["id"], refreshed_at=now, reminder_stage=0)
        await interaction.response.send_message(
            f"♻️ Отмечено: склад №{wh['id']} обновлён <t:{now}:f>. "
            f"Следующий срок — <t:{now + EXPIRE_HOURS * 3600}:f>.",
            ephemeral=True,
        )
        await audit(interaction.client, member, wh, "refresh")
        await clear_reminders(interaction.client, wh["id"])
        error = await publish_card(interaction.client, wh["id"])
        if error:
            await interaction.followup.send(error, ephemeral=True)

    elif action == "log":
        if not can(member, wh, "audit"):
            await deny(interaction)
            return
        await interaction.response.send_message(embed=history_embed(wh), ephemeral=True)

    elif action == "screen":
        if wh["status"] == "closed" or not can(member, wh, "edit"):
            await deny(interaction)
            return
        await ask_screen(interaction, wh)

    elif action == "delete":
        if not can_delete(member, wh):
            await deny(interaction, "⛔ Удалить склад могут его владелец и старшие офицеры.")
            return
        await interaction.response.send_modal(DeleteModal(wh["id"], wh["name"]))


# ---------- скриншот склада ----------

SCREENS = config.DATA_DIR / "screens"
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def screen_path(wid: int):
    for ext in IMAGE_EXT:
        path = SCREENS / f"{wid}{ext}"
        if path.exists():
            return path
    return None


async def save_screen(client: discord.Client, user: discord.abc.User, wh: dict,
                      attachment: discord.Attachment) -> Optional[str]:
    """Сохраняет картинку к складу. Возвращает текст ошибки или None."""
    ext = "." + (attachment.filename.rsplit(".", 1)[-1].lower() if "." in attachment.filename else "png")
    if ext not in IMAGE_EXT and not (attachment.content_type or "").startswith("image/"):
        return "Это не картинка. Нужен скриншот (png, jpg, webp)."
    if ext not in IMAGE_EXT:
        ext = ".png"
    if attachment.size > 10 * 1024 * 1024:
        return "Картинка больше 10 МБ."
    data = await attachment.read()
    SCREENS.mkdir(parents=True, exist_ok=True)
    old = screen_path(wh["id"])
    if old:
        old.unlink()
    (SCREENS / f"{wh['id']}{ext}").write_bytes(data)
    await audit(client, user, wh, "screen")
    thread = await _get_thread(client, thread_id(wh["id"]))
    if thread is not None:
        try:
            await thread.send(f"📷 Скриншот склада от {user.mention}:",
                              file=discord.File(SCREENS / f"{wh['id']}{ext}", filename=f"screen{ext}"),
                              allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass
    schedule_list(client)
    return None


def drop_screen(wid: int) -> None:
    path = screen_path(wid)
    if path:
        path.unlink()


async def send_card(interaction: discord.Interaction, wh: dict) -> None:
    """Карточка склада (видна только нажавшему) — со скриншотом, если он есть."""
    embed, path = card_embed(wh), screen_path(wh["id"])
    if path:
        embed.set_image(url=f"attachment://screen{path.suffix}")
        await interaction.response.send_message(embed=embed, view=card_view(wh), ephemeral=True,
                                                file=discord.File(path, filename=f"screen{path.suffix}"))
    else:
        await interaction.response.send_message(embed=embed, view=card_view(wh), ephemeral=True)


class ScreenModal(discord.ui.Modal, title="📷 Скриншот склада"):
    def __init__(self, wid: int) -> None:
        super().__init__()
        self.wid = wid
        self.upload = discord.ui.FileUpload(max_values=1, required=True)
        self.add_item(discord.ui.Label(text="Скриншот (картинка)", component=self.upload,
                                       description="Перетащите файл, вставьте (Ctrl+V) или выберите"))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        wh = db.get(self.wid)
        if wh is None or not can(interaction.user, wh, "edit"):
            await deny(interaction)
            return
        if not self.upload.values:
            await interaction.response.send_message("Файл не получен.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        err = await save_screen(interaction.client, interaction.user, wh, self.upload.values[0])
        await interaction.followup.send(err or f"✅ Скриншот прикреплён к складу №{wh['id']} «{wh['name']}».",
                                        ephemeral=True)


class ScreenWaitView(discord.ui.View):
    def __init__(self, wid: int) -> None:
        super().__init__(timeout=180)
        self.wid = wid

    @discord.ui.button(label="Выбрать файл", emoji="📎", style=discord.ButtonStyle.secondary)
    async def pick(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(ScreenModal(self.wid))


async def ask_screen(interaction: discord.Interaction, wh: dict) -> None:
    client = interaction.client
    locked = isinstance(interaction.channel, discord.Thread) and interaction.channel.locked
    if not client.intents.message_content or locked:  # писать сюда нельзя — только загрузка файлом
        await interaction.response.send_modal(ScreenModal(wh["id"]))
        return
    await interaction.response.send_message(
        f"📷 **Склад №{wh['id']} «{wh['name']}»**\nВставьте скриншот прямо в этот чат (**Ctrl+V**) и отправьте "
        "в течение 3 минут — бот заберёт его и удалит сообщение. Или нажмите «📎 Выбрать файл».",
        view=ScreenWaitView(wh["id"]), ephemeral=True)
    channel_id, user_id = interaction.channel_id, interaction.user.id

    def check(m: discord.Message) -> bool:
        return (m.author.id == user_id and m.channel.id == channel_id
                and any((a.content_type or "").startswith("image/") for a in m.attachments))
    try:
        msg = await client.wait_for("message", check=check, timeout=180)
    except asyncio.TimeoutError:
        return
    att = next(a for a in msg.attachments if (a.content_type or "").startswith("image/"))
    err = await save_screen(client, interaction.user, db.get(wh["id"]) or wh, att)
    try:
        await msg.delete()
    except discord.HTTPException:
        pass
    try:
        await interaction.followup.send(err or f"✅ Скриншот прикреплён к складу №{wh['id']} «{wh['name']}».",
                                        ephemeral=True)
    except discord.HTTPException:
        pass


def can_delete(member: discord.abc.User, wh: dict) -> bool:
    """Владелец склада и старшие офицеры: Принцепс, Консулы, Сенат (и администраторы)."""
    senior = {config.PRINCEPS_ROLE_ID, config.CONSUL_ROLE_ID, config.SENATE_ROLE_ID} - {0, None}
    return (is_owner(member, wh) or can_reset(member) or is_admin(member)
            or any(r.id in senior for r in getattr(member, "roles", [])))


class DeleteModal(discord.ui.Modal):
    confirm = discord.ui.TextInput(label="Для подтверждения напишите: УДАЛИТЬ", max_length=10)

    def __init__(self, wid: int, name: str) -> None:
        super().__init__(title=f"🗑️ Удалить склад «{name}»"[:45])
        self.wid = wid

    async def on_submit(self, interaction: discord.Interaction) -> None:
        wh = db.get(self.wid)
        if wh is None:
            await deny(interaction, "Склад уже удалён.")
            return
        if not can_delete(interaction.user, wh):
            await deny(interaction)
            return
        if self.confirm.value.strip().upper() != "УДАЛИТЬ":
            await interaction.response.send_message("Удаление отменено: подтверждение не совпало.", ephemeral=True)
            return
        await interaction.response.send_message(f"🗑️ Склад №{wh['id']} «{wh['name']}» удалён из списка.",
                                                ephemeral=True)
        await delete_warehouse(interaction.client, interaction.user, wh)


async def delete_warehouse(client: discord.Client, user: discord.abc.User, wh: dict) -> None:
    from cogs.janitor import archive_card
    await archive_card(client, card_embed(wh), "Склад удалён")
    owner = f"владелец <@{wh['owner_id']}>"
    await audit(client, user, wh, "delete", f"{owner}; место: {wh['region']}" + (f" / {wh['coords']}" if wh['coords'] else ""))
    await clear_reminders(client, wh["id"])
    if wh["message_id"] and wh["channel_id"]:
        channel = client.get_channel(wh["channel_id"])
        if channel is not None:
            try:
                await channel.get_partial_message(wh["message_id"]).delete()
            except discord.HTTPException:
                pass
    await delete_thread(client, wh["id"])
    db.conn.execute("DELETE FROM reminder_msgs WHERE warehouse_id = ?", (wh["id"],))
    db.conn.execute("DELETE FROM warehouses WHERE id = ?", (wh["id"],))
    db.conn.commit()
    drop_screen(wh["id"])
    schedule_list(client)


# ---------- напоминания об обновлении ----------

async def clear_reminders(client: discord.Client, wid: int) -> None:
    """Удаляет все напоминания об обновлении этого склада (в Секретариуме и в личке)."""
    for channel_id, message_id in db.pop_reminder_msgs(wid):
        try:
            await client.get_partial_messageable(channel_id).get_partial_message(message_id).delete()
        except discord.HTTPException:
            pass


async def send_reminder(client: discord.Client, wh: dict, stage: int) -> None:
    """За 12 и за 6 часов до удаления (и когда срок вышел): сообщение в ветку склада
    и в личку владельцу (по умолчанию это создатель склада)."""
    expires = expires_at(wh)
    place = wh["region"] + (f" / {wh['coords']}" if wh["coords"] else "")
    name = f"№{wh['id']} «{wh['name']}» ({place})"
    what = "Техника" if wh["category"] == "vehicle" else "Склад"
    if stage >= 3:
        text = f"❗ {what} {name}: не обновлялся {EXPIRE_HOURS} ч — доступ, возможно, уже потерян."
    else:
        left = 12 if stage == 1 else 6
        text = (f"⏰ {what} {name}: доступ истечёт <t:{expires}:R> (меньше {left} ч). "
                "Обновите в игре и нажмите ♻️ «Обновить».")
    view = discord.ui.View(timeout=None)
    view.add_item(CardButton("refresh", wh["id"], "Обновить", "♻️", discord.ButtonStyle.success))
    await clear_reminders(client, wh["id"])  # остаётся только самое свежее напоминание

    # 1. в ветку склада
    channel = await _get_thread(client, thread_id(wh["id"]))
    if channel is not None and channel.archived:
        try:
            await channel.edit(archived=False)
        except discord.HTTPException:
            pass
    if channel is not None:
        try:
            msg = await channel.send(text, view=view, allowed_mentions=discord.AllowedMentions.none())
            db.add_reminder_msg(wh["id"], msg.channel.id, msg.id)
        except discord.HTTPException as e:
            log.warning("Напоминание в ветку склада %s не ушло: %s", wh["id"], e)

    # 2. в личку владельцу
    dm_text = text
    if jump_url(wh):
        dm_text += f"\nВетка склада: {jump_url(wh)}"
    try:
        owner = client.get_user(wh["owner_id"]) or await client.fetch_user(wh["owner_id"])
        msg = await owner.send(dm_text, view=view)
        db.add_reminder_msg(wh["id"], msg.channel.id, msg.id)
    except discord.HTTPException:
        log.info("Личка владельца склада %s закрыта", wh["id"])
        if channel is not None:  # личка закрыта — упомянуть владельца в ветке
            try:
                msg = await channel.send(f"<@{wh['owner_id']}> ⬆️ (личка закрыта — откройте сообщения от бота)",
                                         allowed_mentions=discord.AllowedMentions(users=True))
                db.add_reminder_msg(wh["id"], msg.channel.id, msg.id)
            except discord.HTTPException:
                pass
    log.info("Напоминание %d о складе %s отправлено", stage, wh["id"])


# ---------- списки складов и закреплённая панель ----------

async def send_list(interaction: discord.Interaction, items: list[dict], title: str, empty: str) -> None:
    """Компактный список складов, который видит только нажавший."""
    if not items:
        await interaction.response.send_message(empty, ephemeral=True)
        return
    lines = []
    for w in items[:25]:
        place = w["region"] + (f" / {w['coords']}" if w["coords"] else "")
        name = f"**№{w['id']} {w['name']}**"
        if jump_url(w):
            name = f"[{name}]({jump_url(w)})"
        mark = STATUS_DOTS.get(w["status"], "")
        if w["category"] != "general":
            mark += CATEGORIES[w["category"]].split()[0]
        lines.append(f"{mark} {name} — {place} · <@{w['owner_id']}> · {left_text(w)}")
    embed = discord.Embed(title=f"{title}: {len(items)}", description="\n".join(lines)[:4000],
                          color=discord.Color.dark_red())
    if len(items) > 25:
        embed.set_footer(text="Показаны первые 25 — точнее: /склад найти")
    await interaction.response.send_message(embed=embed, ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())


def sort_key(w: dict) -> tuple:
    return (w["region"].casefold(), (w["coords"] or "").casefold(), w["name"].casefold())


PANEL_ACTIONS = [
    ("reset", "Сброс складов (Принцепс)", "⚠️"),
]
ACTION_LABELS = dict([(v, l) for v, l, e in PANEL_ACTIONS] + [("pw", "Пароль от склада"),
                                                              ("join", "Получить доступ к складу"),
                                                              ("refresh", "Обновить склад"),
                                                              ("delete", "Удалить склад")])


def picker_items(member: discord.abc.User, action: str) -> list[dict]:
    checks = {
        "refresh": lambda w: w["status"] != "closed" and can(member, w, "refresh"),
        "pw": lambda w: w["status"] != "closed" and can(member, w, "password"),
        "delete": lambda w: can_delete(member, w),
        "open": lambda w: can_see(member, w),
        "join": lambda w: w["status"] != "closed" and w["category"] != "vehicle"
                          and (w["category"] != "personal" or can_see(member, w)),  # офицерские видны — проверка при выборе
        "screen": lambda w: w["status"] != "closed" and can(member, w, "edit"),
    }
    ok = checks[action]
    items = [w for w in db.all() if ok(w)]
    # свои — первыми, затем по гексу
    return sorted(items, key=lambda w: (w["owner_id"] != member.id, *sort_key(w)))


def wh_option(w: dict) -> discord.SelectOption:
    place = w["region"] + (f" / {w['coords']}" if w["coords"] else "")
    left = int(expires_at(w) - time.time())
    left = f"осталось {left // 3600} ч {left % 3600 // 60} мин" if left > 0 else "срок истёк"
    return discord.SelectOption(label=f"№{w['id']} {w['name']}"[:100], value=str(w["id"]),
                                description=f"{place} · {left}"[:100],
                                emoji=STATUS_DOTS.get(w["status"]) or None)


_cleanup_pending: set[int] = set()


def drop_added_later(thread, delay: int = 60) -> None:
    """Через минуту убрать из ветки служебные «… добавил … в ветку»."""
    if thread.id in _cleanup_pending:
        return
    _cleanup_pending.add(thread.id)

    async def run() -> None:
        await asyncio.sleep(delay)
        _cleanup_pending.discard(thread.id)
        try:
            async for m in thread.history(limit=50):
                if m.type in (discord.MessageType.recipient_add, discord.MessageType.channel_name_change):
                    await m.delete()
                    await asyncio.sleep(0.5)
        except discord.HTTPException:
            pass
    asyncio.get_running_loop().create_task(run())


async def join_threads(interaction: discord.Interaction, wids: list[int]) -> None:
    """Добавить человека в ветки выбранных складов — они появятся у него слева."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    done, failed, denied = [], [], []
    for wid in wids:
        wh = db.get(wid)
        if wh is None:
            continue
        if not can_see(interaction.user, wh):
            denied.append(f"№{wid} {wh['name']}")
            continue
        thread = await _get_thread(interaction.client, thread_id(wid))
        if thread is None:
            await publish_card(interaction.client, wid)  # ветки ещё нет — создать
            thread = await _get_thread(interaction.client, thread_id(wid))
        try:
            if thread.archived:
                await thread.edit(archived=False)
            await thread.add_user(interaction.user)
            drop_added_later(thread)
            done.append(f"<#{thread.id}>")
        except (discord.HTTPException, AttributeError):
            failed.append(f"№{wid}")
    text = ("🔓 Доступ открыт: " + " ".join(done)) if done else ("" if denied else "Не удалось открыть доступ.")
    if denied:
        text += ("\n" if text else "") + "⛔ Недостаточно прав: " + ", ".join(denied) + " — офицерский склад, только для офицеров."
    if failed:
        text += f"\n⚠️ Не вышло: {', '.join(failed)}"
    await interaction.followup.send(text, ephemeral=True)


class PickerView(discord.ui.View):
    """Выбор склада для действия из меню панели. Больше 25 — сначала гекс."""

    def __init__(self, action: str, items: list[dict], region: Optional[str] = None) -> None:
        super().__init__(timeout=600)
        self.action, self.items = action, items
        regions = sorted({w["region"] for w in items}, key=str.casefold)
        if region is None and len(items) > 25 and len(regions) > 1:
            sel = discord.ui.Select(placeholder="Сначала выберите гекс",
                                    options=[discord.SelectOption(label=r[:100], value=r[:100]) for r in regions[:25]])
            sel.callback = self.pick_region
        else:
            shown = [w for w in items if region is None or w["region"] == region][:25]
            many = action == "join"
            sel = discord.ui.Select(placeholder="Выберите склады (можно несколько)" if many else "Выберите склад",
                                    options=[wh_option(w) for w in shown],
                                    max_values=len(shown) if many else 1)
            sel.callback = self.pick
        self.add_item(sel)

    async def pick_region(self, interaction: discord.Interaction) -> None:
        region = interaction.data["values"][0]
        await interaction.response.edit_message(view=PickerView(self.action, self.items, region))

    async def pick(self, interaction: discord.Interaction) -> None:
        if self.action == "join":
            await join_threads(interaction, [int(v) for v in interaction.data["values"]])
            return
        wid = int(interaction.data["values"][0])
        if self.action == "open":
            wh = db.get(wid)
            if wh is None or not can_see(interaction.user, wh):
                await deny(interaction)
                return
            await send_card(interaction, wh)
            return
        await on_card_button(interaction, self.action, wid)


class PanelView(discord.ui.View):
    """Закреплённая панель «Секретариума»: кнопка «Добавить» и меню. Работает после перезапуска."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="Добавить склад", emoji="➕", style=discord.ButtonStyle.success, custom_id="whp:add")
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not has(interaction.user, "create"):
            await deny(interaction)
            return
        await interaction.response.send_modal(WarehouseForm(interaction.user))

    @discord.ui.button(label="Добавить технику", emoji="🚜", style=discord.ButtonStyle.success, custom_id="whp:vehicle")
    async def add_vehicle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not has(interaction.user, "create"):
            await deny(interaction)
            return
        await interaction.response.send_modal(WarehouseForm(interaction.user, vehicle=True))

    @discord.ui.button(label="Доступ к складу", emoji="🔓", style=discord.ButtonStyle.primary, custom_id="whp:join")
    async def join_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.pick(interaction, "join")

    @discord.ui.button(label="Обновить", emoji="♻️", style=discord.ButtonStyle.primary, custom_id="whp:refresh")
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.pick(interaction, "refresh")

    @discord.ui.button(label="Удалить", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="whp:delete")
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.pick(interaction, "delete")

    async def pick(self, interaction: discord.Interaction, action: str) -> None:
        if not has_access(interaction.user):
            await deny(interaction, "⛔ Секретариум — для Центурионов и выше.")
            return
        items = picker_items(interaction.user, action)
        if not items:
            await deny(interaction, "Нет складов, с которыми вы можете это сделать.")
            return
        await interaction.response.send_message(f"**{ACTION_LABELS[action]}** — выберите склад:",
                                                view=PickerView(action, items), ephemeral=True)

    @discord.ui.select(placeholder="⋯ Ещё", custom_id="whp:menu", row=1, options=[
        discord.SelectOption(label=label, value=value, emoji=emoji) for value, label, emoji in PANEL_ACTIONS
    ])
    async def menu(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        choice = select.values[0]
        if not has_access(interaction.user):
            await deny(interaction, "⛔ Секретариум — для Центурионов и выше.")
            return
        if choice == "list":  # старые панели
            await self.list_all(interaction)
        elif choice == "mine":
            await self.mine(interaction)
        elif choice == "reset":
            if not can_reset(interaction.user):
                await deny(interaction, "⛔ Сброс складов доступен только Принцепсу.")
                return
            await interaction.response.send_modal(WarResetModal())
        else:
            await self.pick(interaction, choice)

    async def list_all(self, interaction: discord.Interaction) -> None:
        if not has(interaction.user, "search"):
            await deny(interaction)
            return
        items = sorted(
            (w for w in db.all() if w["status"] != "closed" and can_see(interaction.user, w)), key=sort_key
        )
        await send_list(interaction, items, "📋 Склады Легиона", "Складов пока нет.")

    async def mine(self, interaction: discord.Interaction) -> None:
        items = sorted(
            (w for w in db.all() if w["status"] != "closed" and w["owner_id"] == interaction.user.id), key=sort_key
        )
        await send_list(interaction, items, "👤 Ваши склады", "У вас пока нет складов.")

    # Старые кнопки на ранее опубликованных панелях продолжают работать
    @discord.ui.button(label="Все склады", custom_id="whp:list", row=4)
    async def old_list(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.list_all(interaction)

    @discord.ui.button(label="Мои склады", custom_id="whp:mine", row=4)
    async def old_mine(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.mine(interaction)

    @discord.ui.button(label="Не нажимать!!!", emoji="⚠️", style=discord.ButtonStyle.primary,
                       custom_id="whp:reset", row=0)
    async def old_reset(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not can_reset(interaction.user):
            await deny(interaction, "Я же сказал не нажимай! 😤")
            return
        await interaction.response.send_modal(WarResetModal())


def panel_view() -> discord.ui.View:
    """Панель для публикации: «Добавить склад» и меню (кнопки складов — в их ветках)."""
    view = PanelView()
    for item in list(view.children):
        if getattr(item, "custom_id", "") in ("whp:list", "whp:mine", "whp:refresh", "whp:delete",
                                              "whp:vehicle", "whp:menu"):
            view.remove_item(item)
    return view


# ---------- сброс войны ----------

def can_reset(member: discord.abc.User) -> bool:
    """Сброс войны — только владелец сервера или Принцепс."""
    if not isinstance(member, discord.Member):
        return False
    if member.guild.owner_id == member.id:
        return True
    return bool(config.PRINCEPS_ROLE_ID) and any(r.id == config.PRINCEPS_ROLE_ID for r in member.roles)


class WarResetModal(discord.ui.Modal, title="⚠️ Сброс складов"):
    war = discord.ui.TextInput(label="Номер новой войны (необязательно)", max_length=10, required=False,
                               placeholder="Например: 128")
    confirm = discord.ui.TextInput(label="Для подтверждения напишите: СБРОС", max_length=10)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not can_reset(interaction.user):
            await deny(interaction)
            return
        if self.confirm.value.strip().upper() != "СБРОС":
            await interaction.response.send_message("Сброс отменён: подтверждение не совпало.", ephemeral=True)
            return
        open_count = sum(1 for w in db.all() if w["status"] != "closed")
        view = WarResetChoice(self.war.value.strip().lstrip("№#"))
        await interaction.response.send_message(
            f"⚠️ Будут закрыты все открытые склады: **{open_count}**. Перед этим бот сделает резервную копию.\n"
            "Подтвердите сброс.",
            view=view, ephemeral=True,
        )


class WarResetChoice(discord.ui.View):
    def __init__(self, war: str) -> None:
        super().__init__(timeout=300)
        self.war = war
        self.done = False

    async def _run(self, interaction: discord.Interaction, delete_cards: bool) -> None:
        if self.done or not can_reset(interaction.user):
            await deny(interaction)
            return
        self.done = True
        self.stop()
        await interaction.response.edit_message(content="⏳ Сбрасываю склады… Это может занять минуту.", view=None)
        client = interaction.client
        user = interaction.user

        # 1. Резервная копия до изменений
        backup_note = ""
        backup_ok = False
        before_backup = discord.utils.utcnow()
        try:
            from cogs.backup import send_backup
            if config.AUDIT_CHANNEL_ID:
                result = await send_backup(client, f"перед сбросом складов ({user})")
                backup_ok = result.startswith("✅")
                backup_note = "резервная копия отправлена в «Инвентариум»" if backup_ok else f"⚠️ {result}"
        except Exception as e:  # копия не должна мешать сбросу, но сообщим
            log.error("Не удалось сделать копию перед сбросом: %s", e)
            backup_note = "⚠️ резервную копию сделать не удалось"

        # 1б. Инвентариум: убрать старый журнал и старые копии (свежая копия остаётся).
        #     Только если свежая копия точно отправлена.
        if backup_ok and config.AUDIT_CHANNEL_ID:
            inv = client.get_channel(config.AUDIT_CHANNEL_ID)
            if inv is not None:
                try:
                    gone = await inv.purge(limit=5000, before=before_backup,
                                           check=lambda m: m.author.id == client.user.id)
                    backup_note += f"; старых записей в «Инвентариуме» удалено: {len(gone)}"
                except discord.HTTPException as e:
                    backup_note += f"; ⚠️ «Инвентариум» очистить не вышло ({e.text or e})"

        # 2. Закрываем склады
        label = f"война №{self.war}" if self.war else "новая война"
        closed = 0
        failed = 0
        for wh in db.all():
            if thread_id(wh["id"]):  # ветку склада — удалить (и у уже закрытых тоже)
                await delete_thread(client, wh["id"])
                await asyncio.sleep(0.5)
            if wh["status"] == "closed":
                continue
            db.update(wh["id"], status="closed")
            db.log(user.id, wh["id"], "war_reset", label)
            await clear_reminders(client, wh["id"])
            closed += 1
            if delete_cards and wh["message_id"] and wh["channel_id"]:
                channel = client.get_channel(wh["channel_id"])
                try:
                    if channel is not None:
                        await channel.get_partial_message(wh["message_id"]).delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    failed += 1
                db.update(wh["id"], touch=False, message_id=None)
            elif not delete_cards:
                if await publish_card(client, wh["id"]):
                    failed += 1

        if self.war:
            db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('war', ?)", (self.war,))
            db.conn.commit()

        # 3. Журнал
        summary = (f"⚠️ <t:{int(time.time())}:f> · {user.mention} выполнил **сброс складов** ({label}): "
                   f"закрыто складов — {closed}, список обновлён.")
        if config.AUDIT_CHANNEL_ID:
            channel = client.get_channel(config.AUDIT_CHANNEL_ID)
            if channel is not None:
                try:
                    await channel.send(summary, allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    pass
        log.info("Сброс войны (%s): закрыто %d складов (%s)", label, closed, user)

        text = f"✅ Сброс выполнен ({label}): закрыто складов — **{closed}**."
        if backup_note:
            text += f"\n💾 {backup_note}."
        if failed:
            text += f"\n⚠️ Не удалось обработать карточек: {failed} (проверьте права бота в канале)."
        text += "\nДанные складов сохранены в базе и журнале."
        await interaction.edit_original_response(content=text)

    @discord.ui.button(label="Закрыть все склады", emoji="⚠️", style=discord.ButtonStyle.danger)
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._run(interaction, delete_cards=True)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.done = True
        self.stop()
        await interaction.response.edit_message(content="Сброс отменён.", view=None)


def panel_embed() -> discord.Embed:
    return discord.Embed(
        title="🏛️ СЕКРЕТАРИУМ",
        description="Учёт складов Легиона: список — ниже, у каждого склада своя ветка. Техника — в Префектуре.\n"
                    "В ветке склада — пароль, ♻️ обновить, 🗑️ удалить, ⋯ ещё — изменить.\n"
                    "Личные склады видят только их владельцы и высшее командование.",
        color=discord.Color.dark_red(),
    )


# ---------- команды ----------

def _autocomplete(interaction: discord.Interaction, current: str, column: str) -> list[app_commands.Choice[str]]:
    cur = current.casefold()
    values = sorted({w[column] for w in db.all() if w[column] and can_see(interaction.user, w)}, key=str.casefold)
    return [app_commands.Choice(name=v, value=v) for v in values if cur in v.casefold()][:25]


async def hex_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    return _autocomplete(interaction, current, "region")


async def subregion_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    return _autocomplete(interaction, current, "coords")


ACTION_CHOICES = [app_commands.Choice(name=label, value=key) for key, label in ACTIONS.items()]
STATUS_CHOICES = [app_commands.Choice(name=label, value=key) for key, (label, _) in STATUSES.items()]


class Warehouses(commands.Cog):
    sklad = app_commands.Group(name="склад", description="Учёт складов Легиона", guild_only=True)

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.reminders.start()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """В ветке склада: скриншоты могут кидать Фабрумы и выше, текст — только Консулы, Принцепс и админы."""
        if message.author.bot or message.guild is None:
            return
        if not isinstance(message.channel, discord.Thread):
            return
        if not self.bot.intents.message_content:
            return  # без чтения сообщений бот не видит вложений — ничего не трогаем
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        row = db.conn.execute("SELECT key FROM meta WHERE key LIKE 'wh_thread:%' AND value = ?",
                              (str(message.channel.id),)).fetchone()
        if not row:
            return
        member = message.author
        if is_high(member):
            return
        has_image = any((a.content_type or "").startswith("image/") for a in message.attachments)
        if has_image and is_fabrum_plus(member):
            return
        try:
            await message.delete()
            from cogs.janitor import later
            later(await message.channel.send(
                f"{member.mention} в ветке склада можно только присылать скриншоты"
                + ("" if is_fabrum_plus(member) else " (Фабрум и выше)") + ".",
                allowed_mentions=discord.AllowedMentions(users=True)), 30)
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """При запуске: обновить меню закреплённой панели и список складов.
        Один раз после перехода на список — убрать старые карточки складов из каналов."""
        if getattr(self, "_started", False):
            return
        self._started = True
        # Один раз: Секретариум — только старше Фабрумов (Центурион и выше)
        if not db.conn.execute("SELECT 1 FROM meta WHERE key = 'perm_officers_only'").fetchone():
            if config.CENTURION_ROLE_ID:
                db.grant("create", config.CENTURION_ROLE_ID)
            for role_id in (config.MEMBER_ROLE_ID, config.FABRUM_ROLE_ID):
                if role_id:
                    db.conn.execute("DELETE FROM permissions WHERE role_id = ?", (role_id,))
            db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('perm_officers_only', '1')")
            db.conn.commit()
        row = db.conn.execute("SELECT value FROM meta WHERE key = 'menu_version'").fetchone()
        if not row or row[0] != MENU_VERSION:
            db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('menu_version', ?)", (MENU_VERSION,))
            db.conn.commit()
            for wh in db.all():
                if wh["message_id"] and wh["channel_id"]:
                    channel = self.bot.get_channel(wh["channel_id"])
                    if channel is not None:
                        try:
                            await channel.get_partial_message(wh["message_id"]).delete()
                        except discord.HTTPException:
                            pass
                        await asyncio.sleep(0.7)
                    db.update(wh["id"], touch=False, message_id=None)
        # недоделанные после перезапуска добавления людей в ветки — повторить
        db.conn.execute("DELETE FROM meta WHERE key LIKE 'wh_joined:%' AND value LIKE '%:busy'")
        db.conn.commit()
        # Один раз: Фабрумы работают с общими складами (обновлять, изменять, журнал)
        if config.FABRUM_ROLE_ID and not _meta_get("perm_fabrum_v2"):
            for action in ("search", "create", "password", "edit", "audit"):
                db.grant(action, config.FABRUM_ROLE_ID)
            _meta_set("perm_fabrum_v2", "1")
        if _meta_get("cards_v") != "17":  # офицерские склады — в закрытые ветки (один раз после обновления)
            _meta_set("cards_v", "17")
            _meta_set("threads_v1", "1")
            for wh in db.all():
                if wh["status"] != "closed":
                    await publish_card(self.bot, wh["id"])
                    await asyncio.sleep(1.5)
        channel = self.bot.get_channel(config.SECRETARIUM_CHANNEL_ID)
        if channel is not None:
            def is_panel(m: discord.Message) -> bool:
                return m.author.id == self.bot.user.id and any(
                    getattr(c, "custom_id", None) in ("whp:menu", "whp:add")
                    for r in m.components for c in getattr(r, "children", []))
            try:
                found = False
                for m in await channel.pins():
                    if is_panel(m):
                        await m.edit(embed=panel_embed(), view=panel_view())
                        found = True
                if not found:  # панель открепили — найти и закрепить снова, иначе выложить новую
                    async for m in channel.history(limit=200):
                        if is_panel(m):
                            await m.edit(embed=panel_embed(), view=panel_view())
                            await m.pin(reason="Панель Секретариума")
                            found = True
                            break
                if not found:
                    m = await channel.send(embed=panel_embed(), view=panel_view())
                    await m.pin(reason="Панель Секретариума")
            except discord.HTTPException as e:
                log.warning("Панель Секретариума не обновилась: %s", e)
        await update_lists(self.bot)

    async def cog_unload(self) -> None:
        self.reminders.cancel()

    @tasks.loop(minutes=5)
    async def reminders(self) -> None:
        now = time.time()
        for wh in db.all():
            if wh["status"] == "closed" or not wh["refreshed_at"]:
                continue
            hours = (now - wh["refreshed_at"]) / 3600
            stage = max((n for h, n in REMINDERS if hours >= h), default=0)
            if stage > wh["reminder_stage"]:
                db.update(wh["id"], touch=False, reminder_stage=stage)
                try:
                    await send_reminder(self.bot, wh, stage)
                except Exception:
                    log.exception("Не удалось отправить напоминание о складе %s", wh["id"])
                if stage == 3:
                    await publish_card(self.bot, wh["id"])  # пометить «срок истёк»

    @reminders.before_loop
    async def before_reminders(self) -> None:
        await self.bot.wait_until_ready()

    @sklad.command(name="добавить", description="Зарегистрировать новый склад")
    async def add(self, interaction: discord.Interaction) -> None:
        if not has(interaction.user, "create"):
            await deny(interaction)
            return
        await interaction.response.send_modal(WarehouseForm(interaction.user))

    @sklad.command(name="найти", description="Поиск складов")
    @app_commands.describe(
        запрос="Название или номер склада",
        гекс="Гекс, например Deadlands",
        регион="Регион внутри гекса, например Abandoned Ward",
        владелец="Владелец склада",
        назначение="Назначение склада",
        статус="Статус (по умолчанию — все, кроме закрытых)",
    )
    @app_commands.choices(статус=STATUS_CHOICES)
    @app_commands.autocomplete(гекс=hex_autocomplete, регион=subregion_autocomplete)
    async def find(
        self,
        interaction: discord.Interaction,
        запрос: Optional[str] = None,
        гекс: Optional[str] = None,
        регион: Optional[str] = None,
        владелец: Optional[discord.Member] = None,
        назначение: Optional[str] = None,
        статус: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        user = interaction.user
        if not has(user, "search"):
            await deny(interaction)
            return

        def matches(w: dict) -> bool:
            if not can_see(user, w):
                return False
            if статус is not None:
                if w["status"] != статус.value:
                    return False
            elif w["status"] == "closed":
                return False
            if запрос:
                q = запрос.strip().lstrip("№#").casefold()
                if q != str(w["id"]) and q not in w["name"].casefold():
                    return False
            if гекс and гекс.casefold() not in w["region"].casefold():
                return False
            if регион and регион.casefold() not in w["coords"].casefold():
                return False
            if владелец and w["owner_id"] != владелец.id:
                return False
            if назначение and назначение.casefold() not in w["purpose"].casefold():
                return False
            return True

        found = [w for w in db.all() if matches(w)]
        await send_list(interaction, found, "🔎 Найдено складов", "Ничего не найдено.")

    @sklad.command(name="панель", description="Опубликовать и закрепить панель складов в Секретариуме")
    async def post_panel(self, interaction: discord.Interaction) -> None:
        if not has(interaction.user, "perms"):
            await deny(interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            channel = self.bot.get_channel(config.SECRETARIUM_CHANNEL_ID) or await self.bot.fetch_channel(
                config.SECRETARIUM_CHANNEL_ID
            )
            message = await channel.send(embed=panel_embed(), view=panel_view())
        except discord.HTTPException as e:
            await interaction.followup.send(f"Не удалось опубликовать панель: {e.text or e}", ephemeral=True)
            return
        try:
            await message.pin(reason="Панель складов")
            note = "и закреплена"
        except discord.HTTPException:
            note = (
                "но закрепить её не вышло: дайте боту право «Закреплять сообщения» "
                "(или «Управлять сообщениями») либо закрепите вручную"
            )
        await repost_list(self.bot, channel.id)  # список — сразу под панелью
        await interaction.followup.send(f"✅ Панель опубликована {note}: {message.jump_url}", ephemeral=True)

    @sklad.command(name="обновить_карточки", description="Обновить список складов под панелью")
    async def redraw(self, interaction: discord.Interaction) -> None:
        if not has(interaction.user, "perms"):
            await deny(interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await update_lists(self.bot)
        await interaction.followup.send("✅ Список складов обновлён.", ephemeral=True)

    @sklad.command(name="журнал", description="Журнал действий со складом")
    @app_commands.describe(номер="Номер склада (№ на карточке)")
    async def history(self, interaction: discord.Interaction, номер: int) -> None:
        wh = db.get(номер)
        if wh is None or not can_see(interaction.user, wh):
            await deny(interaction, "Склад не найден.")
            return
        if not can(interaction.user, wh, "audit"):
            await deny(interaction)
            return
        await interaction.response.send_message(embed=history_embed(wh), ephemeral=True)

    @sklad.command(name="права", description="Показать, какие роли что могут делать со складами")
    async def show_perms(self, interaction: discord.Interaction) -> None:
        if not has(interaction.user, "perms"):
            await deny(interaction)
            return
        perms = db.permissions()
        lines = []
        for key, label in ACTIONS.items():
            roles = " ".join(f"<@&{r}>" for r in sorted(perms.get(key, ()))) or "—"
            lines.append(f"**{label}**\n{roles}")
        embed = discord.Embed(
            title="🔐 Права на склады",
            description="\n\n".join(lines)
            + "\n\n*Администраторы сервера могут всё. Владелец склада может изменять свой склад, "
            "менять и получать его пароль и смотреть его журнал. Пароль личного склада получает "
            "только владелец.*",
            color=discord.Color.dark_red(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @sklad.command(name="выдать_право", description="Разрешить роли действие со складами")
    @app_commands.describe(действие="Что разрешить", роль="Какой роли")
    @app_commands.choices(действие=ACTION_CHOICES)
    async def grant(
        self, interaction: discord.Interaction, действие: app_commands.Choice[str], роль: discord.Role
    ) -> None:
        if not has(interaction.user, "perms"):
            await deny(interaction)
            return
        db.grant(действие.value, роль.id)
        db.log(interaction.user.id, None, "perm_grant", f"{действие.name} → {роль.name}")
        await interaction.response.send_message(f"✅ {роль.mention}: разрешено «{действие.name}».", ephemeral=True)

    @sklad.command(name="снять_право", description="Запретить роли действие со складами")
    @app_commands.describe(действие="Что запретить", роль="Какой роли")
    @app_commands.choices(действие=ACTION_CHOICES)
    async def revoke(
        self, interaction: discord.Interaction, действие: app_commands.Choice[str], роль: discord.Role
    ) -> None:
        if not has(interaction.user, "perms"):
            await deny(interaction)
            return
        db.revoke(действие.value, роль.id)
        db.log(interaction.user.id, None, "perm_revoke", f"{действие.name} → {роль.name}")
        await interaction.response.send_message(f"✅ {роль.mention}: запрещено «{действие.name}».", ephemeral=True)

    @sklad.command(name="сбросить_права", description="Вернуть права на склады по умолчанию")
    async def reset(self, interaction: discord.Interaction) -> None:
        if not has(interaction.user, "perms"):
            await deny(interaction)
            return
        db.reset_permissions()
        db.log(interaction.user.id, None, "perm_reset")
        await interaction.response.send_message("✅ Права сброшены по умолчанию.", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    global db
    if not config.SECRETARIUM_CHANNEL_ID:
        log.warning("SECRETARIUM_CHANNEL_ID не задан — модуль складов выключен. Запустите: python setup.py")
        return
    db = DB(DB_PATH)
    bot.add_dynamic_items(CardButton, CardMenu)
    bot.add_view(PanelView())
    await bot.add_cog(Warehouses(bot))
