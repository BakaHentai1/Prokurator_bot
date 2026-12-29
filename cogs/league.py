"""Долгий турнир (лига) Колизея: идёт несколько дней, каждая победа на арене поднимает в таблице.

Объявляют только Сенаторы и Принцепс: меню Колизея → «Объявить турнир» → «🏆 Долгий турнир».
• У турнира своя ветка в Колизее: сверху пинг ролей, под ним — описание и таблица игроков.
• Считаются все дуэли на арене за время турнира (кроме боёв со львом): победа, поражение, ничья.
• Таблица: больше побед — выше; при равенстве — меньше поражений, затем кто раньше набрал.
• В срок турнир закрывается сам: победитель получает роль «Чемпион Арены», итог — в ветке и строкой
  в таблице «Последние бои и игры». Через час ветка уходит в архив.
Одновременно идёт один долгий турнир. Данные — data/leagues.json (старые базы не тронуты).
"""
import json
import logging
import time
from typing import Optional

import discord

import config
from cogs.consulate import has_any
from cogs.pictures import pic
from cogs.util import get_thread

log = logging.getLogger("league")

FILE = config.DATA_DIR / "leagues.json"
DURATIONS = [(1, "1 день"), (3, "3 дня"), (7, "Неделя"), (14, "2 недели"), (30, "Месяц")]
MEDALS = ["🥇", "🥈", "🥉"]
GOLD = discord.Color.gold()


def can_announce(member) -> bool:
    """Турниры объявляют только Сенаторы и Принцепс."""
    return has_any(member, {config.SENATE_ROLE_ID, config.PRINCEPS_ROLE_ID} - {0, None})


def _load() -> list[dict]:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save(rows: list[dict]) -> None:
    try:
        FILE.parent.mkdir(exist_ok=True)
        FILE.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log.warning("Долгий турнир: %s", e)


def active() -> Optional[dict]:
    return next((lg for lg in _load() if lg["status"] == "active"), None)


def standings(lg: dict) -> list[tuple[int, dict]]:
    rows = [(int(uid), r) for uid, r in lg["players"].items()]
    return sorted(rows, key=lambda x: (-x[1]["w"], x[1]["l"], x[1].get("t", 0), x[0]))


def table_embed(lg: dict) -> discord.Embed:
    from cogs.colosseum import who
    lines = []
    for i, (uid, r) in enumerate(standings(lg)[:25]):
        mark = MEDALS[i] if i < 3 else f"**{i + 1}.**"
        draws = f" · 🤝 {r['d']}" if r["d"] else ""
        lines.append(f"{mark} {who(uid)} — **{r['w']}** поб. · {r['l']} пор.{draws}")
    done = lg["status"] != "active"
    e = discord.Embed(title=f"🏆 {lg['name']} — таблица", color=GOLD,
                      description="\n".join(lines) or "Боёв ещё не было — выходите на арену!")
    if done and lg.get("winner"):
        e.add_field(name="👑 Победитель", value=f"{who(lg['winner'])} — **Чемпион Арены**", inline=False)
    e.set_footer(text="Турнир окончен" if done else "Таблица обновляется после каждого боя")
    return e


def info_embed(lg: dict) -> discord.Embed:
    state = (f"⏳ Финал — <t:{lg['ends']}:R> (<t:{lg['ends']}:f>)" if lg["status"] == "active"
             else "🏁 Турнир окончен")
    return discord.Embed(
        title=f"🏆 ДОЛГИЙ ТУРНИР · {lg['name']}", color=GOLD,
        description=("Каждая победа в дуэли на арене — очко в таблицу ниже. Бои со львом не считаются.\n"
                     "⚔️ Вызывай соперников в «🏟️ Арене Колизея» (кнопка «Вызвать на дуэль»).\n"
                     "Больше побед — выше; при равенстве — меньше поражений.\n"
                     f"👑 Победитель получает роль **Чемпион Арены**.\n\n{state}"))


