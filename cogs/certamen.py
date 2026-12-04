"""Своя игра — Certamen Sapientiae («Состязание мудрецов»). Заменяет «Вопрос дня».

Кнопка «🏛️ Своя игра» на панели Арены Колизея открывает отдельную ветку на одну игру:
правила → 10 вопросов о Древнем Риме (4 лёгких, 4 средних, 2 трудных, разные темы).
На вопрос — 10 секунд и 4 варианта кнопками (порядок перемешан). Засчитывается только первое
нажатие игрока, передумать нельзя. Первый верный — 3 очка, остальные верные — 1. Порядок — по времени
нажатия в Discord, при равенстве — по id нажатия. Поздние нажатия не принимаются.

Итог: таблица в ветке, победитель — в «Арене Колизея», «Рейтинг знатоков» под рейтингом бойцов
(копится: очки, при равенстве — победы). Ветка закрывается через минуту.
После перезапуска бота незаконченная игра продолжается с того вопроса, на котором прервалась.

Данные — в отдельном файле data/certamen.db (старые базы не тронуты). В поле alts хранятся
неверные варианты ответа через «;».
Командование: /своя_игра старт | стоп | история | статистика | баллы | вопросы |
вопрос_добавить | вопрос_изменить | вопрос_удалить.
"""
import asyncio
import hashlib
import json
import logging
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

import config
from cogs.util import connect_db, get_thread, SqlMixin
from cogs.certamen_questions import BANK, CATEGORIES

log = logging.getLogger("certamen")

DB_PATH: Path = config.DATA_DIR / "certamen.db"
PLAN = {1: 4, 2: 4, 3: 2}        # сколько вопросов каждой сложности
QUESTIONS_PER_GAME = sum(PLAN.values())
ANSWER_TIME = 10                 # секунд на ответ
GRACE = 1.0                      # запас на доставку нажатий от Discord
START_DELAY = 30                 # от правил до первого вопроса
PAUSE = 5                        # между вопросами
ARCHIVE_AFTER = 60               # ветка закрывается через минуту после итогов
COOLDOWN = 10 * 60               # легионер может начать новую игру через 10 минут после прошлой
MIN_FOR_WIN = 5                  # прерванная игра даёт победу, только если сыграно ≥ 5 вопросов
RESUME_WINDOW = 3 * 3600         # после перезапуска продолжаем игры не старше 3 часов
STARS = {1: "★☆☆", 2: "★★☆", 3: "★★★"}
BRONZE = discord.Color.from_rgb(166, 124, 46)
MEDALS = ["🥇", "🥈", "🥉"]
LETTERS = ["🇦", "🇧", "🇨", "🇩", "🇪"]
BANK_VERSION = "2"              # варианты ответа вместо текста

db: "DB" = None  # создаётся в setup()


# ================= БАЗА =================

def _src(text: str) -> str:
    return "b:" + hashlib.sha1(text.encode()).hexdigest()[:12]


