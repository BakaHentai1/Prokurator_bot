"""/права_ролей — раздать права ролям Легиона по уставу (с резервной копией и откатом).

Принцепс, Сенатор — полный доступ (администратор).
Консул — широкий доступ без админки: роли, кик, бан, тайм-аут, каналы, ветки, объявления.
Легат — порядок: тайм-аут, кик, сообщения, ветки, ники, голос, журнал.
Патриций — приоритет, видит все каналы, кроме Сената и Инвентариума; управлять не может.
Центурион — приоритет, без модерации. Фабрум и Легионер — обычные права.
Префект — роль удаляется.
Раздел «Система» — видят только Принцепс и Сенаторы.
"""
import json
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

import config

log = logging.getLogger(__name__)
BACKUP = config.DATA_DIR / "roles_backup.json"

P = discord.Permissions
BASE = P(view_channel=True, send_messages=True, read_message_history=True, embed_links=True, attach_files=True,
         add_reactions=True, use_external_emojis=True, use_external_stickers=True, connect=True, speak=True,
         stream=True, use_voice_activation=True, use_application_commands=True, create_public_threads=True,
         send_messages_in_threads=True, change_nickname=True, use_embedded_activities=True,
         send_voice_messages=True, create_instant_invite=True)


def _plus(base: discord.Permissions, **kw) -> discord.Permissions:
    p = P(base.value)
    p.update(**kw)
    return p


PRIORITY = _plus(BASE, priority_speaker=True, create_private_threads=True, create_events=True)
LEGATE = _plus(PRIORITY, moderate_members=True, kick_members=True, manage_messages=True, manage_threads=True,
               manage_nicknames=True, mute_members=True, deafen_members=True, move_members=True,
               view_audit_log=True, manage_events=True, mention_everyone=True)
CONSUL = _plus(LEGATE, ban_members=True, manage_roles=True, manage_channels=True,
               manage_expressions=True, create_expressions=True)
ADMIN = P(administrator=True)

# (ключ, подпись, как найти роль, права)
PLAN = [
    ("princeps", "👑 Принцепс", lambda g: g.get_role(config.PRINCEPS_ROLE_ID or 0), ADMIN, "полный доступ"),
    ("senate", "🏛️ Сенатор", lambda g: g.get_role(config.SENATE_ROLE_ID or 0), ADMIN, "полный доступ"),
    ("consul", "⚜️ Консул", lambda g: g.get_role(config.CONSUL_ROLE_ID or 0), CONSUL,
     "роли, кик, бан, тайм-аут, каналы, объявления — без админки"),
    ("legate", "🦅 Легат", lambda g: g.get_role(config.LEGATE_ROLE_ID or 0), LEGATE,
     "тайм-аут, кик, чистка сообщений, ветки, ники, голос, заявки"),
    ("patrician", "🟣 Патриций", lambda g: _by_name(g, "патриц"), PRIORITY,
     "приоритет; видит все каналы, кроме Сената и Инвентариума"),
    ("centurion", "🛡️ Центурион", lambda g: g.get_role(config.CENTURION_ROLE_ID or 0), PRIORITY,
     "приоритет, без модерации"),
    ("fabrum", "🔧 Фабрум", lambda g: g.get_role(config.FABRUM_ROLE_ID or 0), BASE,
     "обычные права + склады и пароли (через бота)"),
    ("member", "⚔️ Легионер", lambda g: g.get_role(config.MEMBER_ROLE_ID or 0), BASE,
     "обычные права, без офицерских каналов"),
]


def _by_name(guild: discord.Guild, part: str) -> Optional[discord.Role]:
    for r in guild.roles:
        if part in r.name.casefold():
            return r
    return None


def system_category(guild: discord.Guild) -> Optional[discord.CategoryChannel]:
    for cat in guild.categories:
        if "систем" in cat.name.casefold():
            return cat
    return None


def _excluded(guild: discord.Guild) -> set[int]:
    skip = {c for c in (config.SENATE_CHANNEL_ID, config.AUDIT_CHANNEL_ID) if c}
    cat = system_category(guild)
    if cat is not None:
        skip.add(cat.id)
    return skip