async def refresh(client: discord.Client, lg: dict) -> None:
    thread = await get_thread(client, lg.get("thread"), unarchive=lg["status"] == "active")
    if thread is None or not lg.get("msg"):
        return
    from cogs.colosseum import learn_names
    from cogs.janitor import edit_cached
    await learn_names(client, [uid for uid, _ in standings(lg)[:25]])
    try:
        await edit_cached(thread.get_partial_message(lg["msg"]), embeds=[info_embed(lg), table_embed(lg)])
    except discord.HTTPException as e:
        log.warning("Таблица турнира: %s", e)


async def create(client: discord.Client, name: str, days: int, author_id: int) -> tuple[Optional[discord.Thread], str]:
    from cogs import colosseum as C
    if active():
        lg = active()
        return None, f"Уже идёт долгий турнир «{lg['name']}»: <#{lg['thread']}>."
    channel = C.colosseum_channel(client)
    if channel is None:
        return None, "Канал Колизея не известен — командование: `/колизей`."
    now = int(time.time())
    rows = _load()
    lg = {"id": max([r["id"] for r in rows], default=0) + 1, "name": name, "starts": now,
          "ends": now + days * 86400, "status": "active", "author": author_id, "players": {}}
    try:
        thread = await channel.create_thread(name=f"🏆 {name}"[:90], auto_archive_duration=10080,
                                             type=discord.ChannelType.public_thread, reason="Долгий турнир")
    except discord.HTTPException as e:
        return None, f"⚠️ Не удалось открыть ветку турнира: {e}"
    lg["thread"] = thread.id
    # сначала пинг ролей (ветка у всех в списке), под ним — описание и таблица
    from cogs.util import ping_briefly
    glad = discord.utils.get(getattr(thread.guild, "roles", []), name=C.GLADIATOR_ROLE) if thread.guild else None
    ids = [i for i in dict.fromkeys([config.MEMBER_ROLE_ID, config.ALLY_ROLE_ID, glad.id if glad else 0]) if i]
    if ids:
        await ping_briefly(thread, "🏆 " + " ".join(f"<@&{i}>" for i in ids) + f" — турнир «{name}» начался!")
    msg = await thread.send(embeds=[info_embed(lg), table_embed(lg)], **pic("tournament", thread))
    lg["msg"] = msg.id
    try:
        await msg.pin(reason="Таблица турнира")
    except discord.HTTPException:
        pass
    rows.append(lg)
    _save(rows)
    return thread, ""


async def record(client: discord.Client, a_id: int, b_id: int, winner: Optional[int]) -> None:
    """Итог дуэли — в таблицу идущего долгого турнира."""
    rows = _load()
    lg = next((r for r in rows if r["status"] == "active"), None)
    if lg is None or time.time() > lg["ends"]:
        return
    for uid in (a_id, b_id):
        p = lg["players"].setdefault(str(uid), {"w": 0, "l": 0, "d": 0, "t": 0})
        if winner is None:
            p["d"] += 1
        elif winner == uid:
            p["w"] += 1
            p["t"] = int(time.time())   # кто раньше набрал побед — выше при равенстве
        else:
            p["l"] += 1
    _save(rows)
    await refresh(client, lg)


async def tick(client: discord.Client) -> None:
    """Раз в минуту (из часов Колизея): закрыть турнир в срок, через час — убрать ветку в архив."""
    rows = _load()
    changed = False
    now = time.time()
    for lg in rows:
        if lg["status"] == "active" and now >= lg["ends"]:
            await finish(client, lg)
            changed = True
        elif lg["status"] == "done" and not lg.get("archived") and now >= lg["ends"] + 3600:
            thread = await get_thread(client, lg.get("thread"))
            if thread is not None:
                try:
                    await thread.edit(archived=True, locked=True)
                except discord.HTTPException:
                    pass
            lg["archived"] = 1
            changed = True
    if changed:
        _save(rows)


