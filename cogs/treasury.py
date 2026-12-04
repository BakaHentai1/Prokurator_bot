"""Казна Легиона: денарии 🪙, жалование по званию, ставки на бои арены, призы турниров.

• Жалование — раз в неделю (воскресенье, 18:00 по времени сервера) по высшему званию легионера.
  Ставки по званиям меняет командование: /казна ставка_жалования. Пропущенная из-за выключенного
  бота выплата проходит при следующем запуске (один раз).
• Ставки — на дуэлях и турнирных боях: в Арене появляется карточка «💰 Ставки» с кнопками за каждого
  бойца. Ставки принимаются до начала 2-го раунда. Банк делят победившие — пропорционально ставке.
  Ничья, ставки только на одного бойца или перезапуск бота — все ставки возвращаются.
• Турниры: взнос участника и призовой фонд казны выбираются при объявлении; победитель забирает всё.
  Выход из турнира и отмена возвращают взнос.
• Каждое движение денег пишется в журнал. Данные — в отдельном файле data/treasury.db.
Команды: /кошелёк, /перевести, /казна (командование): выдать, снять, жалование, ставка_жалования,
выплатить, журнал.
"""
import asyncio
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from cogs.util import connect_db, SqlMixin

log = logging.getLogger("treasury")

DB_PATH: Path = config.DATA_DIR / "treasury.db"
COIN = "🪙"
MIN_BET = 5
PAYDAY = (6, 18)      # воскресенье, 18:00 (по TZ_OFFSET)
# звание: (название, имя поля в config, ставка по умолчанию) — по убыванию
RANKS = [
    ("princeps", "Принцепс", "PRINCEPS_ROLE_ID", 300),
    ("senate", "Сенатор", "SENATE_ROLE_ID", 250),
    ("consul", "Консул", "CONSUL_ROLE_ID", 200),
    ("legate", "Легат", "LEGATE_ROLE_ID", 150),
    ("centurion", "Центурион", "CENTURION_ROLE_ID", 100),
    ("fabrum", "Фабрум", "FABRUM_ROLE_ID", 75),
    ("member", "Легионер", "MEMBER_ROLE_ID", 50),
]
FEES = [0, 10, 25, 50, 100]
PRIZES = [0, 100, 250, 500, 1000]

db: "DB" = None
LOCK = asyncio.Lock()
STARTED = int(time.time())   # бои, начатые до запуска бота, уже не закончатся


def money(n: int) -> str:
    return f"{n:,}".replace(",", " ") + f" {COIN}"