def _ow_dump(ch) -> dict:
    return {f"{'r' if isinstance(t, discord.Role) else 'm'}{t.id}": [v.value for v in ow.pair()]
            for t, ow in ch.overwrites.items()}


async def _ow_load(guild: discord.Guild, ch, data: dict) -> None:
    overwrites = {}
    for key, (allow, deny) in data.items():
        target = guild.get_role(int(key[1:])) if key[0] == "r" else guild.get_member(int(key[1:]))
        if target is not None:
            overwrites[target] = discord.PermissionOverwrite.from_pair(P(allow), P(deny))
    await ch.edit(overwrites=overwrites, reason="Откат: раздел Система")


async def lock_system(guild: discord.Guild, backup: dict) -> str:
    """Раздел «Система» — только Принцепс, Сенаторы и бот."""
    cat = system_category(guild)
    if cat is None:
        return "⚪ Раздел «Система» не найден"
    allowed = [r for r in (guild.get_role(config.PRINCEPS_ROLE_ID or 0), guild.get_role(config.SENATE_ROLE_ID or 0))
               if r is not None]
    see = discord.PermissionOverwrite(view_channel=True, read_message_history=True, connect=True)
    overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False), guild.me: see}
    overwrites.update({r: see for r in allowed})
    backup["system"] = {str(c.id): _ow_dump(c) for c in [cat, *cat.channels]}
    try:
        await cat.edit(overwrites=overwrites, reason="Система — только Принцепс и Сенаторы")
        for ch in cat.channels:
            await ch.edit(sync_permissions=True, reason="Система — только Принцепс и Сенаторы")
    except discord.HTTPException as e:
        return f"⛔ Система: {e}"
    return f"🔒 «{cat.name}» — видят только Принцепс и Сенаторы"


def plan_embed(guild: discord.Guild) -> discord.Embed:
    lines = []
    for _, label, find, _, note in PLAN:
        role = find(guild)
        lines.append(f"{label} {role.mention if role else '— *роль не найдена*'}\n└ {note}")
    cat = system_category(guild)
    lines.append(f"🔒 Раздел «{cat.name if cat else 'Система'}»" + ("" if cat else " — *не найден*")
                 + "\n└ видят только Принцепс и Сенаторы (остальные права на раздел снимаются)")
    pref = _by_name(guild, "префект")
    lines.append(f"🗑️ Префект {pref.mention if pref else '— *роли уже нет*'}\n└ роль удаляется (без отката)")
    e = discord.Embed(title="⚖️ Устав прав Легиона", description="\n\n".join(lines), color=discord.Color.gold())
    e.set_footer(text="Перед применением бот сохранит текущие права — их можно вернуть кнопкой «Откатить».")
    return e


def _can_press(member: discord.abc.User) -> bool:
    if not isinstance(member, discord.Member):
        return False
    return member.guild_permissions.administrator or member.id == member.guild.owner_id or any(
        r.id == config.PRINCEPS_ROLE_ID for r in member.roles)


async def apply_plan(guild: discord.Guild) -> list[str]:
    report, backup = [], {"roles": {}, "overwrites": {}}
    me = guild.me
    for key, label, find, perms, _ in PLAN:
        role = find(guild)
        if role is None:
            report.append(f"⚪ {label}: роль не найдена")
            continue
        if role >= me.top_role:
            report.append(f"⛔ {label}: роль выше роли бота — поднимите бота в списке ролей")
            continue
        backup["roles"][str(role.id)] = role.permissions.value
        try:
            await role.edit(permissions=perms, reason="Устав прав Легиона")
            report.append(f"✅ {label}")
        except discord.Forbidden:
            report.append(f"⛔ {label}: боту не хватает прав" + (" (нужен «Администратор»)" if perms.administrator else ""))
        except discord.HTTPException as e:
            report.append(f"⛔ {label}: {e}")
    patrician = _by_name(guild, "патриц")
    if patrician is not None and patrician < me.top_role:
        skip, done, failed = _excluded(guild), 0, 0
        for ch in guild.channels:
            if ch.id in skip or getattr(ch, "category_id", None) in skip:
                continue
            ow = ch.overwrites_for(patrician)
            backup["overwrites"][str(ch.id)] = [v.value for v in ow.pair()]
            ow.update(view_channel=True, read_message_history=True, connect=True)
            try:
                await ch.set_permissions(patrician, overwrite=ow, reason="Патриции видят все каналы")
                done += 1
            except discord.HTTPException:
                failed += 1
        report.append(f"👁️ Патриции: открыто каналов — {done}" + (f", не удалось — {failed}" if failed else ""))
    report.append(await lock_system(guild, backup))
    BACKUP.parent.mkdir(exist_ok=True)
    BACKUP.write_text(json.dumps(backup), encoding="utf-8")
    pref = _by_name(guild, "префект")
    if pref is not None:
        try:
            await pref.delete(reason="Роль Префекта упразднена")
            report.append("🗑️ Префект удалён")
        except discord.HTTPException as e:
            report.append(f"⛔ Префект не удалён: {e}")
    return report


