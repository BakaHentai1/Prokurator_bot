"""⚙️ Пульт бота (перенесён из TRIBUNUS): меню «Панели Сената» → «Пульт бота (Принцепс)». Работает только у владельца
сервера, все ответы видит он один. Ни канала, ни роли, ни прав для пульта не нужно, в чаты он ничего не пишет.

Статус и «когда молчал», последние ошибки, «Бэкап», «Перезапуск», кто брал пароли складов, поиск твинков.
Бот живёт на телефоне: Android может закрыть Termux, усыпить его или оставить без сети. Такие промежутки и последние
ошибки лежат в data/pulse.json (в ежедневную копию не идут).
"""
import collections
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

import discord
from discord import ui
from discord.ext import commands, tasks

import config

log = logging.getLogger("control")
STARTED = time.time()
FILE = config.DATA_DIR / "pulse.json"      # {"alive": время, "silences": [[причина, с, по]], "errors": [[время, текст]]}
PULSE = 10                                 # секунд между отметками
SHOW = 14 * 60                             # ответы пульта живут дольше обычных 30 секунд: их надо успеть прочитать
REASONS = {"off": "был выключен", "sleep": "телефон его усыпил", "net": "не было связи"}
ERRORS: collections.deque = collections.deque(maxlen=200)
_new_errors = False


# ---------- память пульта ----------

def _read() -> dict:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(**fields) -> None:
    data = {**_read(), **fields}
    try:
        FILE.parent.mkdir(exist_ok=True)
        tmp = FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(FILE)
    except OSError as e:
        log.warning("Пульт: не записано: %s", e)


