"""Защита сервера: закрытый канал «логи» в разделе «Система» (видят только Принцепс и Сенаторы).

1. Удалённые и изменённые сообщения людей: автор, канал, текст, кто удалил. Тексты хранятся 30 дней на телефоне
   (data/audit.db), в ежедневную копию не попадают.
2. Контроль званий: Принцепса и Сенатора выдаёт только владелец сервера, Консула — ещё и Сенаторы. Кнопки самого
   Прокуратора (выборы, повышения) не ограничены. Чужую выдачу бот снимает; владелец может вернуть роль кнопкой.
3. Новые боты, вебхуки и изменённые права ролей, если это сделал не владелец.
Никого не пингует. Канал создаётся один раз; удалили вручную — сам не возвращается.
"""
import asyncio
import io
import json
import logging
import re
import time
from datetime import datetime

import discord
from discord.ext import commands, tasks

import config
from cogs import store
from cogs.util import connect_db

log = logging.getLogger("guard")
CHANNEL_NAME = "логи"
KEEP = 30 * 86400
RED, ORANGE = 0xB03A2E, 0xE67E22
A = discord.AuditLogAction
NOBODY = discord.AllowedMentions.none()


class DB:
    def __init__(self, path) -> None:
        path.parent.mkdir(exist_ok=True)
        self.conn = connect_db(path)
        self.conn.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, channel_id INTEGER, "
                          "author_id INTEGER, author TEXT, content TEXT, files TEXT, ts INTEGER)")
        self.conn.commit()

    def save(self, *row) -> None:
        self.conn.execute("INSERT OR REPLACE INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)", row)
        self.conn.commit()

    def get(self, mid: int):
        row = self.conn.execute("SELECT * FROM messages WHERE id = ?", (mid,)).fetchone()
        return dict(zip(("id", "channel_id", "author_id", "author", "content", "files", "ts"), row)) if row else None

    def pop(self, ids) -> list[dict]:
        rows = [r for r in map(self.get, sorted(ids)) if r]
        self.conn.executemany("DELETE FROM messages WHERE id = ?", [(r["id"],) for r in rows])
        self.conn.commit()
        return rows

    def edit(self, mid: int, content: str) -> None:
        self.conn.execute("UPDATE messages SET content = ? WHERE id = ?", (content, mid))
        self.conn.commit()

    def prune(self) -> None:
        self.conn.execute("DELETE FROM messages WHERE ts < ?", (int(time.time()) - KEEP,))
        self.conn.commit()


db = None


def short(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n] + "…"


async def log_channel(client):
    cid = store.get("log_channel")
    if cid:
        return client.get_channel(cid)
    from cogs.roles_setup import system_category
    guild = client.get_guild(config.GUILD_ID)
    cat = system_category(guild) if guild else None
    if cat is None:
        log.warning("Раздел «Система» не найден — канал «логи» не создан")
        return None
    see = discord.PermissionOverwrite(view_channel=True, read_message_history=True)
    overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                  guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True,
                                                        attach_files=True, read_message_history=True)}
    overwrites.update({r: see for r in map(guild.get_role, filter(None, (config.PRINCEPS_ROLE_ID,
                                                                         config.SENATE_ROLE_ID))) if r is not None})
    try:
        ch = await guild.create_text_channel(CHANNEL_NAME, category=cat, overwrites=overwrites, reason="Защита сервера")
    except discord.HTTPException as e:
        log.error("Канал «логи» не создан: %s", e)
        return None
    store.put("log_channel", ch.id)
    return ch


async def report(client, title: str, text: str, color: int = RED, **kwargs) -> None:
    ch = await log_channel(client)
    if ch is None:
        return
    e = discord.Embed(title=title, description=short(text, 4000), color=color, timestamp=discord.utils.utcnow())
    try:
        await ch.send(embed=e, allowed_mentions=NOBODY, silent=True, **kwargs)
    except discord.HTTPException as err:
        log.warning("Запись в «логи» не ушла: %s", err)


def may_grant(guild, user_id, role_id: int) -> bool:
    """Мог ли этот человек выдать звание."""
    if user_id in (guild.owner_id, guild.me.id):
        return True
    if role_id != config.CONSUL_ROLE_ID:
        return False
    giver = guild.get_member(user_id or 0)
    ids = {config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID} - {0}
    return giver is not None and any(r.id in ids for r in giver.roles)