async def rollback(guild: discord.Guild) -> list[str]:
    try:
        backup = json.loads(BACKUP.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["Резервной копии нет."]
    report = []
    for rid, value in backup.get("roles", {}).items():
        role = guild.get_role(int(rid))
        if role is None:
            continue
        try:
            await role.edit(permissions=P(value), reason="Откат устава прав")
            report.append(f"↩️ {role.name}")
        except discord.HTTPException as e:
            report.append(f"⛔ {role.name}: {e}")
    patrician = _by_name(guild, "патриц")
    if patrician is not None:
        n = 0
        for cid, (allow, deny) in backup.get("overwrites", {}).items():
            ch = guild.get_channel(int(cid))
            if ch is None:
                continue
            ow = discord.PermissionOverwrite.from_pair(P(allow), P(deny))
            try:
                await ch.set_permissions(patrician, overwrite=None if ow.is_empty() else ow, reason="Откат")
                n += 1
            except discord.HTTPException:
                pass
        report.append(f"↩️ Патриции: каналов возвращено — {n}")
    for cid, data in backup.get("system", {}).items():
        ch = guild.get_channel(int(cid))
        if ch is not None:
            try:
                await _ow_load(guild, ch, data)
            except discord.HTTPException:
                pass
    if backup.get("system"):
        report.append("↩️ Раздел «Система» — прежний доступ")
    return report


class _Guarded(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=900)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not _can_press(interaction.user):
            await interaction.response.send_message("Только Принцепс.", ephemeral=True)
            return False
        return True


class PlanView(_Guarded):
    @discord.ui.button(label="Применить", emoji="✅", style=discord.ButtonStyle.success)
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="⏳ Раздаю права… (до минуты)", embed=None, view=None)
        report = await apply_plan(interaction.guild)
        await interaction.edit_original_response(content="**Готово:**\n" + "\n".join(report)[:1900],
                                                 view=RollbackView())

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Отменено.", embed=None, view=None)


class RollbackView(_Guarded):
    @discord.ui.button(label="Откатить", emoji="↩️", style=discord.ButtonStyle.danger)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="⏳ Возвращаю прежние права…", view=None)
        report = await rollback(interaction.guild)
        await interaction.edit_original_response(content="**Откат:**\n" + "\n".join(report)[:1900])


async def plebs_voice(guild: discord.Guild) -> str:
    """Плебеи (до регистрации): из голосовых — только «Трибуна»."""
    pleb = guild.get_role(config.NEWCOMER_ROLE_ID or 0)
    if pleb is None:
        return "⚪ Роль Плебея не найдена"
    opened, closed, failed = 0, 0, 0
    for ch in guild.channels:
        if not isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
            continue
        ow = ch.overwrites_for(pleb)
        if "трибун" in ch.name.casefold():
            ow.update(view_channel=True, connect=True, speak=True, use_voice_activation=True)
            opened += 1
        else:
            ow.update(view_channel=False, connect=False)
            closed += 1
        try:
            await ch.set_permissions(pleb, overwrite=ow, reason="Плебеям — только Трибуна")
        except discord.HTTPException:
            failed += 1
    return f"🎙️ Плебеи: Трибуна открыта ({opened}), остальные голосовые закрыты ({closed})" + (
        f", не удалось — {failed}" if failed else "")