class ErrorCollector(logging.Handler):
    """Запоминает ошибки бота. Обрывы интернета не считаем: бот переподключается сам."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.setFormatter(logging.Formatter("%(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        global _new_errors
        if record.name.startswith("discord.") and "reconnect" in record.getMessage().lower():
            return
        try:
            text = self.format(record)
        except Exception:
            text = str(record.msg)
        ERRORS.append([int(time.time()), text if len(text) < 900 else text[:300] + "\n…\n" + text[-550:]])
        _new_errors = True


def note_silence(why: str, start: float, end: float) -> None:
    rows = [r for r in _read().get("silences", []) if r[2] > end - 7 * 86400]
    _write(silences=(rows + [[why, int(start), int(end)]])[-30:])
    log.warning("Бот молчал %d с: %s", end - start, REASONS[why])


# ---------- тексты ----------

def human(seconds: float) -> str:
    d, rest = divmod(int(seconds), 86400)
    h, rest = divmod(rest, 3600)
    return (f"{d} д " if d else "") + f"{h} ч {rest // 60} мин"


def status_embed(bot) -> discord.Embed:
    from cogs.backup import last_backup
    now = time.time()
    dbs = list(config.DATA_DIR.glob("*.db"))
    size = sum(p.stat().st_size for p in dbs) / 1024 / 1024
    quiet = [f"<t:{a}:t>–<t:{b}:t> {REASONS.get(why, why)}" for why, a, b in _read().get("silences", []) if b > now - 86400]
    ping = bot.latency
    e = discord.Embed(title="⚙️ Пульт бота", color=discord.Color.dark_red())
    e.add_field(name="Работает", value=human(now - STARTED))
    e.add_field(name="Задержка", value=f"{ping * 1000:.0f} мс" if ping == ping and ping < 1000 else "нет связи")
    e.add_field(name="Ошибок", value=f"за час: {sum(t > now - 3600 for t, _ in ERRORS)} · "
                                     f"за сутки: {sum(t > now - 86400 for t, _ in ERRORS)}")
    e.add_field(name="Базы", value=f"{len(dbs)} шт. · {size:.1f} МБ")
    e.add_field(name="Последний бэкап", value=f"<t:{int(last_backup())}:R>" if last_backup() else "ещё не было")
    e.add_field(name="Молчал за сутки", value="\n".join(quiet[-8:]) or "не замечено", inline=False)
    return e


def errors_text() -> list[str]:
    """Последние 10 ошибок, одинаковые подряд склеены."""
    rows: list[list] = []
    for ts, text in ERRORS:
        if rows and rows[-1][1].splitlines()[:1] == text.splitlines()[:1]:
            rows[-1] = [ts, text, rows[-1][2] + 1]
        else:
            rows.append([ts, text, 1])
    if not rows:
        return ["Ошибок не было."]
    return [f"<t:{ts}:f>" + (f" · {n} раз" if n > 1 else "") + "\n```" + text.replace("```", "'''") + "```"
            for ts, text, n in reversed(rows[-10:])]


def chunks(lines: list[str], size: int = 1900) -> list[str]:
    out, cur = [], ""
    for ln in lines:
        if cur and len(cur) + len(ln) + 1 > size:
            out.append(cur)
            cur = ""
        cur += ln[:size] + "\n"
    return out + [cur] if cur else out


def esc(text: str) -> str:
    return discord.utils.escape_markdown(text)


def _name(guild, uid: int) -> str:
    m = guild.get_member(uid)
    return f"{esc(m.display_name)} (`{m.name}`)" if m else f"ушёл с сервера, ID {uid}"


def takers(since: float) -> dict[int, int]:
    """Кто брал пароли складов: id → сколько раз."""
    from cogs import warehouses as W
    if W.db is None:
        return {}
    return {r[0]: r[1] for r in W.db.conn.execute(
        "SELECT user_id, COUNT(*) FROM audit_log WHERE action = 'password_view' AND ts >= ? "
        "GROUP BY user_id ORDER BY COUNT(*) DESC", (int(since),))}


def passwords_text(guild) -> list[str]:
    from cogs import warehouses as W
    month = takers(time.time() - 30 * 86400)
    lines = ["🔑 **Кто брал пароли складов за 30 дней**"]
    lines += [f"• {_name(guild, uid)}: {n}" for uid, n in month.items()] or ["• никто"]
    labels = {"password_view": "получил пароль", "password_change": "сменил пароль", "owner": "сменил владельца",
              "create": "создал склад"}
    rows = W.db.conn.execute(
        "SELECT a.ts, a.user_id, a.action, a.warehouse_id, w.name FROM audit_log a "
        "LEFT JOIN warehouses w ON w.id = a.warehouse_id "
        "WHERE a.action IN ('password_view', 'password_change', 'owner', 'create') ORDER BY a.id DESC LIMIT 30"
    ).fetchall() if W.db else []
    lines += ["", "**Последние 30 действий**"]
    lines += [f"• <t:{r[0]}:f> · {_name(guild, r[1])} — {labels[r[2]]}: №{r[3]} «{esc(r[4] or 'удалён')}»"
              for r in rows] or ["• записей нет"]
    return lines


def find_target(guild, query: str):
    q = query.strip().lstrip("@").casefold()
    if q.isdigit() and guild.get_member(int(q)):
        return guild.get_member(int(q))

    def names(m):
        return (m.name.casefold(), m.display_name.casefold(), (m.global_name or "").casefold())
    return next((m for m in guild.members if q in names(m)), None) or \
        next((m for m in guild.members if any(q in n for n in names(m))), None)


def twins_text(guild, target) -> list[str]:
    """Похожие аккаунты: зашли рядом по времени, молодые, похожий ник или аватарка, брали пароли."""
    def nick(m):
        return " ".join(sorted({m.name.casefold(), m.display_name.casefold(), (m.global_name or "").casefold()} - {""}))
    now = datetime.now(timezone.utc)
    took = takers((now - timedelta(days=30)).timestamp())
    joined = getattr(target, "joined_at", None)
    lines = [f"🕵️ **Похожие на {esc(target.display_name)}** (`{target.name}`)",
             f"Аккаунт создан <t:{int(target.created_at.timestamp())}:D>"
             + (f", на сервере с <t:{int(joined.timestamp())}:f>" if joined else " · сейчас не на сервере"), ""]
    found = []
    for m in guild.members:
        if m.id == target.id or m.bot:
            continue
        why, score = [], 0
        if m.joined_at and joined and abs((m.joined_at - joined).total_seconds()) < 48 * 3600:
            why.append("зашёл в пределах 2 суток от него")
            score += 2
        if (now - m.created_at).days < 30:
            why.append(f"аккаунту {(now - m.created_at).days} дн.")
            score += 2
        if abs((m.created_at - target.created_at).days) <= 3:
            why.append("аккаунт создан в те же дни")
            score += 2
        ratio = SequenceMatcher(None, nick(m), nick(target)).ratio()
        if ratio >= 0.6:
            why.append(f"похожий ник ({int(ratio * 100)}%)")
            score += 3
        if m.avatar and target.avatar and m.avatar.key == target.avatar.key:
            why.append("одинаковая аватарка")
            score += 5
        if m.id in took:
            why.append(f"брал пароли складов ({took[m.id]} раз за 30 дней)")
            score += 1
        if score >= 3:
            found.append((score, m, why))
    found.sort(key=lambda x: -x[0])
    lines += [f"• **{esc(m.display_name)}** (`{m.name}`, ID {m.id}): {', '.join(why)}" for _, m, why in found[:25]]
    if not found:
        lines.append("Похожих нет.")
    return lines + ["", "Чем выше в списке, тем больше совпадений. Это подсказка, а не доказательство."]


# ---------- кнопки ----------

async def owner_only(interaction: discord.Interaction) -> bool:
    if interaction.guild is not None and interaction.user.id == interaction.guild.owner_id:
        return True
    await interaction.response.send_message("⛔ Пульт открыт только Принцепсу.", ephemeral=True)
    return False


async def tell(interaction: discord.Interaction, texts: list[str]) -> None:
    from cogs.janitor import forget_later, track
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
    forget_later(interaction, ttl=SHOW)   # первый ответ занимает место «бот думает», а у того срок 30 секунд
    for text in texts:
        msg = await interaction.followup.send(text, ephemeral=True, wait=True,
                                              allowed_mentions=discord.AllowedMentions.none())
        track(interaction, msg.id, ttl=SHOW)


async def open_panel(interaction: discord.Interaction) -> None:
    if not await owner_only(interaction):
        return
    from cogs.janitor import forget_later, track
    await interaction.response.defer(ephemeral=True, thinking=True)
    forget_later(interaction, ttl=SHOW)
    msg = await interaction.followup.send(embed=status_embed(interaction.client), view=ControlView(), ephemeral=True,
                                          wait=True)
    track(interaction, msg.id, ttl=SHOW)


def restart() -> None:
    os.execv(sys.executable, [sys.executable] + sys.argv)


class TwinModal(ui.Modal, title="Найти твинка"):
    who = ui.TextInput(label="Ник или ID в Discord", max_length=60, placeholder="Например: Renkeyr")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await owner_only(interaction):
            return
        target = find_target(interaction.guild, self.who.value)
        if target is None:   # уже забанен — ищем в банах
            q = self.who.value.strip().lstrip("@").casefold()
            try:
                async for ban in interaction.guild.bans(limit=1000):
                    if q in (str(ban.user.id), ban.user.name.casefold(), (ban.user.global_name or "").casefold()):
                        target = ban.user
                        break
            except discord.HTTPException:
                pass
        if target is None and self.who.value.strip().isdigit():
            try:
                target = await interaction.client.fetch_user(int(self.who.value))
            except discord.HTTPException:
                pass
        await tell(interaction, chunks(twins_text(interaction.guild, target)) if target else
                   ["Не нашёл такого на сервере и в банах. Если человек ушёл, впиши его ID."])


class ControlView(ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=SHOW)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await owner_only(interaction)

    @ui.button(label="Обновить", emoji="📊", style=discord.ButtonStyle.secondary, row=0)
    async def status(self, interaction: discord.Interaction, button: ui.Button) -> None:
        from cogs.janitor import track
        await interaction.response.edit_message(embed=status_embed(interaction.client), view=self)
        if interaction.message is not None:
            track(interaction, interaction.message.id, ttl=SHOW)

    @ui.button(label="Ошибки", emoji="⚠️", style=discord.ButtonStyle.secondary, row=0)
    async def errors(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await tell(interaction, chunks(errors_text()))

    @ui.button(label="Бэкап", emoji="💾", style=discord.ButtonStyle.secondary, row=0)
    async def backup(self, interaction: discord.Interaction, button: ui.Button) -> None:
        from cogs.backup import send_backup
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not config.AUDIT_CHANNEL_ID:
            await tell(interaction, ["Канал «Инвентариум» не настроен, копию отправить некуда."])
            return
        try:
            text = await send_backup(interaction.client, f"вручную: {interaction.user}")
        except discord.HTTPException as e:
            text = f"Не удалось отправить копию: {e.text or e}"
        await tell(interaction, [text])

    @ui.button(label="Перезапуск", emoji="🔄", style=discord.ButtonStyle.danger, row=0)
    async def restart(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.send_message("🔄 Перезапускаюсь, это займёт около минуты.", ephemeral=True)
        log.warning("Перезапуск с пульта")
        restart()

    @ui.button(label="Кто брал пароли", emoji="🔑", style=discord.ButtonStyle.primary, row=1)
    async def passwords(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await tell(interaction, chunks(passwords_text(interaction.guild)))

    @ui.button(label="Найти твинка", emoji="🕵️", style=discord.ButtonStyle.primary, row=1)
    async def twin(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.send_modal(TwinModal())


# ---------- пульс ----------

class Control(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.beat = None   # последняя отметка «жив»
        self.lost = None   # с какого времени нет связи
        self.collector = ErrorCollector()

    async def cog_load(self) -> None:
        data, now = _read(), time.time()
        ERRORS.extend(data.get("errors", []))
        logging.getLogger().addHandler(self.collector)
        if data.get("alive") and now - data["alive"] > 180:   # обычный перезапуск короче
            note_silence("off", data["alive"], now)
        self.pulse.start()

    async def cog_unload(self) -> None:
        logging.getLogger().removeHandler(self.collector)
        self.pulse.cancel()

    @tasks.loop(seconds=PULSE)
    async def pulse(self) -> None:
        self.tick(time.time())

    def tick(self, now: float) -> None:
        global _new_errors
        if self.beat and now - self.beat > 60:
            note_silence("sleep", self.beat, now)
        self.beat = now
        if _new_errors:
            _new_errors = False
            _write(alive=int(now), errors=list(ERRORS)[-30:])
        elif now - _read().get("alive", 0) >= 60:
            _write(alive=int(now))

    @commands.Cog.listener()
    async def on_disconnect(self) -> None:
        self.lost = self.lost or time.time()

    def back(self) -> None:
        if self.lost and time.time() - self.lost > 20:
            note_silence("net", self.lost, time.time())
        self.lost = None

    @commands.Cog.listener()
    async def on_connect(self) -> None:
        self.back()

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        self.back()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Control(bot))