class DB(SqlMixin):
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(exist_ok=True)
        self.conn = connect_db(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS accounts (
                user_id INTEGER PRIMARY KEY,
                balance INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS ledger (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                delta   INTEGER NOT NULL,
                balance INTEGER NOT NULL,
                kind    TEXT NOT NULL,      -- salary / grant / fine / transfer / bet / bet_win / refund / fee / prize
                note    TEXT,
                by_id   INTEGER,
                ts      INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS fights (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                a_id       INTEGER NOT NULL,
                b_id       INTEGER NOT NULL,
                a_name     TEXT,
                b_name     TEXT,
                status     TEXT NOT NULL DEFAULT 'open',   -- open / closed / done
                channel_id INTEGER,
                message_id INTEGER,
                winner_id  INTEGER,
                ts         INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bets (
                fight_id  INTEGER NOT NULL,
                bettor_id INTEGER NOT NULL,
                on_id     INTEGER NOT NULL,
                amount    INTEGER NOT NULL,
                status    TEXT NOT NULL DEFAULT 'open',    -- open / won / lost / refund
                payout    INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (fight_id, bettor_id)
            );
            CREATE TABLE IF NOT EXISTS tprize (
                tournament_id INTEGER PRIMARY KEY,
                fee           INTEGER NOT NULL DEFAULT 0,
                prize         INTEGER NOT NULL DEFAULT 0,
                paid          INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS tentry (
                tournament_id INTEGER NOT NULL,
                user_id       INTEGER NOT NULL,
                fee           INTEGER NOT NULL,
                PRIMARY KEY (tournament_id, user_id)
            );
            CREATE INDEX IF NOT EXISTS ledger_user ON ledger (user_id, id);
            """
        )
        self.conn.commit()


# ================= СЧЕТА =================

def balance(uid: int) -> int:
    rows = db.q("SELECT balance FROM accounts WHERE user_id = ?", (uid,))
    return rows[0]["balance"] if rows else 0


def _move(uid: int, delta: int, kind: str, note: str = "", by: Optional[int] = None,
          allow_negative: bool = False) -> bool:
    """Одна проводка (вызывать внутри транзакции). False — не хватает денег."""
    cur = balance(uid)
    if delta < 0 and cur + delta < 0 and not allow_negative:
        return False
    db.conn.execute("INSERT INTO accounts (user_id, balance) VALUES (?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET balance = balance + ?", (uid, delta, delta))
    db.conn.execute("INSERT INTO ledger (user_id, delta, balance, kind, note, by_id, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (uid, delta, cur + delta, kind, note[:200], by, int(time.time())))
    return True


def change(uid: int, delta: int, kind: str, note: str = "", by: Optional[int] = None,
           allow_negative: bool = False) -> bool:
    if delta == 0:
        return True
    with db.conn:
        return _move(uid, delta, kind, note, by, allow_negative)


def transfer(src: int, dst: int, amount: int) -> bool:
    if amount <= 0 or src == dst:
        return False
    with db.conn:
        if not _move(src, -amount, "transfer", f"→ <@{dst}>", src):
            return False
        _move(dst, amount, "transfer", f"← <@{src}>", src)
    return True


def rich(limit: int = 10) -> list[dict]:
    return db.q("SELECT user_id, balance FROM accounts WHERE balance > 0 ORDER BY balance DESC, user_id LIMIT ?",
                (limit,))


def rich_embed(viewer: Optional[discord.abc.User] = None) -> discord.Embed:
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"{medals[i] if i < 3 else f'**{i + 1}.**'} <@{r['user_id']}> — {money(r['balance'])}"
             for i, r in enumerate(rich())]
    e = discord.Embed(title="💰 Богачи Легиона — топ 10", color=discord.Color.gold(),
                      description="\n".join(lines) or "Казна ещё не платила жалования.")
    if viewer is not None:
        e.add_field(name="Твой кошелёк", value=money(balance(viewer.id)), inline=False)
    return e


# ================= ЖАЛОВАНИЕ =================

def rates() -> dict[str, int]:
    saved = json.loads(db.meta("rates") or "{}")
    return {k: int(saved.get(k, default)) for k, _, _, default in RANKS}


def rank_of(member) -> Optional[str]:
    ids = {r.id for r in getattr(member, "roles", [])}
    for key, _, field, _ in RANKS:
        rid = getattr(config, field, 0)
        if rid and rid in ids:
            return key
    return None


RANK_NAME = {k: name for k, name, _, _ in RANKS}


def next_payday(after: float) -> int:
    from cogs.operations import local_tz
    tz = local_tz()
    d = datetime.fromtimestamp(after, tz)
    day, hour = PAYDAY
    cand = d.replace(hour=hour, minute=0, second=0, microsecond=0) + timedelta(days=(day - d.weekday()) % 7)
    if cand.timestamp() <= after:
        cand += timedelta(days=7)
    return int(cand.timestamp())


async def pay_salaries(client: discord.Client, by: Optional[int] = None) -> tuple[int, int]:
    """Жалование всем легионерам по высшему званию. Возвращает (сколько человек, сумма)."""
    guild = client.get_guild(config.GUILD_ID)
    if guild is None:
        return 0, 0
    r = rates()
    count = total = 0
    async with LOCK:
        with db.conn:
            for m in guild.members:
                if m.bot:
                    continue
                key = rank_of(m)
                if key and r[key] > 0:
                    _move(m.id, r[key], "salary", f"жалование · {RANK_NAME[key]}", by)
                    count += 1
                    total += r[key]
            db.conn.execute("INSERT OR REPLACE INTO meta VALUES ('last_pay', ?)", (str(int(time.time())),))
    log.info("Жалование: %d легионеров, %d денариев", count, total)
    return count, total


async def announce_pay(client: discord.Client, count: int, total: int) -> None:
    channel = client.get_channel(config.LEGION_CHAT_CHANNEL_ID or 0)
    if channel is None or not count:
        return
    lines = " · ".join(f"{RANK_NAME[k]} {v}" for k, v in rates().items() if v)
    e = discord.Embed(title="💰 Жалование выплачено", color=discord.Color.gold(),
                      description=f"Казна выдала **{money(total)}** — {count} легионерам.\n"
                                  f"Ставки: {lines}\nКошелёк — `/кошелёк`. Ставки на бои — в Арене Колизея.")
    try:
        await channel.send(embed=e)
    except discord.HTTPException as e:
        log.warning("Объявление о жаловании: %s", e)


# ================= СТАВКИ НА БОИ =================

def _bets(fid: int) -> list[dict]:
    return db.q("SELECT * FROM bets WHERE fight_id = ?", (fid,))


def bets_embed(fid: int) -> discord.Embed:
    f = db.q("SELECT * FROM fights WHERE id = ?", (fid,))[0]
    rows = _bets(fid)
    pool = {f["a_id"]: 0, f["b_id"]: 0}
    people = {f["a_id"]: 0, f["b_id"]: 0}
    for b in rows:
        pool[b["on_id"]] += b["amount"]
        people[b["on_id"]] += 1
    total = sum(pool.values())

    def side(uid: int, name: str) -> str:
        k = f" · ×{total / pool[uid]:.2f}" if pool[uid] and total > pool[uid] else ""
        return f"**{name}** — {money(pool[uid])} ({people[uid]}){k}"

    state = {"open": f"Ставки до начала 2-го раунда · от {MIN_BET} {COIN}",
             "closed": "⏳ Ставки закрыты — идёт бой", "done": "🏁 Бой окончен"}[f["status"]]
    e = discord.Embed(title=f"💰 Ставки: {f['a_name']} vs {f['b_name']}", color=discord.Color.gold(),
                      description=f"{side(f['a_id'], f['a_name'])}\n{side(f['b_id'], f['b_name'])}\n\n"
                                  f"Банк: **{money(total)}** · {state}")
    if f["status"] == "done" and f["winner_id"] is not None:
        won = [b for b in rows if b["status"] == "won"]
        if won:
            e.add_field(name="Выигрыш", value="\n".join(
                f"<@{b['bettor_id']}> +{money(b['payout'])}" for b in sorted(won, key=lambda b: -b["payout"])[:10]),
                inline=False)
    elif f["status"] == "done":
        e.add_field(name="Возврат", value="Ставки возвращены.", inline=False)
    e.set_footer(text="Банк делят угадавшие — пропорционально ставке")
    return e


class BetButton(discord.ui.DynamicItem[discord.ui.Button], template=r"bet:(?P<fid>[0-9]+):(?P<side>[ab])"):
    def __init__(self, fid: int, side: str, label: str = "Ставка") -> None:
        super().__init__(discord.ui.Button(label=label[:80], emoji="💰", style=discord.ButtonStyle.success,
                                           custom_id=f"bet:{fid}:{side}"))
        self.fid, self.side = fid, side

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(int(match["fid"]), match["side"])

    async def callback(self, interaction: discord.Interaction) -> None:
        f = db.q("SELECT * FROM fights WHERE id = ?", (self.fid,))
        if not f or f[0]["status"] != "open":
            await interaction.response.send_message("⏳ Ставки на этот бой уже закрыты.", ephemeral=True)
            return
        f = f[0]
        if interaction.user.id in (f["a_id"], f["b_id"]):
            await interaction.response.send_message("Бойцы на себя не ставят. 🙂", ephemeral=True)
            return
        on = f["a_id"] if self.side == "a" else f["b_id"]
        name = f["a_name"] if self.side == "a" else f["b_name"]
        await interaction.response.send_modal(BetModal(self.fid, on, name))


class BetModal(discord.ui.Modal):
    def __init__(self, fid: int, on: int, name: str) -> None:
        super().__init__(title=f"Ставка на {name}"[:45])
        self.fid, self.on, self.name = fid, on, name
        self.amount = discord.ui.TextInput(label="Сколько денариев", max_length=7, placeholder=f"от {MIN_BET}")
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.amount.value.strip().replace(" ", "")
        if not raw.isdigit():
            await interaction.response.send_message("Нужна сумма числом.", ephemeral=True)
            return
        ok, text = await place_bet(self.fid, interaction.user.id, self.on, int(raw))
        await interaction.response.send_message(text, ephemeral=True)
        if ok:
            await refresh_bets(interaction.client, self.fid)


async def place_bet(fid: int, uid: int, on: int, amount: int) -> tuple[bool, str]:
    async with LOCK:
        f = db.q("SELECT * FROM fights WHERE id = ?", (fid,))
        if not f or f[0]["status"] != "open":
            return False, "⏳ Ставки на этот бой уже закрыты."
        if uid in (f[0]["a_id"], f[0]["b_id"]):
            return False, "Бойцы на себя не ставят."
        if amount < MIN_BET:
            return False, f"Минимальная ставка — {money(MIN_BET)}."
        old = db.q("SELECT * FROM bets WHERE fight_id = ? AND bettor_id = ?", (fid, uid))
        if old and old[0]["on_id"] != on:
            return False, "Ставка на другого бойца уже сделана — менять сторону нельзя."
        with db.conn:
            if not _move(uid, -amount, "bet", f"ставка на бой №{fid}"):
                return False, f"Не хватает денариев: в кошельке {money(balance(uid))}."
            db.conn.execute("INSERT INTO bets (fight_id, bettor_id, on_id, amount) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(fight_id, bettor_id) DO UPDATE SET amount = amount + ?",
                            (fid, uid, on, amount, amount))
        total = db.q("SELECT amount FROM bets WHERE fight_id = ? AND bettor_id = ?", (fid, uid))[0]["amount"]
    return True, f"💰 Ставка принята: {money(total)} на <@{on}>. В кошельке {money(balance(uid))}."


async def refresh_bets(client: discord.Client, fid: int) -> None:
    f = db.q("SELECT * FROM fights WHERE id = ?", (fid,))
    if not f or not f[0]["message_id"]:
        return
    f = f[0]
    channel = client.get_channel(f["channel_id"])
    if channel is None:
        return
    view = None
    if f["status"] == "open":
        view = discord.ui.View(timeout=None)
        view.add_item(BetButton(fid, "a", f["a_name"]))
        view.add_item(BetButton(fid, "b", f["b_name"]))
    try:
        await channel.get_partial_message(f["message_id"]).edit(embed=bets_embed(fid), view=view)
    except discord.HTTPException:
        pass


async def open_bets(client: discord.Client, a, b) -> Optional[int]:
    """Карточка ставок в Арене. Возвращает номер боя для ставок (или None, если Арена недоступна)."""
    if db is None:
        return None
    from cogs import colosseum
    where = await colosseum.arena_out(client)
    if where is None:
        return None
    fid = db.x("INSERT INTO fights (a_id, b_id, a_name, b_name, channel_id, ts) VALUES (?, ?, ?, ?, ?, ?)",
               (a.id, b.id, a.display_name, b.display_name, where.id, int(time.time())))
    view = discord.ui.View(timeout=None)
    view.add_item(BetButton(fid, "a", a.display_name))
    view.add_item(BetButton(fid, "b", b.display_name))
    try:
        msg = await where.send(embed=bets_embed(fid), view=view)
    except discord.HTTPException:
        db.x("UPDATE fights SET status = 'done' WHERE id = ?", (fid,))
        return None
    db.x("UPDATE fights SET message_id = ? WHERE id = ?", (msg.id, fid))
    return fid


async def close_bets(client: discord.Client, fid: Optional[int]) -> None:
    if fid is None or db is None:
        return
    db.x("UPDATE fights SET status = 'closed' WHERE id = ? AND status = 'open'", (fid,))
    await refresh_bets(client, fid)


async def settle(client: discord.Client, fid: Optional[int], winner: Optional[int]) -> None:
    """Расчёт ставок: банк — угадавшим пропорционально ставке. Нечего делить — возврат."""
    if fid is None or db is None:
        return
    async with LOCK:
        f = db.q("SELECT * FROM fights WHERE id = ?", (fid,))
        if not f or f[0]["status"] == "done":
            return
        rows = _bets(fid)
        win = [b for b in rows if b["on_id"] == winner]
        lose = [b for b in rows if b["on_id"] != winner]
        with db.conn:
            if winner is None or not win or not lose:
                for b in rows:
                    _move(b["bettor_id"], b["amount"], "refund", f"возврат ставки, бой №{fid}")
                    db.conn.execute("UPDATE bets SET status = 'refund', payout = ? WHERE fight_id = ? AND bettor_id = ?",
                                    (b["amount"], fid, b["bettor_id"]))
                winner_saved = winner if win and lose else None
            else:
                pool = sum(b["amount"] for b in rows)
                stake = sum(b["amount"] for b in win)
                paid = 0
                for i, b in enumerate(sorted(win, key=lambda b: (-b["amount"], b["bettor_id"]))):
                    pay = pool * b["amount"] // stake
                    if i == len(win) - 1:
                        pay = pool - paid           # остаток от округления — последнему
                    paid += pay
                    _move(b["bettor_id"], pay, "bet_win", f"выигрыш, бой №{fid}")
                    db.conn.execute("UPDATE bets SET status = 'won', payout = ? WHERE fight_id = ? AND bettor_id = ?",
                                    (pay, fid, b["bettor_id"]))
                for b in lose:
                    db.conn.execute("UPDATE bets SET status = 'lost' WHERE fight_id = ? AND bettor_id = ?",
                                    (fid, b["bettor_id"]))
                winner_saved = winner
            db.conn.execute("UPDATE fights SET status = 'done', winner_id = ? WHERE id = ?", (winner_saved, fid))
    await refresh_bets(client, fid)
    if not rows:  # никто не ставил — карточка не нужна
        f = db.q("SELECT * FROM fights WHERE id = ?", (fid,))[0]
        channel = client.get_channel(f["channel_id"])
        if channel is not None and f["message_id"]:
            try:
                await channel.get_partial_message(f["message_id"]).delete()
            except discord.HTTPException:
                pass


async def refund_unfinished(client: discord.Client) -> int:
    """После перезапуска бои потеряны — все незакрытые ставки возвращаются."""
    n = 0
    for f in db.q("SELECT id FROM fights WHERE status != 'done' AND ts < ?", (STARTED,)):
        await settle(client, f["id"], None)
        n += 1
    return n


# ================= ТУРНИРЫ =================

def set_tprize(tid: int, fee: int, prize: int) -> None:
    db.x("INSERT OR REPLACE INTO tprize (tournament_id, fee, prize) VALUES (?, ?, ?)", (tid, fee, prize))


def tprize(tid: int) -> dict:
    rows = db.q("SELECT * FROM tprize WHERE tournament_id = ?", (tid,)) if db else []
    return rows[0] if rows else {"tournament_id": tid, "fee": 0, "prize": 0, "paid": 0}


def pool(tid: int) -> int:
    t = tprize(tid)
    fees = db.q("SELECT COALESCE(SUM(fee), 0) AS s FROM tentry WHERE tournament_id = ?", (tid,))[0]["s"] if db else 0
    return t["prize"] + fees


def tprize_line(tid: int) -> str:
    t = tprize(tid)
    if not t["fee"] and not t["prize"]:
        return ""
    parts = []
    if t["fee"]:
        parts.append(f"взнос {money(t['fee'])}")
    parts.append(f"призовой фонд **{money(pool(tid))}**")
    return "💰 " + " · ".join(parts) + " — всё победителю"


async def join_fee(tid: int, uid: int) -> tuple[bool, str]:
    """Взнос за участие (один раз). False — не хватает денег."""
    t = tprize(tid)
    if not t["fee"]:
        return True, ""
    async with LOCK:
        if db.q("SELECT 1 FROM tentry WHERE tournament_id = ? AND user_id = ?", (tid, uid)):
            return True, ""
        with db.conn:
            if not _move(uid, -t["fee"], "fee", f"взнос, турнир №{tid}"):
                return False, f"Взнос {money(t['fee'])}, а в кошельке {money(balance(uid))}."
            db.conn.execute("INSERT INTO tentry VALUES (?, ?, ?)", (tid, uid, t["fee"]))
    return True, f"Взнос {money(t['fee'])} внесён."


async def leave_fee(tid: int, uid: int) -> None:
    if db is None:
        return
    async with LOCK:
        rows = db.q("SELECT fee FROM tentry WHERE tournament_id = ? AND user_id = ?", (tid, uid))
        if not rows:
            return
        with db.conn:
            _move(uid, rows[0]["fee"], "refund", f"возврат взноса, турнир №{tid}")
            db.conn.execute("DELETE FROM tentry WHERE tournament_id = ? AND user_id = ?", (tid, uid))


async def cancel_fees(tid: int) -> None:
    for r in db.q("SELECT user_id FROM tentry WHERE tournament_id = ?", (tid,)) if db else []:
        await leave_fee(tid, r["user_id"])


async def pay_prize(tid: int, winner: int) -> int:
    if db is None:
        return 0
    async with LOCK:
        t = tprize(tid)
        if t["paid"]:
            return 0
        total = pool(tid)
        with db.conn:
            if total:
                _move(winner, total, "prize", f"приз, турнир №{tid}")
            db.conn.execute("INSERT OR REPLACE INTO tprize (tournament_id, fee, prize, paid) VALUES (?, ?, ?, 1)",
                            (tid, t["fee"], t["prize"]))
    return total


# ================= КОМАНДЫ =================

def can_manage(member) -> bool:
    from cogs.consulate import can_create
    return can_create(member)


KIND = {"salary": "💰", "grant": "🎁", "fine": "⚖️", "transfer": "🔁", "bet": "🎲", "bet_win": "🏆",
        "refund": "↩️", "fee": "🦁", "prize": "👑"}


def wallet_embed(user: discord.abc.User) -> discord.Embed:
    from cogs.operations import local_tz
    e = discord.Embed(title=f"👛 {getattr(user, 'display_name', user)}", color=discord.Color.gold(),
                      description=f"В кошельке: **{money(balance(user.id))}**")
    rank = rank_of(user)
    if rank:
        e.description += f"\nЖалование: {money(rates()[rank])} в неделю ({RANK_NAME[rank]})"
    last = int(db.meta("last_pay") or time.time())
    e.description += f"\nСледующая выплата: <t:{next_payday(last)}:R>"
    rows = db.q("SELECT * FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT 8", (user.id,))
    if rows:
        e.add_field(name="Последние движения", inline=False, value="\n".join(
            f"{KIND.get(r['kind'], '•')} {'+' if r['delta'] > 0 else ''}{r['delta']} · {r['note'] or r['kind']} · "
            f"{datetime.fromtimestamp(r['ts'], local_tz()):%d.%m}" for r in rows))
    return e


RANK_CHOICES = [app_commands.Choice(name=name, value=k) for k, name, _, _ in RANKS]


class Treasury(commands.GroupCog, group_name="казна", group_description="Казна Легиона (командование)"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        super().__init__()

    async def cog_load(self) -> None:
        self.payday.start()

    async def cog_unload(self) -> None:
        self.payday.cancel()

    @tasks.loop(minutes=10)
    async def payday(self) -> None:
        last = db.meta("last_pay")
        if last is None:              # первый запуск: первая выплата — в ближайшее воскресенье
            db.set_meta("last_pay", str(int(time.time())))
            return
        if time.time() >= next_payday(int(last)):
            count, total = await pay_salaries(self.bot)
            await announce_pay(self.bot, count, total)

    @payday.before_loop
    async def before_payday(self) -> None:
        await self.bot.wait_until_ready()
        n = await refund_unfinished(self.bot)
        if n:
            log.info("Возвращены ставки незаконченных боёв: %d", n)

    async def _deny(self, interaction: discord.Interaction) -> bool:
        if can_manage(interaction.user):
            return False
        await interaction.response.send_message("⛔ Казной распоряжаются Принцепс, Консулы и Сенат.", ephemeral=True)
        return True

    @app_commands.command(name="выдать", description="Выдать денарии из казны")
    @app_commands.describe(участник="Кому", сумма="Сколько", причина="За что")
    async def grant(self, interaction: discord.Interaction, участник: discord.Member,
                    сумма: app_commands.Range[int, 1, 100000], причина: Optional[str] = None) -> None:
        if await self._deny(interaction):
            return
        change(участник.id, сумма, "grant", причина or "из казны", interaction.user.id)
        await interaction.response.send_message(f"🎁 {участник.mention} +{money(сумма)}" + (f" — {причина}" if причина else "")
                                                + f". Теперь {money(balance(участник.id))}.", ephemeral=True)

    @app_commands.command(name="снять", description="Снять денарии (штраф)")
    @app_commands.describe(участник="С кого", сумма="Сколько", причина="За что")
    async def fine(self, interaction: discord.Interaction, участник: discord.Member,
                   сумма: app_commands.Range[int, 1, 100000], причина: Optional[str] = None) -> None:
        if await self._deny(interaction):
            return
        take = min(сумма, balance(участник.id))
        change(участник.id, -take, "fine", причина or "штраф", interaction.user.id)
        await interaction.response.send_message(f"⚖️ {участник.mention} −{money(take)}" + (f" — {причина}" if причина else "")
                                                + f". Осталось {money(balance(участник.id))}.", ephemeral=True)

    @app_commands.command(name="жалование", description="Ставки жалования по званиям и дата выплаты")
    async def show_rates(self, interaction: discord.Interaction) -> None:
        if await self._deny(interaction):
            return
        last = int(db.meta("last_pay") or time.time())
        lines = [f"{RANK_NAME[k]} — {money(v)}" for k, v in rates().items()]
        await interaction.response.send_message(
            embed=discord.Embed(title="💰 Жалование в неделю", color=discord.Color.gold(),
                                description="\n".join(lines) + f"\n\nСледующая выплата: <t:{next_payday(last)}:F>\n"
                                "Платится по высшему званию. Изменить: `/казна ставка_жалования`."), ephemeral=True)

    @app_commands.command(name="ставка_жалования", description="Сколько платить званию в неделю")
    @app_commands.describe(звание="Звание", сумма="Денариев в неделю (0 — не платить)")
    @app_commands.choices(звание=RANK_CHOICES)
    async def set_rate(self, interaction: discord.Interaction, звание: app_commands.Choice[str],
                       сумма: app_commands.Range[int, 0, 10000]) -> None:
        if await self._deny(interaction):
            return
        r = rates()
        r[звание.value] = сумма
        db.set_meta("rates", json.dumps(r))
        await interaction.response.send_message(f"✅ {звание.name}: {money(сумма)} в неделю.", ephemeral=True)

    @app_commands.command(name="выплатить", description="Выплатить жалование сейчас (внеочередно)")
    async def pay_now(self, interaction: discord.Interaction) -> None:
        if await self._deny(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        count, total = await pay_salaries(self.bot, interaction.user.id)
        await announce_pay(self.bot, count, total)
        await interaction.followup.send(f"💰 Выплачено {money(total)} — {count} легионерам. "
                                        "Следующая плановая выплата — через неделю.", ephemeral=True)

    @app_commands.command(name="журнал", description="Движения денег (всё или одного легионера)")
    @app_commands.describe(участник="Чей журнал")
    async def journal(self, interaction: discord.Interaction, участник: Optional[discord.Member] = None) -> None:
        if await self._deny(interaction):
            return
        from cogs.operations import local_tz
        if участник:
            rows = db.q("SELECT * FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT 20", (участник.id,))
        else:
            rows = db.q("SELECT * FROM ledger WHERE kind != 'salary' ORDER BY id DESC LIMIT 20")
        lines = [f"{KIND.get(r['kind'], '•')} <@{r['user_id']}> {'+' if r['delta'] > 0 else ''}{r['delta']} · "
                 f"{r['note'] or r['kind']}" + (f" · от <@{r['by_id']}>" if r["by_id"] and r["by_id"] != r["user_id"] else "")
                 + f" · {datetime.fromtimestamp(r['ts'], local_tz()):%d.%m %H:%M}" for r in rows]
        await interaction.response.send_message(embed=discord.Embed(
            title="📒 Журнал казны" + (f" — {участник.display_name}" if участник else ""), color=discord.Color.gold(),
            description="\n".join(lines)[:4000] or "Пусто."), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())


class Wallet(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="кошелёк", description="Сколько у тебя денариев")
    @app_commands.describe(участник="Чей кошелёк посмотреть")
    async def wallet(self, interaction: discord.Interaction, участник: Optional[discord.Member] = None) -> None:
        await interaction.response.send_message(embed=wallet_embed(участник or interaction.user), ephemeral=True)

    @app_commands.command(name="перевести", description="Перевести денарии легионеру")
    @app_commands.describe(участник="Кому", сумма="Сколько")
    async def give(self, interaction: discord.Interaction, участник: discord.Member,
                   сумма: app_commands.Range[int, 1, 100000]) -> None:
        if участник.bot or участник.id == interaction.user.id:
            await interaction.response.send_message("Выбери другого легионера.", ephemeral=True)
            return
        async with LOCK:
            ok = transfer(interaction.user.id, участник.id, сумма)
        if not ok:
            await interaction.response.send_message(
                f"Не хватает денариев: в кошельке {money(balance(interaction.user.id))}.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"🔁 {участник.mention} получает {money(сумма)}. У тебя осталось {money(balance(interaction.user.id))}.",
            ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    global db
    db = DB(DB_PATH)
    bot.add_dynamic_items(BetButton)
    await bot.add_cog(Treasury(bot))
    await bot.add_cog(Wallet(bot))