async def lock_tabularium(guild: discord.Guild) -> str:
    """Табуларий: видят все (и Плебеи, Вардены, Союзники); пишут только Принцепс, Сенаторы и бот."""
    ch = next((c for c in guild.text_channels if "табулар" in c.name.casefold()), None)
    if ch is None:
        return "⚪ Табуларий не найден"
    no = dict(send_messages=False, send_messages_in_threads=False, create_public_threads=False,
              create_private_threads=False, add_reactions=None)
    yes = dict(send_messages=True, send_messages_in_threads=True)
    allowed = {r for r in (guild.get_role(config.PRINCEPS_ROLE_ID or 0), guild.get_role(config.SENATE_ROLE_ID or 0))
               if r is not None}
    overwrites = dict(ch.overwrites)
    guests = [guild.get_role(r or 0) for r in (config.NEWCOMER_ROLE_ID, config.WARDEN_ROLE_ID, config.ALLY_ROLE_ID)]
    targets = [guild.default_role, *[g for g in guests if g is not None],
               *[t for t in overwrites if isinstance(t, discord.Role)]]
    for target in dict.fromkeys(targets):
        if target in allowed:
            continue
        ow = overwrites.get(target, discord.PermissionOverwrite())
        ow.update(view_channel=True, read_message_history=True, **no)  # видеть — все, писать — нет
        overwrites[target] = ow
    for target in [*allowed, guild.me]:
        ow = overwrites.get(target, discord.PermissionOverwrite())
        ow.update(view_channel=True, **yes)
        overwrites[target] = ow
    try:
        await ch.edit(overwrites=overwrites, reason="Табуларий: пишут только Принцепс и Сенат")
    except discord.HTTPException as e:
        return f"⛔ Табуларий: {e}"
    return f"📜 «{ch.name}»: видят все, писать могут только Принцепс и Сенаторы"


fixes: list = []  # (канал, роль) — кому открыть канал по кнопке «Исправить»