class DB(SqlMixin):
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(exist_ok=True)
        self.conn = connect_db(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS questions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                src         TEXT UNIQUE,
                text        TEXT NOT NULL,
                answer      TEXT NOT NULL,
                alts        TEXT NOT NULL DEFAULT '',
                category    TEXT NOT NULL DEFAULT 'история',
                difficulty  INTEGER NOT NULL DEFAULT 2,
                uses        INTEGER NOT NULL DEFAULT 0,
                last_used   INTEGER,
                active      INTEGER NOT NULL DEFAULT 1,
                author_id   INTEGER,
                created_at  INTEGER
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                status      TEXT NOT NULL DEFAULT 'running',
                thread_id   INTEGER,
                channel_id  INTEGER,
                announce_ch INTEGER,
                announce_id INTEGER,
                started_by  INTEGER,
                started_at  INTEGER,
                ended_at    INTEGER,
                qids        TEXT NOT NULL DEFAULT '[]',
                q_done      INTEGER NOT NULL DEFAULT 0,
                winner_id   INTEGER,
                note        TEXT
            );
            CREATE TABLE IF NOT EXISTS answers (
                session_id  INTEGER NOT NULL,
                q_index     INTEGER NOT NULL,
                question_id INTEGER,
                user_id     INTEGER NOT NULL,
                message_id  INTEGER,
                text        TEXT,
                correct     INTEGER NOT NULL DEFAULT 0,
                points      INTEGER NOT NULL DEFAULT 0,
                ms          INTEGER,
                UNIQUE (session_id, q_index, user_id)
            );
            CREATE TABLE IF NOT EXISTS participants (
                session_id  INTEGER NOT NULL,
                user_id     INTEGER NOT NULL,
                points      INTEGER NOT NULL DEFAULT 0,
                correct     INTEGER NOT NULL DEFAULT 0,
                firsts      INTEGER NOT NULL DEFAULT 0,
                ms          INTEGER NOT NULL DEFAULT 0,
                place       INTEGER,
                win         INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (session_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS adjustments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                delta       INTEGER NOT NULL,
                reason      TEXT,
                by_id       INTEGER,
                ts          INTEGER
            );
            CREATE INDEX IF NOT EXISTS answers_session ON answers (session_id);
            """
        )
        self.seed()

    def seed(self) -> int:
        """Встроенный банк → база. Новые строки банка добавляются, удалённые командованием не возвращаются.
        При смене версии банка встроенные вопросы обновляются (ответ, неверные варианты)."""
        now = int(time.time())
        added = 0
        sync = self.meta("bank_version") != BANK_VERSION
        with self.conn:
            for cat, diff, text, answer, wrong in BANK:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO questions (src, text, answer, alts, category, difficulty, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)", (_src(text), text, answer, ";".join(wrong), cat, diff, now))
                added += cur.rowcount
                if sync:
                    self.conn.execute("UPDATE questions SET answer = ?, alts = ?, category = ?, difficulty = ? "
                                      "WHERE src = ?", (answer, ";".join(wrong), cat, diff, _src(text)))
            if sync:
                keep = {_src(t) for _, _, t, _, _ in BANK}
                for r in self.conn.execute("SELECT id, src FROM questions WHERE src LIKE 'b:%'").fetchall():
                    if r[1] not in keep:   # вопрос из старой версии банка
                        self.conn.execute("UPDATE questions SET active = 0 WHERE id = ?", (r[0],))
                # свои вопросы командования из прошлой версии: там были варианты верного ответа, не неверные
                self.conn.execute("UPDATE questions SET alts = '' WHERE src IS NULL")
                self.conn.execute("INSERT OR REPLACE INTO meta VALUES ('bank_version', ?)", (BANK_VERSION,))
        return added

    def session(self, sid: int) -> Optional[dict]:
        rows = self.q("SELECT * FROM sessions WHERE id = ?", (sid,))
        return rows[0] if rows else None

    def question(self, qid: int) -> Optional[dict]:
        rows = self.q("SELECT * FROM questions WHERE id = ?", (qid,))
        return rows[0] if rows else None


WRITE_LOCK = asyncio.Lock()   # одна запись очков за раз
START_LOCK = asyncio.Lock()   # одновременно не стартуют две игры


# ================= ВАРИАНТЫ И ОЧКИ =================

def wrong_list(q: dict) -> list[str]:
    seen = {q["answer"].casefold().strip()}
    out = []
    for w in (q.get("alts") or "").split(";"):
        w = w.strip()
        if w and w.casefold() not in seen:
            seen.add(w.casefold())
            out.append(w)
    return out[:4]


def options(q: dict) -> tuple[list[str], int]:
    """Верный ответ и 3–4 неверных, перемешаны. Не хватает неверных — добираются ответы других вопросов
    той же темы (для чисел — похожие числа)."""
    wrong = wrong_list(q)
    seen = {q["answer"].casefold()} | {w.casefold() for w in wrong}
    if len(wrong) < 3:
        answer = q["answer"].strip()
        if answer.isdigit():
            n = int(answer)
            pool = [str(x) for x in {n + d for d in (-30, -12, -5, 3, 7, 15, 40)} if x > 0]
        else:
            pool = [r["answer"] for r in db.q("SELECT answer FROM questions WHERE active = 1 AND category = ? "
                                              "AND id != ?", (q["category"], q.get("id") or 0))]
        random.shuffle(pool)
        for w in pool:
            if len(wrong) >= 3:
                break
            if w.casefold() not in seen and (answer.isdigit() == w.isdigit()):
                seen.add(w.casefold())
                wrong.append(w)
    opts = [q["answer"].strip(), *wrong]
    random.shuffle(opts)
    return opts, opts.index(q["answer"].strip())


def score(entries, correct: int) -> list[dict]:
    """entries: (время Discord, id нажатия, id игрока, номер варианта). Первый верный — 3, другие верные — 1.
    У каждого игрока — только первое нажатие."""
    out, seen, first = [], set(), False
    for ts, iid, uid, opt in sorted(entries, key=lambda e: (e[0], e[1])):
        if uid in seen:
            continue
        seen.add(uid)
        ok = opt == correct
        pts = 0
        if ok:
            pts = 1 if first else 3
            first = True
        out.append({"user_id": uid, "message_id": iid, "opt": opt, "correct": int(ok), "points": pts, "ts": ts})
    return out


# ================= ВЫБОР ВОПРОСОВ =================

def pick_questions() -> list[int]:
    """4 лёгких, 4 средних, 2 трудных; сначала реже звучавшие; темы — по возможности разные."""
    chosen, cats = [], {}
    pool = db.q("SELECT id, category, difficulty, uses FROM questions WHERE active = 1")
    random.shuffle(pool)
    pool.sort(key=lambda r: r["uses"])
    for diff, need in PLAN.items():
        cand = [r for r in pool if r["difficulty"] == diff and r["id"] not in chosen]
        got = []
        for limit in (1, 2, 99):            # сначала новые темы, потом не больше двух на тему
            for r in cand:
                if len(got) >= need:
                    break
                if r["id"] not in got and cats.get(r["category"], 0) < limit:
                    got.append(r["id"])
                    cats[r["category"]] = cats.get(r["category"], 0) + 1
        chosen += got
    if len(chosen) < QUESTIONS_PER_GAME:     # мало вопросов какой-то сложности — добираем любыми
        chosen += [r["id"] for r in pool if r["id"] not in chosen][:QUESTIONS_PER_GAME - len(chosen)]
    diff = {r["id"]: r["difficulty"] for r in pool}
    chosen.sort(key=lambda i: diff.get(i, 2))
    return chosen[:QUESTIONS_PER_GAME]


# ================= РЕЙТИНГ =================

def standings() -> list[dict]:
    rows = {r["user_id"]: dict(r) for r in db.q(
        "SELECT user_id, SUM(points) AS points, SUM(win) AS wins, COUNT(*) AS games, SUM(correct) AS correct, "
        "SUM(firsts) AS firsts FROM participants GROUP BY user_id")}
    for r in db.q("SELECT user_id, SUM(delta) AS d FROM adjustments GROUP BY user_id"):
        row = rows.setdefault(r["user_id"], {"user_id": r["user_id"], "points": 0, "wins": 0, "games": 0,
                                             "correct": 0, "firsts": 0})
        row["points"] += r["d"] or 0
    return sorted(rows.values(), key=lambda r: (-r["points"], -r["wins"], -r["correct"], r["user_id"]))


def rating_embed(viewer: Optional[discord.abc.User] = None) -> discord.Embed:
    table = standings()
    lines = []
    for i, r in enumerate(table[:10]):
        mark = MEDALS[i] if i < 3 else f"**{i + 1}.**"
        wins = f" · 🏆 {r['wins']}" if r["wins"] else ""
        lines.append(f"{mark} <@{r['user_id']}> — **{r['points']}** очк.{wins}")
    e = discord.Embed(title="🧠 РЕЙТИНГ ЗНАТОКОВ — топ 10", color=BRONZE,
                      description="\n".join(lines) or "Мудрецы ещё не состязались — начните «🏛️ Своя игра» в меню.")
    if viewer is not None:
        me = next(((i, r) for i, r in enumerate(table) if r["user_id"] == viewer.id), None)
        e.add_field(name="Ты", value=f"{me[0] + 1}-е место · {me[1]['points']} очк. · побед {me[1]['wins']} · "
                                     f"игр {me[1]['games']}" if me else "Ещё не играл.", inline=False)
    e.set_footer(text="Своя игра · очки копятся, при равенстве выше тот, у кого больше побед")
    return e


# ================= ИГРА =================

class Game:
    def __init__(self, sid: int, thread) -> None:
        self.sid = sid
        self.thread = thread
        self.task: Optional[asyncio.Task] = None
        self.accepting = False
        self.opened: Optional[datetime] = None
        self.deadline: Optional[datetime] = None
        self.inbox: dict[int, tuple] = {}
        self.q: Optional[dict] = None
        self.q_index = -1
        self.options: list[str] = []
        self.correct = -1
        self.stop_note: Optional[str] = None   # задано — игру остановили намеренно


GAME: Optional[Game] = None


class AnswerButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"cert:(?P<sid>[0-9]+):(?P<idx>[0-9]+):(?P<opt>[0-9])"):
    def __init__(self, sid: int, idx: int, opt: int, label: str = "?", style=discord.ButtonStyle.secondary,
                 disabled: bool = False) -> None:
        super().__init__(discord.ui.Button(label=label[:80], emoji=LETTERS[opt], style=style, disabled=disabled,
                                           custom_id=f"cert:{sid}:{idx}:{opt}", row=opt // 2))
        self.sid, self.idx, self.opt = sid, idx, opt

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(int(match["sid"]), int(match["idx"]), int(match["opt"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await click(interaction, self.sid, self.idx, self.opt)


def answer_view(g: "Game", closed: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    counts = {}
    if closed:
        for _, _, opt in g.inbox.values():
            counts[opt] = counts.get(opt, 0) + 1
    for i, text in enumerate(g.options):
        style = discord.ButtonStyle.secondary
        label = text
        if closed:
            label = f"{text} · {counts.get(i, 0)}"
            if i == g.correct:
                style = discord.ButtonStyle.success
        view.add_item(AnswerButton(g.sid, g.q_index, i, label, style, disabled=closed))
    return view


async def click(interaction: discord.Interaction, sid: int, idx: int, opt: int) -> None:
    """Нажатие варианта: только первое нажатие игрока и только пока идут 10 секунд."""
    g = GAME
    if g is None or g.sid != sid or g.q_index != idx or not g.accepting or interaction.created_at > g.deadline:
        await interaction.response.send_message("⌛ Время на этот вопрос вышло.", ephemeral=True)
        return
    uid = interaction.user.id
    if uid in g.inbox:
        await interaction.response.send_message(f"Ответ уже принят: **{g.options[g.inbox[uid][2]]}**",
                                                ephemeral=True)
        return
    g.inbox[uid] = (interaction.created_at, interaction.id, opt)
    await interaction.response.send_message(f"🗳️ Принято: **{g.options[opt]}**", ephemeral=True)


def roman(n: int) -> str:
    out = ""
    for v, r in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"),
                 (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= v:
            out += r
            n -= v
    return out


def rules_embed(sid: int, starter_id: int, start_ts: int) -> discord.Embed:
    e = discord.Embed(
        title=f"🏛️ CERTAMEN SAPIENTIAE · №{sid}",
        description=(
            "*Состязание мудрецов о Древнем Риме.*\n\n"
            f"📜 **{QUESTIONS_PER_GAME} вопросов**, на каждый — **{ANSWER_TIME} секунд**.\n"
            "🔘 Под вопросом — 4 варианта. Жмите кнопку: засчитывается только **первое** нажатие.\n"
            "🥇 Первый верный ответ — **3 очка**, остальные верные — **1**.\n"
            "🧠 Очки идут в «Рейтинг знатоков» в Арене Колизея.\n\n"
            f"⏳ Первый вопрос — <t:{start_ts}:R>."),
        color=BRONZE)
    e.set_footer(text="Alea iacta est")
    e.add_field(name="Начал", value=f"<@{starter_id}>", inline=True)
    return e


def question_embed(i: int, total: int, q: dict, end_ts: int) -> discord.Embed:
    e = discord.Embed(title=f"Quaestio {roman(i + 1)} / {roman(total)}",
                      description=f"**{q['text']}**\n\n⏳ Выбор — <t:{end_ts}:R>", color=BRONZE)
    e.set_footer(text=f"{CATEGORIES.get(q['category'], q['category'])} · {STARS.get(q['difficulty'], '')}")
    return e


def board(sid: int, limit: int = 5) -> str:
    rows = db.q("SELECT user_id, SUM(points) AS p FROM answers WHERE session_id = ? GROUP BY user_id "
                "HAVING p > 0 ORDER BY p DESC, MIN(ms) LIMIT ?", (sid, limit))
    return " · ".join(f"<@{r['user_id']}> {r['p']}" for r in rows)


def result_embed(q: dict, results: list[dict], sid: int) -> discord.Embed:
    right = [r for r in results if r["correct"]]
    lines = [f"✅ Верно: **{q['answer']}**"]
    if right:
        lines.append(f"🥇 <@{right[0]['user_id']}> — **+3**")
        if right[1:]:
            lines.append("➕ " + ", ".join(f"<@{r['user_id']}>" for r in right[1:]) + " — **+1**")
    else:
        lines.append(f"Никто не угадал. Ответили: {len(results)}." if results else "Ответов не было.")
    score_line = board(sid)
    if score_line:
        lines.append(f"\n📊 Счёт: {score_line}")
    return discord.Embed(description="\n".join(lines),
                         color=discord.Color.dark_green() if right else discord.Color.dark_grey())


async def save_question(sid: int, idx: int, qid: Optional[int], results: list[dict], opened) -> None:
    """Ответы на вопрос и номер вопроса пишутся одной транзакцией: повторно очки не начислятся."""
    async with WRITE_LOCK:
        with db.conn:
            for r in results:
                ms = None
                if opened is not None and isinstance(r["ts"], datetime):
                    ms = max(0, int((r["ts"] - opened).total_seconds() * 1000))
                db.conn.execute(
                    "INSERT OR IGNORE INTO answers (session_id, q_index, question_id, user_id, message_id, text, "
                    "correct, points, ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (sid, idx, qid, r["user_id"], r["message_id"], r.get("text", ""), r["correct"], r["points"], ms))
            db.conn.execute("UPDATE sessions SET q_done = MAX(q_done, ?) WHERE id = ?", (idx + 1, sid))


async def ask(g: Game, idx: int, total: int, q: dict) -> None:
    g.inbox = {}
    g.q, g.q_index = q, idx
    g.options, g.correct = options(q)
    end_ts = int(time.time() + ANSWER_TIME)
    msg = await g.thread.send(embed=question_embed(idx, total, q, end_ts), view=answer_view(g))
    g.opened = msg.created_at
    g.deadline = msg.created_at + timedelta(seconds=ANSWER_TIME)
    g.accepting = True
    try:
        await asyncio.sleep(ANSWER_TIME + GRACE)
    finally:
        g.accepting = False
    entries = [(ts, iid, uid, opt) for uid, (ts, iid, opt) in g.inbox.items()]
    results = score(entries, g.correct)
    for r in results:
        r["text"] = g.options[r["opt"]][:200]
    await save_question(g.sid, idx, q["id"], results, g.opened)
    try:  # кнопки гаснут, верный вариант — зелёный, рядом — сколько выбрало
        await msg.edit(view=answer_view(g, closed=True))
    except discord.HTTPException:
        pass
    await g.thread.send(embed=result_embed(q, results, g.sid), allowed_mentions=discord.AllowedMentions.none())


async def run_game(client: discord.Client, g: Game, start: int = 0) -> None:
    s = db.session(g.sid)
    qids = json.loads(s["qids"])
    try:
        await asyncio.sleep(START_DELAY if start == 0 else PAUSE)
        for i in range(start, len(qids)):
            q = db.question(qids[i])
            if q is None:                       # вопрос удалили из базы прямо во время игры
                await save_question(g.sid, i, None, [], None)
                continue
            await ask(g, i, len(qids), q)
            if i < len(qids) - 1:
                await asyncio.sleep(PAUSE)
        await finish(client, g.sid, "done")
    except asyncio.CancelledError:
        if g.stop_note is not None:             # остановили командой или удалили ветку
            await finish(client, g.sid, "aborted", g.stop_note)
        else:                                   # бот выключается — игра продолжится после перезапуска
            raise
    except discord.HTTPException as e:
        log.warning("Своя игра №%s: %s", g.sid, e)
        await finish(client, g.sid, "interrupted", "ветка недоступна")
    except Exception:
        log.exception("Своя игра №%s", g.sid)
        await finish(client, g.sid, "interrupted", "сбой бота")


def rank(rows: list[dict]) -> list[dict]:
    """Места: очки → больше первых ответов → быстрее суммарно → id (стабильно)."""
    return sorted(rows, key=lambda r: (-r["points"], -r["firsts"], r["ms"], r["user_id"]))


STATUS = {"done": "завершена", "aborted": "остановлена", "interrupted": "прервана", "running": "идёт"}


async def finish(client: discord.Client, sid: int, status: str, note: str = "") -> Optional[dict]:
    global GAME
    async with WRITE_LOCK:
        s = db.session(sid)
        if not s or s["status"] != "running":
            return None
        rows = rank(db.q(
            "SELECT user_id, SUM(points) AS points, SUM(correct) AS correct, SUM(points = 3) AS firsts, "
            "SUM(CASE WHEN correct = 1 THEN COALESCE(ms, 0) ELSE 0 END) AS ms "
            "FROM answers WHERE session_id = ? GROUP BY user_id", (sid,)))
        counted = status == "done" or (status == "interrupted" and s["q_done"] >= MIN_FOR_WIN)
        winner = rows[0] if rows and rows[0]["points"] > 0 and counted else None
        with db.conn:
            for place, r in enumerate(rows, 1):
                db.conn.execute(
                    "INSERT OR REPLACE INTO participants VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (sid, r["user_id"], r["points"], r["correct"], r["firsts"], r["ms"], place,
                     int(winner is not None and r is winner)))
            db.conn.execute("UPDATE sessions SET status = ?, ended_at = ?, winner_id = ?, note = ? WHERE id = ?",
                            (status, int(time.time()), winner["user_id"] if winner else None, note, sid))
        db.set_meta("last_end", str(int(time.time())))
    if GAME is not None and GAME.sid == sid:
        GAME.accepting = False
        GAME = None
    s = db.session(sid)
    await publish(client, s, rows, winner)
    return s


def results_embed(s: dict, rows: list[dict], winner: Optional[dict]) -> discord.Embed:
    lines = []
    for i, r in enumerate(rows[:20]):
        mark = MEDALS[i] if i < 3 else f"**{i + 1}.**"
        lines.append(f"{mark} <@{r['user_id']}> — **{r['points']}** очк. · верных {r['correct']} · первых {r['firsts']}")
    if len(rows) > 20:
        lines.append(f"… и ещё {len(rows) - 20}")
    e = discord.Embed(title=f"🏛️ Certamen Sapientiae №{s['id']} — итоги",
                      description="\n".join(lines) or "Никто не ответил.", color=BRONZE)
    if winner:
        e.add_field(name="👑 Победитель", value=f"<@{winner['user_id']}> — {winner['points']} очк.", inline=False)
    else:
        why = "игра прервана слишком рано" if s["status"] != "done" and rows else "верных ответов не было"
        e.add_field(name="👑 Победитель", value=f"не определён — {why}", inline=False)
    note = f" · {s['note']}" if s.get("note") else ""
    e.set_footer(text=f"Сыграно вопросов: {s['q_done']} · {STATUS.get(s['status'], s['status'])}{note}")
    return e


async def publish(client: discord.Client, s: dict, rows: list[dict], winner: Optional[dict]) -> None:
    from cogs import colosseum
    embed = results_embed(s, rows, winner)
    thread = await get_thread(client, s["thread_id"])
    if thread is not None:
        try:
            await thread.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            thread = None
    if s["announce_ch"] and s["announce_id"]:     # анонс «игра началась» больше не нужен
        ch = await get_thread(client, s["announce_ch"])
        if ch is not None:
            try:
                await ch.get_partial_message(s["announce_id"]).delete()
            except discord.HTTPException:
                pass
    try:
        where = await colosseum.arena_out(client)
        if where is not None and rows:
            short = discord.Embed(
                title=f"🏛️ Своя игра №{s['id']} — итоги", color=BRONZE,
                description=(f"👑 Победитель: <@{winner['user_id']}> — **{winner['points']}** очк."
                             if winner else "👑 Победитель не определён.")
                + f"\nУчастников: {len(rows)}" + (f" · {thread.mention}" if thread is not None else ""))
            if winner:
                member = None
                guild = getattr(where, "guild", None)
                if guild is not None and hasattr(guild, "get_member"):
                    member = guild.get_member(winner["user_id"])
                if member is not None and hasattr(member, "display_avatar"):
                    short.set_thumbnail(url=member.display_avatar.url)
            await where.send(embed=short, allowed_mentions=discord.AllowedMentions.none())
        await colosseum.update_top(client)
    except Exception as e:  # арена — не главное, итоги уже в ветке
        log.warning("Итоги своей игры в арену: %s", e)
    if thread is not None:
        asyncio.create_task(close_later(thread))


async def close_later(thread, delay: Optional[int] = None) -> None:
    await asyncio.sleep(ARCHIVE_AFTER if delay is None else delay)
    try:
        await thread.edit(archived=True, locked=True)
    except discord.Forbidden:
        try:
            await thread.edit(archived=True)
        except discord.HTTPException:
            pass
    except discord.HTTPException:
        pass


NEED = {"create_public_threads": "создавать публичные ветки", "send_messages_in_threads": "писать в ветках",
        "embed_links": "встраивать ссылки", "read_message_history": "читать историю сообщений"}


def missing_perms(channel) -> list[str]:
    me = getattr(getattr(channel, "guild", None), "me", None)
    if me is None or not hasattr(channel, "permissions_for"):
        return []
    perms = channel.permissions_for(me)
    return [text for flag, text in NEED.items() if not getattr(perms, flag, True)]


def running() -> list[dict]:
    return db.q("SELECT * FROM sessions WHERE status = 'running' ORDER BY id")


async def start_game(client: discord.Client, user: discord.abc.User, privileged: bool = False):
    """Возвращает (ветка, None) или (None, текст ошибки)."""
    global GAME
    from cogs import colosseum
    async with START_LOCK:
        live = running()
        if GAME is not None or live:
            tid = GAME.thread.id if GAME is not None else live[0]["thread_id"]
            return None, f"⏳ Игра уже идёт: <#{tid}>. Дождитесь итогов."
        last = int(db.meta("last_end") or 0)
        if not privileged and time.time() - last < COOLDOWN:
            return None, f"⏳ Следующая игра — <t:{last + COOLDOWN}:R>."
        channel = colosseum.colosseum_channel(client)
        if channel is None:
            return None, "Канал Колизея не известен — командование: `/колизей`."
        miss = missing_perms(channel)
        if miss:
            return None, "⚠️ У бота нет прав в Колизее: " + ", ".join(miss) + "."
        qids = pick_questions()
        if len(qids) < QUESTIONS_PER_GAME:
            return None, f"⚠️ В банке мало вопросов ({len(qids)}). Нужно хотя бы {QUESTIONS_PER_GAME}."
        now = int(time.time())
        sid = db.x("INSERT INTO sessions (status, channel_id, started_by, started_at, qids) VALUES "
                   "('running', ?, ?, ?, ?)", (channel.id, user.id, now, json.dumps(qids)))
        with db.conn:
            db.conn.executemany("UPDATE questions SET uses = uses + 1, last_used = ? WHERE id = ?",
                                [(now, i) for i in qids])
        try:
            thread = await channel.create_thread(name=f"🏛️ Certamen Sapientiae №{sid}",
                                                 type=discord.ChannelType.public_thread,
                                                 auto_archive_duration=60, reason="Своя игра")
            db.x("UPDATE sessions SET thread_id = ? WHERE id = ?", (thread.id, sid))
            await thread.send(embed=rules_embed(sid, user.id, now + START_DELAY),
                              allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            db.x("UPDATE sessions SET status = 'aborted', note = ?, ended_at = ? WHERE id = ?",
                 (f"ветка не создана: {e}"[:200], now, sid))
            return None, f"⚠️ Не удалось открыть ветку игры: {e}"
        GAME = Game(sid, thread)
        GAME.task = asyncio.create_task(run_game(client, GAME, 0))
    try:  # анонс в Арене — удаляется, когда появятся итоги
        where = await colosseum.arena_out(client)
        if where is not None and where.id != thread.id:
            msg = await where.send(embed=discord.Embed(
                title=f"🏛️ Своя игра №{sid} начинается", color=BRONZE,
                description=f"{thread.mention} · первый вопрос <t:{now + START_DELAY}:R>\nНачал: <@{user.id}>"),
                allowed_mentions=discord.AllowedMentions.none())
            db.x("UPDATE sessions SET announce_ch = ?, announce_id = ? WHERE id = ?", (where.id, msg.id, sid))
    except Exception as e:
        log.warning("Анонс своей игры: %s", e)
    return thread, None


async def stop_game(client: discord.Client, by: discord.abc.User) -> str:
    g = GAME
    live = running()
    if g is None and not live:
        return "Сейчас игры нет."
    note = f"остановил {getattr(by, 'display_name', by)}"
    if g is not None and g.task is not None and not g.task.done():
        g.stop_note = note
        g.task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(g.task), 15)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
            pass
    for s in running():
        await finish(client, s["id"], "aborted", note)
    return "⛔ Игра остановлена. Набранные очки сохранены, победа не засчитана."


async def recover(client: discord.Client) -> None:
    """После перезапуска: свежая игра продолжается, старая или без ветки — закрывается с итогами."""
    global GAME
    for s in running():
        if GAME is not None and GAME.sid == s["id"]:   # уже идёт
            continue
        thread = await get_thread(client, s["thread_id"], unarchive=True)
        fresh = time.time() - (s["started_at"] or 0) < RESUME_WINDOW
        if thread is not None and fresh and GAME is None:
            GAME = Game(s["id"], thread)
            try:
                await thread.send(f"⚙️ Прокуратор вернулся на пост. Продолжаем с вопроса "
                                  f"**{roman(s['q_done'] + 1)}** через {PAUSE} с.")
            except discord.HTTPException:
                pass
            GAME.task = asyncio.create_task(run_game(client, GAME, s["q_done"]))
        else:
            await finish(client, s["id"], "interrupted", "прервана перезапуском бота")


def import_old_quiz() -> int:
    """Вопросы, которые командование добавляло во «Вопрос дня», переезжают в банк вместе с вариантами."""
    if db.meta("old_quiz_imported") == "2":
        return 0
    n = 0
    try:
        from cogs import colosseum
        rows = colosseum.db.q("SELECT * FROM quiz_custom")
    except Exception:
        rows = []
    with db.conn:
        for r in rows:
            wrong = ";".join(w for w in (r["wrong"] or "").split("|") if w.strip())
            cur = db.conn.execute(
                "INSERT OR IGNORE INTO questions (src, text, answer, alts, category, difficulty, created_at) "
                "VALUES (?, ?, ?, ?, 'история', 2, ?)",
                (f"q:{r['id']}", r["question"], r["correct"], wrong, int(time.time())))
            n += cur.rowcount
            db.conn.execute("UPDATE questions SET alts = ? WHERE src = ?", (wrong, f"q:{r['id']}"))
    db.set_meta("old_quiz_imported", "2")
    return n


# ================= ВОПРОСЫ: ДОБАВИТЬ / ИЗМЕНИТЬ =================

def can_manage(member) -> bool:
    from cogs.consulate import can_create
    return can_create(member)


class QuestionModal(discord.ui.Modal):
    def __init__(self, q: Optional[dict] = None) -> None:
        super().__init__(title=f"Вопрос №{q['id']}" if q else "Новый вопрос своей игры")
        self.qid = q["id"] if q else None
        self.text = discord.ui.TextInput(label="Вопрос", style=discord.TextStyle.paragraph, max_length=300,
                                         default=q["text"] if q else None)
        self.answer = discord.ui.TextInput(label="Ответ", max_length=80, default=q["answer"] if q else None)
        self.alts = discord.ui.TextInput(label="Неверные варианты: 3 или 4, каждый с новой строки",
                                         style=discord.TextStyle.paragraph, max_length=300,
                                         placeholder="Помпей\nКрасс\nСулла",
                                         default="\n".join(wrong_list(q)) if q else None)
        cur_cat = q["category"] if q else None
        cur_diff = q["difficulty"] if q else 2
        self.cat = discord.ui.Select(placeholder="Тема…", options=[
            discord.SelectOption(label=label, value=k, default=k == cur_cat) for k, label in CATEGORIES.items()])
        self.diff = discord.ui.Select(placeholder="Сложность…", options=[
            discord.SelectOption(label=f"{STARS[d]} {name}", value=str(d), default=d == cur_diff)
            for d, name in ((1, "лёгкий"), (2, "средний"), (3, "трудный"))])
        for item in (self.text, self.answer, self.alts):
            self.add_item(item)
        self.add_item(discord.ui.Label(text="Тема", component=self.cat))
        self.add_item(discord.ui.Label(text="Сложность", component=self.diff))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text, answer = self.text.value.strip(), self.answer.value.strip()
        wrong = wrong_list({"answer": answer, "alts": ";".join(re.split(r"[;\n]", self.alts.value or ""))})
        alts = ";".join(wrong)
        cat = self.cat.values[0] if self.cat.values else "история"
        diff = int(self.diff.values[0]) if self.diff.values else 2
        if not text or not answer or len(wrong) < 3:
            await interaction.response.send_message(
                "Нужны вопрос, верный ответ и 3–4 разных неверных варианта (каждый с новой строки).", ephemeral=True)
            return
        async with WRITE_LOCK:
            if self.qid:
                db.x("UPDATE questions SET text = ?, answer = ?, alts = ?, category = ?, difficulty = ? WHERE id = ?",
                     (text, answer, alts, cat, diff, self.qid))
                qid = self.qid
            else:
                qid = db.x("INSERT INTO questions (src, text, answer, alts, category, difficulty, author_id, "
                           "created_at) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?)",
                           (text, answer, alts, cat, diff, interaction.user.id, int(time.time())))
        await interaction.response.send_message(
            f"✅ Вопрос №{qid} {'изменён' if self.qid else 'добавлен'}: {CATEGORIES.get(cat, cat)} · {STARS[diff]}\n"
            f"**{text}** → ✅ {answer} · ✖️ {', '.join(wrong)}", ephemeral=True)


def questions_embed(category: Optional[str], page: int) -> discord.Embed:
    stats = db.q("SELECT category, difficulty, COUNT(*) AS n FROM questions WHERE active = 1 "
                 "GROUP BY category, difficulty")
    per = {}
    for r in stats:
        per.setdefault(r["category"], [0, 0, 0])[r["difficulty"] - 1] += r["n"]
    total = sum(sum(v) for v in per.values())
    head = " · ".join(f"{CATEGORIES.get(c, c).split()[0]} {sum(v)}" for c, v in sorted(per.items()))
    where, args = "WHERE active = 1", []
    if category:
        where += " AND category = ?"
        args.append(category)
    rows = db.q(f"SELECT * FROM questions {where} ORDER BY id LIMIT 15 OFFSET ?", (*args, (page - 1) * 15))
    lines = [f"`{r['id']}` {STARS[r['difficulty']]} {r['text'][:70]} → **{r['answer'][:30]}**" for r in rows]
    e = discord.Embed(title=f"📚 Банк вопросов — {total}" + (f" · {CATEGORIES.get(category, category)}" if category else ""),
                      description=(head + "\n\n" if head else "") + ("\n".join(lines) or "Пусто."), color=BRONZE)
    e.set_footer(text=f"Страница {page} · /своя_игра вопрос_изменить id · вопрос_удалить id")
    return e


def history_embed() -> discord.Embed:
    from cogs.operations import local_tz
    rows = db.q("SELECT s.*, (SELECT COUNT(*) FROM participants p WHERE p.session_id = s.id) AS n "
                "FROM sessions s ORDER BY id DESC LIMIT 10")
    lines = []
    for s in rows:
        when = datetime.fromtimestamp(s["started_at"] or 0, local_tz()).strftime("%d.%m %H:%M")
        win = f"👑 <@{s['winner_id']}>" if s["winner_id"] else "без победителя"
        lines.append(f"**№{s['id']}** · {when} · {win} · уч. {s['n']} · вопросов {s['q_done']} · "
                     f"{STATUS.get(s['status'], s['status'])}")
    return discord.Embed(title="📜 История своих игр", description="\n".join(lines) or "Игр ещё не было.",
                         color=BRONZE)


def stats_embed(user: discord.abc.User) -> discord.Embed:
    table = standings()
    pos = next((i for i, r in enumerate(table) if r["user_id"] == user.id), None)
    e = discord.Embed(title=f"🧠 {getattr(user, 'display_name', user)} — знаток", color=BRONZE)
    if pos is None:
        e.description = "Ещё не играл."
        return e
    r = table[pos]
    adj = db.q("SELECT COALESCE(SUM(delta), 0) AS d FROM adjustments WHERE user_id = ?", (user.id,))[0]["d"]
    e.description = (f"Место в рейтинге: **{pos + 1}**\nОчки: **{r['points']}**" + (f" (правка {adj:+d})" if adj else "")
                     + f"\nПобед: {r['wins']} · игр: {r['games']}\nВерных ответов: {r['correct']} · первых: {r['firsts']}")
    return e


# ================= КОМАНДЫ =================

CAT_CHOICES = [app_commands.Choice(name=label, value=k) for k, label in CATEGORIES.items()]


class Certamen(commands.GroupCog, group_name="своя_игра",
               group_description="Своя игра — Certamen Sapientiae (командование)"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        super().__init__()

    async def _deny(self, interaction: discord.Interaction) -> bool:
        if can_manage(interaction.user):
            return False
        await interaction.response.send_message("⛔ Только для Принцепса, Консулов и Сената.", ephemeral=True)
        return True

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if getattr(self, "_started", False):
            return
        self._started = True
        try:
            n = import_old_quiz()
            if n:
                log.info("Своя игра: перенесено вопросов из «Вопроса дня»: %d", n)
            await recover(self.bot)
        except Exception:
            log.exception("Своя игра: восстановление")

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        g = GAME
        if g is not None and payload.thread_id == g.thread.id and g.task is not None:
            g.stop_note = "ветка удалена"
            g.task.cancel()

    @app_commands.command(name="старт", description="Начать игру сейчас (без ожидания)")
    async def start_cmd(self, interaction: discord.Interaction) -> None:
        if await self._deny(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        thread, err = await start_game(self.bot, interaction.user, privileged=True)
        await interaction.followup.send(err or f"🏛️ Игра началась: {thread.mention}", ephemeral=True)

    @app_commands.command(name="стоп", description="Остановить текущую игру")
    async def stop_cmd(self, interaction: discord.Interaction) -> None:
        if await self._deny(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(await stop_game(self.bot, interaction.user), ephemeral=True)

    @app_commands.command(name="история", description="Последние 10 игр")
    async def history_cmd(self, interaction: discord.Interaction) -> None:
        if await self._deny(interaction):
            return
        await interaction.response.send_message(embed=history_embed(), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="статистика", description="Статистика знатока")
    @app_commands.describe(участник="Кого смотреть (по умолчанию — вас)")
    async def stats_cmd(self, interaction: discord.Interaction, участник: Optional[discord.Member] = None) -> None:
        if участник is not None and участник.id != interaction.user.id and await self._deny(interaction):
            return
        await interaction.response.send_message(embed=stats_embed(участник or interaction.user), ephemeral=True)

    @app_commands.command(name="баллы", description="Начислить или снять очки знатока")
    @app_commands.describe(участник="Кому", число="Сколько: 5 или -5", причина="За что")
    async def points_cmd(self, interaction: discord.Interaction, участник: discord.Member,
                         число: app_commands.Range[int, -100, 100], причина: Optional[str] = None) -> None:
        if await self._deny(interaction):
            return
        if число == 0:
            await interaction.response.send_message("Ноль ничего не меняет.", ephemeral=True)
            return
        async with WRITE_LOCK:
            db.x("INSERT INTO adjustments (user_id, delta, reason, by_id, ts) VALUES (?, ?, ?, ?, ?)",
                 (участник.id, число, (причина or "")[:200], interaction.user.id, int(time.time())))
        await interaction.response.send_message(
            f"✅ {участник.mention}: {число:+d} очк." + (f" — {причина}" if причина else ""), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
        from cogs import colosseum
        await colosseum.update_top(self.bot)

    @app_commands.command(name="вопросы", description="Банк вопросов")
    @app_commands.describe(тема="Только эта тема", страница="Номер страницы")
    @app_commands.choices(тема=CAT_CHOICES)
    async def list_cmd(self, interaction: discord.Interaction, тема: Optional[app_commands.Choice[str]] = None,
                       страница: app_commands.Range[int, 1, 100] = 1) -> None:
        if await self._deny(interaction):
            return
        await interaction.response.send_message(embed=questions_embed(тема.value if тема else None, страница),
                                                ephemeral=True)

    @app_commands.command(name="вопрос_добавить", description="Добавить вопрос в банк")
    async def add_cmd(self, interaction: discord.Interaction) -> None:
        if await self._deny(interaction):
            return
        await interaction.response.send_modal(QuestionModal())

    @app_commands.command(name="вопрос_изменить", description="Изменить вопрос по номеру")
    @app_commands.describe(номер="Номер из /своя_игра вопросы")
    async def edit_cmd(self, interaction: discord.Interaction, номер: int) -> None:
        if await self._deny(interaction):
            return
        q = db.question(номер)
        if q is None or not q["active"]:
            await interaction.response.send_message("Такого вопроса нет.", ephemeral=True)
            return
        await interaction.response.send_modal(QuestionModal(q))

    @app_commands.command(name="вопрос_удалить", description="Убрать вопрос из банка")
    @app_commands.describe(номер="Номер из /своя_игра вопросы")
    async def del_cmd(self, interaction: discord.Interaction, номер: int) -> None:
        if await self._deny(interaction):
            return
        q = db.question(номер)
        if q is None or not q["active"]:
            await interaction.response.send_message("Такого вопроса нет.", ephemeral=True)
            return
        db.x("UPDATE questions SET active = 0 WHERE id = ?", (номер,))  # история игр остаётся целой
        await interaction.response.send_message(f"🗑️ Вопрос №{номер} убран: {q['text'][:100]}", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    global db
    db = DB(DB_PATH)
    bot.add_dynamic_items(AnswerButton)
    await bot.add_cog(Certamen(bot))