async def finish(client: discord.Client, lg: dict) -> None:
    from cogs import colosseum as C
    table = standings(lg)
    lg["status"] = "done"
    lg["winner"] = table[0][0] if table and table[0][1]["w"] > 0 else None
    thread = await get_thread(client, lg.get("thread"), unarchive=True)
    note = ""
    if lg["winner"] and thread is not None:
        note = await C.crown(thread.guild, lg["winner"], f"Победа в долгом турнире «{lg['name']}»")
    await refresh(client, lg)
    if thread is not None:
        text = (f"🏁 **Турнир «{lg['name']}» окончен!** Венец — <@{lg['winner']}>, отныне он **Чемпион Арены**! 🌿{note}"
                if lg["winner"] else f"🏁 **Турнир «{lg['name']}» окончен** — побед не было, венец остаётся без хозяина.")
        try:
            await thread.send(text, allowed_mentions=discord.AllowedMentions(
                users=[discord.Object(lg["winner"])] if lg["winner"] else False))
        except discord.HTTPException:
            pass
    name = "—"
    if lg["winner"] and thread is not None:
        m = thread.guild.get_member(lg["winner"])
        name = getattr(m, "display_name", None) or f"#{lg['winner']}"
    C.add_log({"ts": int(time.time()), "kind": "league", "name": lg["name"],
               "winner": name if lg["winner"] else None,
               "wins": table[0][1]["w"] if lg["winner"] else 0, "players": len(table)})


# ================= ОБЪЯВЛЕНИЕ =================

class LeagueSetupView(discord.ui.View):
    """Долгий турнир: название и срок — из меню, ничего не нужно печатать."""

    def __init__(self) -> None:
        super().__init__(timeout=900)
        self.name = "Великие игры Легиона"
        self.days = 7
        self.done = False

    def summary(self) -> str:
        label = dict(DURATIONS).get(self.days, f"{self.days} дн.")
        return (f"🏆 **{self.name}**\nСрок: {label} (с этого момента)\n\n"
                "Каждая победа на арене за это время — очко в таблице. Выберите срок и нажмите «Объявить».")

    @discord.ui.select(placeholder="Срок турнира", row=0, options=[
        discord.SelectOption(label=label, value=str(d), default=d == 7) for d, label in DURATIONS])
    async def days_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.days = int(select.values[0])
        for o in select.options:
            o.default = o.value == select.values[0]
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Название", emoji="✏️", style=discord.ButtonStyle.secondary, row=1)
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from cogs.colosseum import TournamentNameModal
        await interaction.response.send_modal(TournamentNameModal(self))

    @discord.ui.button(label="Объявить", emoji="🏆", style=discord.ButtonStyle.success, row=1)
    async def publish(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.done:
            return
        if not can_announce(interaction.user):
            await interaction.response.send_message("⛔ Турниры объявляют Сенаторы и Принцепс.", ephemeral=True)
            return
        self.done = True
        await interaction.response.edit_message(content="⏳ Открываю ветку турнира…", view=None)
        thread, err = await create(interaction.client, self.name, self.days, interaction.user.id)
        await interaction.edit_original_response(content=err or f"🏆 Турнир объявлен: {thread.mention}")


class TournamentKindView(discord.ui.View):
    """Какой турнир: быстрый (сетка на выбывание) или долгий (по победам за несколько дней)."""

    def __init__(self) -> None:
        super().__init__(timeout=300)

    @discord.ui.button(label="Быстрый — сетка", emoji="⚡", style=discord.ButtonStyle.primary)
    async def bracket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from cogs.colosseum import TournamentSetupView
        view = TournamentSetupView()
        await interaction.response.edit_message(content=view.summary(), view=view)

    @discord.ui.button(label="Долгий — по победам", emoji="🏆", style=discord.ButtonStyle.success)
    async def league(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        view = LeagueSetupView()
        await interaction.response.edit_message(content=view.summary(), view=view)