def audit_report(guild: discord.Guild, client=None) -> list[str]:
    """Сверка настроек Discord с тем, как работают кнопки и пинги бота."""
    out: list[str] = []
    fixes.clear()
    R = lambda rid: guild.get_role(rid or 0)  # noqa: E731
    ranks = [("Фабрум", R(config.FABRUM_ROLE_ID)), ("Центурион", R(config.CENTURION_ROLE_ID)),
             ("Легат", R(config.LEGATE_ROLE_ID)), ("Консул", R(config.CONSUL_ROLE_ID)),
             ("Сенатор", R(config.SENATE_ROLE_ID)), ("Принцепс", R(config.PRINCEPS_ROLE_ID))]
    ranks = [(n, r) for n, r in ranks if r is not None]
    pleb, member = R(config.NEWCOMER_ROLE_ID), R(config.MEMBER_ROLE_ID)

    def sees(ch, role) -> bool:
        return ch.permissions_for(role).view_channel

    def expect(ch, label: str, must: list, must_not: list = ()):
        if ch is None:
            out.append(f"⚪ {label}: канал не найден")
            return
        bad = [n for n, r in must if not sees(ch, r)]
        fixes.extend((ch, r) for n, r in must if not sees(ch, r) and r != guild.default_role)
        extra = [n for n, r in must_not if sees(ch, r)]
        if bad:
            out.append(f"⚠️ {label}: не видят — {', '.join(bad)}")
        if extra:
            out.append(f"⚠️ {label}: видят лишние — {', '.join(extra)}")
        if not bad and not extra:
            out.append(f"✅ {label}")

    # Секретариум и Префектура: Фабрум и выше (их пингуют в ветки складов/панели)
    expect(guild.get_channel(config.SECRETARIUM_CHANNEL_ID or 0), "Секретариум — Фабрум и выше", ranks,
           [("Плебей", pleb)] if pleb else [])
    try:
        from cogs.prefecture import prefecture_channel_id
        expect(guild.get_channel(prefecture_channel_id() or 0), "Префектура — Фабрум и выше", ranks,
               [("Плебей", pleb)] if pleb else [])
    except Exception:
        pass
    # Сенат: там Принципия — заявки принимают Легаты и выше
    reviewers = [(n, r) for n, r in ranks if n in ("Легат", "Консул", "Сенатор", "Принцепс")]
    expect(guild.get_channel(config.SENATE_CHANNEL_ID or 0), "Сенат (Принципия) — Легат и выше", reviewers)
    # Форум: все, включая Плебеев (Регистратум)
    try:
        from cogs.forum import forum_channel
        forum = forum_channel(client) if client else None
        expect(forum, "Форум — видят все, включая Плебеев",
               [("@everyone", guild.default_role)] + ([("Плебей", pleb)] if pleb else []))
    except Exception:
        pass
    # Табуларий: видят все, пишут только Принцепс и Сенат
    tab = next((c for c in guild.text_channels if "табулар" in c.name.casefold()), None)
    if tab is not None:
        writers = [n for n, r in ranks if tab.permissions_for(r).send_messages and n not in ("Принцепс", "Сенатор")]
        if member and tab.permissions_for(member).send_messages:
            writers.append("Легионер")
        out.append("✅ Табуларий: пишут только Принцепс и Сенат" if not writers
                   else f"⚠️ Табуларий: могут писать — {', '.join(writers)}")
    # Система: только Принцепс и Сенат
    cat = system_category(guild)
    if cat is not None:
        others = [n for n, r in ranks if n not in ("Принцепс", "Сенатор") and sees(cat, r)]
        pat = _by_name(guild, "патриц")
        if pat is not None and sees(cat, pat):
            others.append("Патриций")
        out.append("✅ Система: только Принцепс и Сенат" if not others
                   else f"⚠️ Система: видят — {', '.join(others)}")
    # Голосовые: Плебеям — только Трибуна
    if pleb is not None:
        leak = [c.name for c in guild.voice_channels if "трибун" not in c.name.casefold() and sees(c, pleb)]
        out.append("✅ Голосовые: Плебеям — только Трибуна" if not leak
                   else f"⚠️ Плебеи видят голосовые: {', '.join(leak[:5])}")
    # Права и место бота
    me = guild.me
    need = {"manage_roles": "Управлять ролями", "manage_channels": "Управлять каналами",
            "manage_threads": "Управлять ветками", "manage_messages": "Управлять сообщениями",
            "create_private_threads": "Создавать закрытые ветки"}
    missing = [t for k, t in need.items() if not getattr(me.guild_permissions, k)]
    out.append("✅ У бота есть все нужные права" if not missing else f"⚠️ Боту не хватает: {', '.join(missing)}")
    if not me.guild_permissions.administrator:
        out.append("⚠️ У бота нет «Администратора» — не сможет выдать Сенаторам полный доступ через /права_ролей")
    managed = [("Плебей", pleb), ("Легионер", member), ("Союзник", R(config.ALLY_ROLE_ID)),
               ("Варден", R(config.WARDEN_ROLE_ID))] + [(n, r) for n, r in ranks if n != "Принцепс"]
    above = [n for n, r in managed if r is not None and r >= me.top_role]
    out.append("✅ Роль бота выше выдаваемых ролей" if not above
               else f"⚠️ Роль бота ниже: {', '.join(above)} — поднимите «Прокуратор» в списке ролей")
    # Права Секретариума: кто видит офицерские склады
    try:
        from cogs import warehouses
        off = warehouses.db.permissions().get("officer", set())
        names = [r.name for r in guild.roles if r.id in off]
        out.append(f"ℹ️ Офицерские склады видят: {', '.join(names) or 'только Принцепс и Консулы'}")
    except Exception:
        pass
    return out


class FixView(_Guarded):
    """Открыть каналы ролям, которые должны их видеть (по результатам проверки)."""

    def __init__(self, items: list) -> None:
        super().__init__()
        self.items = items

    @discord.ui.button(label="Исправить доступ к каналам", emoji="🔧", style=discord.ButtonStyle.success)
    async def fix(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="⏳ Открываю каналы…", view=None)
        done, failed = [], []
        for ch, role in self.items:
            ow = ch.overwrites_for(role)
            ow.update(view_channel=True, read_message_history=True, send_messages=True)
            try:
                await ch.set_permissions(role, overwrite=ow, reason="Проверка прав: открыть канал")
                done.append(f"{ch.mention} → {role.name}")
            except discord.HTTPException:
                failed.append(f"{ch.mention} → {role.name}")
        text = ("✅ Открыто: " + ", ".join(done)) if done else ""
        if failed:
            text += ("\n" if text else "") + "⛔ Не удалось: " + ", ".join(failed)
        await interaction.edit_original_response(content=text[:1900] or "Нечего исправлять.", embed=None)