class ReturnRole(discord.ui.DynamicItem[discord.ui.Button], template=r"guard:ok:(?P<uid>\d+):(?P<rid>\d+)"):
    def __init__(self, uid: int, rid: int) -> None:
        super().__init__(discord.ui.Button(label="Вернуть роль", emoji="✅", style=discord.ButtonStyle.success,
                                           custom_id=f"guard:ok:{uid}:{rid}"))
        self.uid, self.rid = uid, rid

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(int(match["uid"]), int(match["rid"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if interaction.user.id != guild.owner_id:
            await interaction.response.send_message("⛔ Вернуть роль может только владелец сервера.", ephemeral=True)
            return
        member, role = guild.get_member(self.uid), guild.get_role(self.rid)
        if member is None or role is None:
            await interaction.response.send_message("Человека или роли уже нет на сервере.", ephemeral=True)
            return
        try:
            await member.add_roles(role, reason="Подтвердил владелец сервера")
        except discord.HTTPException as e:
            await interaction.response.send_message(f"Не смог вернуть роль: {e}", ephemeral=True)
            return
        e = interaction.message.embeds[0]
        e.description += "\n\n✅ Владелец подтвердил, роль возвращена."
        await interaction.response.edit_message(embed=e, view=None)


class Guard(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.counts: dict[int, int] = {}   # запись журнала аудита → сколько удалений (Discord их склеивает)
        self.started = False

    async def cog_load(self) -> None:
        self.pruner.start()

    async def cog_unload(self) -> None:
        self.pruner.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        guild = self.bot.get_guild(config.GUILD_ID)
        if self.started or guild is None:
            return
        self.started = True
        await log_channel(self.bot)
        try:
            async for e in guild.audit_logs(limit=20, action=A.message_delete):
                self.counts[e.id] = getattr(e.extra, "count", 1)
        except discord.HTTPException as e:
            log.warning("Журнал аудита недоступен: %s", e)

    # ---------- сообщения ----------

    def ours(self, guild_id, channel_id) -> bool:
        return guild_id == config.GUILD_ID and channel_id != store.get("log_channel")

    @commands.Cog.listener()
    async def on_message(self, m: discord.Message) -> None:
        if (m.author.bot or m.guild is None or not self.ours(m.guild.id, m.channel.id)
                or m.type not in (discord.MessageType.default, discord.MessageType.reply)):
            return
        files = json.dumps([a.filename for a in m.attachments], ensure_ascii=False)
        db.save(m.id, m.channel.id, m.author.id, str(m.author), m.content, files, int(m.created_at.timestamp()))

    async def deleter(self, guild, author_id: int, channel_id: int):
        """Кто удалил чужое сообщение. None — сам автор: своё удаление Discord в журнал не пишет."""
        try:
            async for e in guild.audit_logs(limit=8, action=A.message_delete):
                count, old = getattr(e.extra, "count", 1), self.counts.get(e.id)
                self.counts[e.id] = count
                age = (discord.utils.utcnow() - e.created_at).total_seconds()
                fresh = age < 60 if old is None else count > old
                if (fresh and getattr(e.target, "id", None) == author_id
                        and getattr(getattr(e.extra, "channel", None), "id", None) == channel_id):
                    return e.user
        except discord.HTTPException as e:
            log.warning("Журнал аудита: %s", e)
        return None

    @commands.Cog.listener()
    async def on_raw_message_delete(self, p) -> None:
        if not self.ours(p.guild_id, p.channel_id):
            return
        rows = db.pop([p.message_id])
        if not rows:   # сообщение бота или старее журнала
            return
        r = rows[0]
        await asyncio.sleep(1.5)   # запись в журнале аудита появляется чуть позже
        who = await self.deleter(self.bot.get_guild(p.guild_id), r["author_id"], r["channel_id"])
        if who is not None and who.id == self.bot.user.id:   # уборка самого бота
            return
        files = json.loads(r["files"])
        await report(self.bot, "🗑 Удалено сообщение",
                     f"**Автор:** <@{r['author_id']}> · {r['author']}\n**Канал:** <#{r['channel_id']}>\n"
                     f"**Написано:** <t:{r['ts']}:f>\n**Удалил:** {who.mention if who else 'сам автор'}\n\n"
                     + (short(r["content"], 3000) or "*без текста*") + ("\n\n📎 " + ", ".join(files) if files else ""))

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, p) -> None:
        if not self.ours(p.guild_id, p.channel_id):
            return
        rows = db.pop(p.message_ids)
        if not rows:
            return
        from cogs.operations import local_tz
        lines = [f"[{datetime.fromtimestamp(r['ts'], local_tz()):%d.%m %H:%M}] {r['author']}: {r['content']}"
                 + (f"  📎 {', '.join(json.loads(r['files']))}" if r["files"] != "[]" else "") for r in rows]
        await report(self.bot, "🗑 Массовое удаление", f"**Канал:** <#{p.channel_id}>\n**Сообщений:** "
                     f"{len(p.message_ids)}, тексты людей — в файле ({len(rows)})",
                     file=discord.File(io.BytesIO("\n".join(lines).encode()), "udalennye.txt"))

    @commands.Cog.listener()
    async def on_raw_message_edit(self, p) -> None:
        if not self.ours(p.guild_id, p.channel_id) or "content" not in p.data:
            return
        r, new = db.get(p.message_id), p.data.get("content") or ""
        if r is None or r["content"] == new:
            return
        db.edit(p.message_id, new)
        await report(self.bot, "✏️ Изменено сообщение",
                     f"**Автор:** <@{r['author_id']}> · {r['author']}\n**Канал:** <#{r['channel_id']}> · "
                     f"[к сообщению](https://discord.com/channels/{p.guild_id}/{p.channel_id}/{p.message_id})\n\n"
                     f"**Было:**\n{short(r['content'], 1700)}\n\n**Стало:**\n{short(new, 1700)}", ORANGE)

    # ---------- звания, боты, вебхуки, права ----------

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        guild = entry.guild
        if guild.id != config.GUILD_ID:
            return
        if entry.action is A.member_role_update:
            await self.check_ranks(guild, entry)
            return
        if entry.user_id in (guild.owner_id, guild.me.id):
            return
        who = f"<@{entry.user_id}>"
        if entry.action is A.bot_add:
            await report(self.bot, "🤖 Новый бот на сервере", f"<@{entry.target.id}>, добавил {who}. Проверь его права.")
        elif entry.action is A.webhook_create:
            await report(self.bot, "🪝 Новый вебхук", f"Создал {who}. Если он не нужен, удали его в настройках канала.")
        elif entry.action is A.role_update:
            was, now = (getattr(x, "permissions", None) for x in (entry.changes.before, entry.changes.after))
            if was is None or now is None or was == now:
                return
            on = [k for k, v in now if v and not getattr(was, k)]
            off = [k for k, v in was if v and not getattr(now, k)]
            await report(self.bot, "⚙️ Изменены права роли", f"<@&{entry.target.id}>, изменил {who}."
                         + (f"\n➕ {', '.join(on)}" if on else "") + (f"\n➖ {', '.join(off)}" if off else ""), ORANGE)

    async def check_ranks(self, guild, entry) -> None:
        ranks = {config.PRINCEPS_ROLE_ID, config.SENATE_ROLE_ID, config.CONSUL_ROLE_ID} - {0}
        for r in getattr(entry.changes.after, "roles", None) or []:
            if r.id not in ranks or may_grant(guild, entry.user_id, r.id):
                continue
            member, role = guild.get_member(entry.target.id), guild.get_role(r.id)
            view = None
            if member is None or role is None:
                done = "Снять не смог: человека нет на сервере."
            else:
                try:
                    await member.remove_roles(role, reason="Звание выдано без права")
                    done = "Роль снята."
                    view = discord.ui.View(timeout=None).add_item(ReturnRole(member.id, role.id))
                except discord.HTTPException as e:
                    done = f"⚠️ Снять не смог ({e.status}): роль стоит выше бота. Сними вручную."
            await report(self.bot, "🚨 Звание выдано без права",
                         f"<@{entry.user_id}> выдал <@&{r.id}> → <@{entry.target.id}>.\n{done}",
                         **({"view": view} if view else {}))

    @tasks.loop(hours=12)
    async def pruner(self) -> None:
        db.prune()
        if len(self.counts) > 500:
            self.counts = dict(sorted(self.counts.items())[-50:])


async def setup(bot: commands.Bot) -> None:
    global db
    db = DB(config.DATA_DIR / "audit.db")
    bot.add_dynamic_items(ReturnRole)
    await bot.add_cog(Guard(bot))