async def nick_rights(guild: discord.Guild) -> str:
    """Менять себе ник могут все, у кого роль выше Плебея и Вардена. Плебеи, Вардены и роль @everyone — нет."""
    pleb = guild.get_role(config.NEWCOMER_ROLE_ID or 0)
    warden = guild.get_role(config.WARDEN_ROLE_ID or 0)
    floor = max([r.position for r in (pleb, warden) if r is not None], default=0)
    top = guild.me.top_role
    on, off, fail = [], [], []
    for role in guild.roles:
        if role.managed or role >= top:
            continue
        want = role.position > floor and not role.is_default()
        if role.is_default() or role in (pleb, warden):
            want = False
        if role.permissions.change_nickname == want:
            continue
        perms = discord.Permissions(role.permissions.value)
        perms.change_nickname = want
        try:
            await role.edit(permissions=perms, reason="Ники: менять сами могут все выше Плебея и Вардена")
            (on if want else off).append(role.name)
        except discord.HTTPException:
            fail.append(role.name)
    text = f"✏️ Ники: разрешено {len(on)} ролям, запрещено {len(off)}"
    if fail:
        text += f"; не удалось ({', '.join(fail[:5])}) — роль бота должна быть выше"
    return text


class RolesSetup(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Один раз: закрыть раздел «Система» (Патриции его видеть не должны)."""
        guild = self.bot.get_guild(config.GUILD_ID)
        if guild is None:
            return
        tflag = config.DATA_DIR / "tabularium_v2.flag"
        if not tflag.exists():
            result = await lock_tabularium(guild)
            log.info(result)
            if result.startswith("📜"):
                tflag.write_text("1")
        nflag = config.DATA_DIR / "nick_rights.flag"
        if not nflag.exists():
            result = await nick_rights(guild)
            log.info(result)
            if "не удалось" not in result:
                nflag.write_text("1")
        vflag = config.DATA_DIR / "plebs_voice.flag"
        if not vflag.exists():
            result = await plebs_voice(guild)
            log.info(result)
            if result.startswith("🎙️"):
                vflag.write_text("1")
        flag = config.DATA_DIR / "system_locked.flag"
        if flag.exists():
            return
        try:
            backup = json.loads(BACKUP.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            backup = {}
        result = await lock_system(guild, backup)
        log.info("Система: %s", result)
        if result.startswith("🔒"):
            BACKUP.write_text(json.dumps(backup), encoding="utf-8")
            flag.write_text("1")

    @app_commands.command(name="проверка_прав", description="Сверить права ролей и каналов с работой бота")
    @app_commands.default_permissions(administrator=True)
    async def audit(self, interaction: discord.Interaction) -> None:
        if not _can_press(interaction.user):
            await interaction.response.send_message("Только Принцепс.", ephemeral=True)
            return
        lines = audit_report(interaction.guild, interaction.client)
        view = FixView(list(fixes)) if fixes else None
        await interaction.response.send_message(
            embed=discord.Embed(title="🔍 Проверка прав", description="\n".join(lines)[:4000],
                                color=discord.Color.gold()), view=view, ephemeral=True)

    @app_commands.command(name="права_ролей", description="Раздать права ролям по уставу Легиона (с откатом)")
    @app_commands.default_permissions(administrator=True)
    async def roles(self, interaction: discord.Interaction) -> None:
        if not _can_press(interaction.user):
            await interaction.response.send_message("Только Принцепс.", ephemeral=True)
            return
        view = RollbackView() if BACKUP.exists() else None
        await interaction.response.send_message(embed=plan_embed(interaction.guild), view=PlanView(),
                                                ephemeral=True)
        if view is not None:
            await interaction.followup.send("Есть копия прежних прав — можно вернуть:", view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RolesSetup(bot))
